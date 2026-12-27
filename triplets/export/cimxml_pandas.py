# -------------------------------------------------------------------------------
# Name:        export/cimxml_pandas.py
# Purpose:     Export triplet DataFrames to CIM RDF XML format
# -------------------------------------------------------------------------------
import logging
import time

from functools import lru_cache

import pandas

from lxml import etree
from lxml.etree import QName

from .. import iri
from .._header import parser_metadata_ids
from .._timing import log_duration
from ..iri import DESCRIPTION_TYPE, RDF_NS, TRIPLETS_NS, TYPE_KEY, UUID_PREFIX, XML_NS
from .cimxml_utils import declared_namespaces, load_rdf_map, resolve_instance_config, warn_undefined_enums

logger = logging.getLogger(__name__)

RDF_NAME = f"{{{RDF_NS}}}"
RDF_ABOUT = f"{RDF_NAME}about"


@lru_cache(maxsize=250)  # Adjust maxsize based on the number of unique QName combinations
def _get_qname(namespace, tag=None):
    """Generate a QName for a given namespace and tag, with caching.

    Parameters
    ----------
    namespace : str
        The namespace URI.
    tag : str, optional
        The tag name (default is None).

    Returns
    -------
    lxml.etree.QName
        The qualified name object for the namespace and tag.

    Examples
    --------
    >>> qname = _get_qname("http://www.w3.org/1999/02/22-rdf-syntax-ns#", "RDF")
    """
    return QName(namespace or None, tag)   # "" is no namespace


def _annotate(tag, datatype, language):
    """Literal element → its ``rdf:datatype`` or ``xml:lang`` (a tagged KEY has no datatype)."""
    if datatype:
        tag.attrib[_get_qname(RDF_NS, "datatype")] = datatype
    if language:
        tag.attrib[_get_qname(XML_NS, "lang")] = language


def generate_xml(instance_data,
                 rdf_map=None,
                 namespace_map=None,
                 class_KEY=TYPE_KEY,
                 export_undefined=False,
                 comment=None,
                 datatypes=False,
                 undefined_namespace=TRIPLETS_NS):
    """
        Generate an RDF XML file from a triplet dataset instance.

        This function processes a single instance (grouped by ``INSTANCE_ID``) from a triplet
        dataset and exports it as an RDF/XML document using provided or inferred mapping rules.

        Parameters
        ----------
        instance_data : pandas.DataFrame
            Triplet dataset for a single instance, with columns ['ID', 'KEY', 'VALUE', 'INSTANCE_ID'].
            Must contain at least one row with ``KEY == class_KEY`` to define object types.
        rdf_map : dict or str, optional
            Dictionary mapping CIM classes and attributes to RDF namespaces and export rules.
            If a string is provided, it is treated as a file path to a JSON configuration.
            If ``None``, every name is undefined and only ``export_undefined=True`` writes it
            (:func:`triplets.export.export_to_cimxml` sets that when it has no schema).
        namespace_map : dict, optional
            Mapping of namespace prefixes to URIs (e.g., ``{"cim": "http://iec.ch/TC57/2013/CIM-schema-cim16#"}``),
            declared on the root; the prefix ``""`` or ``None`` is the default namespace. If ``None``,
            inferred from ``rdf_map`` or instance. A namespace the map leaves unbound (and an attribute
            of the default namespace) is written under a generated prefix (``ns0``, ``ns1``, …):
            this engine declares it on the elements that use it, ``cython_pugixml`` on the root.
        class_KEY : str, default "Type"
            Column key used to identify object class/type in the triplet data.
        export_undefined : bool, default False
            If True, also export classes, attributes and enum values without a schema
            definition (internal structures like Distribution/NamespaceMap) under
            ``undefined_namespace``. Off by default — normal exports carry
            only schema-defined content; the dropped enum values are one warning per file.
        undefined_namespace : str, default "http://triplets#"
            Namespace for the undefined names ``export_undefined`` writes.
        comment : str, optional
            Optional comment to insert at the top of the XML output (as XML comment).
        datatypes : bool, default False
            If True, annotate literal elements with rdf:datatype from the schema's
            xsd:type (like the N-Quads export); xsd:string stays unannotated.
            A schema ``language`` writes ``xml:lang`` either way.

        Returns
        -------
        dict
            Dictionary containing:
            - ``'filename'`` (str): Generated filename (from ``label`` or UUID).
            - ``'file'`` (bytes): UTF-8 encoded XML content.

        Raises
        ------
        KeyError
            If required columns are missing in ``instance_data``.
        ValueError
            If invalid export configuration or mapping is detected.

        Examples
        --------
        >>> instance = data[data["INSTANCE_ID"] == 1]
        >>> result = generate_xml(
        ...     instance,
        ...     rdf_map="config/eq_profile.json",
        ...     comment="Exported on 2025-11-11"
        ... )
        >>> with open(result["filename"], "wb") as f:
        ...     f.write(result["file"])

        Notes
        -----
        - Exports against every profile the instance header declares (``Model.profile``,
          ``Model.messageType``, ``keyword``, ``conformsTo``), merged: a CGMES 3.0 EQ file
          declaring EQ, OP and SC writes the keys of all three.
        - Undefined classes are exported with ``rdf:about="urn:uuid:<ID>"`` when ``export_undefined=True``.
        """
    rdf_map = load_rdf_map(rdf_map)
    # KEY → xsd datatype IRI as the N-Quads export annotates it (Attributes only; string → None);
    # KEY → xml:lang tag, written whatever datatypes says (part of the value, not an annotation)
    return _generate_xml(instance_data, rdf_map, namespace_map, iri.namespaces(rdf_map),
                         iri.datatypes(rdf_map) if datatypes else {}, iri.languages(rdf_map), class_KEY=class_KEY, export_undefined=export_undefined,
                         comment=comment, undefined_namespace=undefined_namespace)


def _generate_xml(instance_data, rdf_map, namespace_map, schema_namespaces, key_datatypes, key_languages,
                  class_KEY=TYPE_KEY, export_undefined=False, comment=None, undefined_namespace=TRIPLETS_NS):
    """:func:`generate_xml` on a loaded *rdf_map* with its KEY maps built:
    :func:`triplets.export.export_to_cimxml` builds them once for every instance."""
    file_name, RDF, _ = _generate_tree(instance_data, rdf_map, namespace_map, schema_namespaces, key_datatypes, key_languages,
                                       class_KEY, export_undefined, comment, undefined_namespace)
    return _generate_file(file_name, RDF)


def generate_difference_xml(ID, graphs, *args, **kwargs):
    """The file of a CIM difference model with the header *ID*: *graphs* has ``(KEY, instance)`` of each named graph
    (``reverseDifferences``, ``forwardDifferences``). The other parameters are those of :func:`_generate_xml`.

    Every instance has the header, it is written once. The other objects of an instance are written inside the header, in
    ``<KEY rdf:parseType="Statements">`` with the namespace of the header class."""
    file_name = RDF = header = None
    for KEY, instance_data in graphs:
        instance_data = instance_data[instance_data["KEY"] != KEY]
        # an object without a Type, as N-Quads leave it, is an rdf:Description too
        untyped = instance_data[~instance_data["ID"].isin(instance_data.loc[instance_data["KEY"] == TYPE_KEY, "ID"])]
        if not untyped.empty:
            instance_data = pandas.concat([instance_data, untyped.drop_duplicates("ID").assign(KEY=TYPE_KEY, VALUE=DESCRIPTION_TYPE)])
        name, tree, objects = _generate_tree(instance_data, *args, **kwargs, describe=True)
        if RDF is None:
            file_name, RDF, header = name, tree, objects.get(ID)
        # the objects of the named graph, not those of the file; an ID can have more than one element
        around = [objects.get(object_ID) for object_ID in (ID, *parser_metadata_ids(instance_data))]
        statements = [rdf_object for rdf_object in tree if rdf_object not in around]
        if header is None:
            logger.warning("%s: the schema does not have the class of the difference model header %s, %d objects of %s are "
                           "not exported", file_name, ID, len(statements), KEY)
            for rdf_object in statements:
                rdf_object.getparent().remove(rdf_object)
            continue
        etree.SubElement(header, _get_qname(QName(header).namespace, KEY),
                         {_get_qname(RDF_NS, "parseType"): "Statements"}).extend(statements)
    return _generate_file(file_name, RDF)


def _generate_file(file_name, RDF):
    """The tree of a file as :func:`generate_xml` returns it."""
    # the tree, not the element: a comment before the root is a sibling of RDF
    start_time = time.perf_counter()
    logger.info("Exporting RDF to %s", file_name)
    xml = etree.tostring(RDF.getroottree(), pretty_print=True, xml_declaration=True, encoding="UTF-8")
    log_duration(logger, f"[{file_name}] XML created", start_time)
    return {"filename": file_name, "file": xml}


def _generate_tree(instance_data, rdf_map, namespace_map, schema_namespaces, key_datatypes, key_languages,
                   class_KEY=TYPE_KEY, export_undefined=False, comment=None, undefined_namespace=TRIPLETS_NS, describe=False):
    """``(file name, rdf:RDF element, {ID: element})`` of one instance. *describe*: also write the objects with the Type
    ``Description``, as ``rdf:Description``: they state no class. The objects of a named graph can have it."""
    start_time = time.perf_counter()

    file_name, namespace_map, instance_rdf_map = resolve_instance_config(instance_data, rdf_map, namespace_map)
    if describe:
        # rdf:about with the ID prefix of the schema: "#_" when its classes have rdf:ID="_...", else "urn:uuid:"
        prefixes = {entry["attrib"]["value_prefix"] for entry in instance_rdf_map.values()
                    if isinstance(entry, dict) and entry.get("type") == "Class"}
        instance_rdf_map[DESCRIPTION_TYPE] = {"type": "Class", "namespace": RDF_NS, "attrib": {
            "attribute": RDF_ABOUT, "value_prefix": "#_" if prefixes & {"_", "#_"} else UUID_PREFIX}}
    namespace_map = declared_namespaces(namespace_map, instance_rdf_map, export_undefined, undefined_namespace)

    # Create xml root element; the prefix "" is the default namespace (None for lxml)
    nsmap = {prefix or None: uri for prefix, uri in namespace_map.items()}
    declared = set(nsmap.values())
    RDF = etree.Element(_get_qname(RDF_NS, "RDF"), nsmap=nsmap)

    # Add comment
    if comment:
        RDF.addprevious(etree.Comment(str(comment)))

    def add_element(parent, tag, attrib=None):
        """Add a child element to *parent*. With a namespace the root does not declare (or an attribute
        outside RDF) it is made on its own first: the prefixes lxml generates start at ns0 in each."""
        if tag.namespace in declared and all(name.startswith(RDF_NAME) for name in attrib or ()):
            return etree.SubElement(parent, tag, attrib)
        element = etree.Element(tag, attrib, nsmap)
        parent.append(element)
        return element

    rows = instance_data[["ID", "KEY", "VALUE"]].dropna()
    is_class = rows["KEY"] == class_KEY
    start_time = log_duration(logger, f"[{file_name}] File root generated", start_time)

    # ---------------------------------------------------------------- Classes
    # One element per Type row, stored by ID: the attributes are added to it below
    objects = {}
    for ID, class_name in rows.loc[is_class, ["ID", "VALUE"]].itertuples(index=False, name=None):

        # Get class export definition
        class_def = instance_rdf_map.get(class_name)

        # Class in the schema
        if isinstance(class_def, dict) and class_def.get("type") == "Class":
            class_namespace = class_def["namespace"]
            id_name = class_def["attrib"]["attribute"]
            id_value_prefix = class_def["attrib"]["value_prefix"]

        # Name with a namespace but no Class entry (an enumeration value as rdf:type): that namespace,
        # as export_to_nquads writes it, and the ID form of an undefined class
        elif isinstance(class_def, dict) and class_def.get("namespace"):
            class_namespace, id_name, id_value_prefix = class_def["namespace"], RDF_ABOUT, UUID_PREFIX

        # Undefined class; Description is "no shorthand type", not a class: written back as rdf:Description
        elif export_undefined:
            class_namespace = RDF_NS if class_name == DESCRIPTION_TYPE else undefined_namespace
            id_name, id_value_prefix = RDF_ABOUT, UUID_PREFIX

        else:
            logger.debug("[%s] Not exported, no definition for class %s: ID %s", file_name, class_name, ID)
            continue

        # An absolute IRI is the ID itself
        if iri.is_iri(ID):
            id_name, id_value_prefix = RDF_ABOUT, ""

        objects[ID] = add_element(RDF, _get_qname(class_namespace, class_name), {id_name: f"{id_value_prefix}{ID}"})
    start_time = log_duration(logger, f"[{file_name}] Objects added", start_time)

    # ------------------- Attributes: literals, associations and enumerations
    undefined_enums = set()
    for ID, KEY, VALUE in rows.loc[~is_class].itertuples(index=False, name=None):

        rdf_object = objects.get(ID)
        if rdf_object is None:           # it has no Type, or its class is not exported
            logger.debug("[%s] Not exported, no object with ID %s: KEY %s", file_name, ID, KEY)
            continue

        # Get attribute export definition: an entry with a namespace that is no Class
        tag_def = instance_rdf_map.get(KEY)
        if not isinstance(tag_def, dict) or tag_def.get("type") == "Class" or not tag_def.get("namespace"):
            if not export_undefined:
                logger.debug("[%s] Not exported, no definition for KEY %s: ID %s", file_name, KEY, ID)
                continue
            if not KEY and QName(rdf_object).localname == "NamespaceMap":
                continue                                     # the default namespace of the source: no XML name
            tag_def = {"namespace": undefined_namespace}     # undefined KEY: a literal

        tag = _get_qname(tag_def["namespace"], KEY)
        attrib = tag_def.get("attrib")

        # Literal: <KEY>VALUE</KEY>
        if not attrib:
            element = add_element(rdf_object, tag)
            element.text = f"{tag_def.get('text', '')}{VALUE}"
            _annotate(element, key_datatypes.get(KEY), key_languages.get(KEY))
            continue

        # Reference: <KEY rdf:resource="prefix + VALUE"/>
        value_prefix = attrib.get("value_prefix")            # association: the ID prefix of the schema

        if iri.is_iri(VALUE):                                # an absolute IRI is the reference itself
            value_prefix = ""

        elif not value_prefix:                               # enumeration: the namespace of the value
            enum_def = instance_rdf_map.get(VALUE)
            value_prefix = enum_def.get("namespace") if isinstance(enum_def, dict) else None
            if not value_prefix and tag_def.get("type") == "Association":    # a schema term: any profile's entry
                value_prefix = schema_namespaces.get(VALUE)
            if not value_prefix:                             # undefined enumeration value
                if not export_undefined:
                    undefined_enums.add(str(VALUE))
                    continue
                value_prefix = undefined_namespace

        add_element(rdf_object, tag, {attrib["attribute"]: f"{value_prefix}{VALUE}"})

    warn_undefined_enums(file_name, undefined_enums)
    log_duration(logger, f"[{file_name}] Attributes added", start_time)
    return file_name, RDF, objects
