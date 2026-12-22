# -------------------------------------------------------------------------------
# Name:        export/cimxml_pandas.py
# Purpose:     Export triplet DataFrames to CIM RDF XML format
# -------------------------------------------------------------------------------
import logging

from functools import lru_cache

from lxml import etree
from lxml.etree import QName

from .. import iri
from ..iri import DESCRIPTION_TYPE, RDF_NS, TRIPLETS_NS, TYPE_KEY, UUID_PREFIX, XML_NS
from .cimxml_utils import declared_namespaces, load_rdf_map, resolve_instance_config, warn_undefined_enums

logger = logging.getLogger(__name__)

RDF_ABOUT = f"{{{RDF_NS}}}about"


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
            Triplet dataset for a single instance, with columns [''ID', 'KEY', 'VALUE', INSTANCE_ID'].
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


RDF_NAME = f"{{{RDF_NS}}}"


def _class_form(name, entry, export_undefined, undefined_namespace):
    """``(namespace, ID attribute, ID prefix)`` a class is written with, None when it is not written.

    A name the schema gives a namespace but no Class entry (an enumeration value as rdf:type) has that
    namespace, as export_to_nquads writes it, and the ID form of an undefined class. ``Description``
    is "no shorthand type", not a class: undefined, it is written back as rdf:Description."""
    entry = entry if isinstance(entry, dict) else {}
    if entry.get("type") == "Class":
        return entry["namespace"], entry["attrib"]["attribute"], entry["attrib"]["value_prefix"]
    if entry.get("namespace"):
        return entry["namespace"], RDF_ABOUT, UUID_PREFIX
    if export_undefined:
        return RDF_NS if name == DESCRIPTION_TYPE else undefined_namespace, RDF_ABOUT, UUID_PREFIX
    return None


def _generate_xml(instance_data, rdf_map, namespace_map, schema_namespaces, key_datatypes, key_languages,
                  class_KEY=TYPE_KEY, export_undefined=False, comment=None, undefined_namespace=TRIPLETS_NS):
    """:func:`generate_xml` on a loaded *rdf_map* with its KEY maps built:
    :func:`triplets.export.export_to_cimxml` builds them once for every instance."""
    file_name, namespace_map, instance_rdf_map = resolve_instance_config(instance_data, rdf_map, namespace_map)
    namespace_map = declared_namespaces(namespace_map, instance_rdf_map, export_undefined, undefined_namespace)

    nsmap = {prefix or None: uri for prefix, uri in namespace_map.items()}   # None: lxml's default namespace
    root = etree.Element(_get_qname(RDF_NS, "RDF"), nsmap=nsmap)
    if comment:
        root.addprevious(etree.Comment(str(comment)))

    rows = instance_data[["ID", "KEY", "VALUE"]].dropna()
    is_type = rows["KEY"] == class_KEY

    bound = set(nsmap.values())

    def append(parent, tag, attrib=None):
        """A new child element. One of an unbound namespace is made on its own: the prefixes lxml
        generates start at ns0 in each. So is one with an attribute outside RDF, whose prefix may be generated."""
        if tag.namespace in bound and all(name.startswith(RDF_NAME) for name in attrib or ()):
            return etree.SubElement(parent, tag, attrib)
        element = etree.Element(tag, attrib, nsmap)
        parent.append(element)
        return element

    objects = {}                         # ID → its element
    for object_id, class_name in rows.loc[is_type, ["ID", "VALUE"]].itertuples(index=False, name=None):
        form = _class_form(class_name, instance_rdf_map.get(class_name), export_undefined, undefined_namespace)
        if form is None:
            continue
        namespace, attribute, prefix = form
        if iri.is_iri(object_id):        # an absolute IRI is the ID itself
            attribute, prefix = RDF_ABOUT, ""
        objects[object_id] = append(root, _get_qname(namespace, class_name), {attribute: f"{prefix}{object_id}"})

    def name_namespace(value, entry_type):
        """Namespace of a VALUE that is a schema name: from the instance's profiles, for an Association
        (a schema term) from any profile, else the undefined one; None: the row is not written."""
        entry = instance_rdf_map.get(value)
        return (isinstance(entry, dict) and entry.get("namespace")
                or entry_type == "Association" and schema_namespaces.get(value)
                or (undefined_namespace if export_undefined else None))

    undefined_entry = {"namespace": undefined_namespace} if export_undefined else None
    undefined_enums = set()
    for object_id, key, value in rows.loc[~is_type].itertuples(index=False, name=None):
        parent, entry = objects.get(object_id), instance_rdf_map.get(key)
        if not isinstance(entry, dict) or entry.get("type") == "Class" or not entry.get("namespace"):
            entry = undefined_entry      # a KEY is defined by a namespaced entry that is no Class
        if parent is None or entry is None:
            continue
        tag = _get_qname(entry["namespace"], key)
        attrib = entry.get("attrib")
        if not attrib:
            element = append(parent, tag)
            element.text = f"{entry.get('text', '')}{value}"
            _annotate(element, key_datatypes.get(key), key_languages.get(key))
            continue
        # an absolute IRI is the reference itself
        prefix = "" if iri.is_iri(value) else attrib.get("value_prefix") or name_namespace(value, entry.get("type"))
        if prefix is None:
            undefined_enums.add(str(value))
            continue
        append(parent, tag, {attrib["attribute"]: f"{prefix}{value}"})
    warn_undefined_enums(file_name, undefined_enums)

    logger.info("Exporting RDF to %s", file_name)
    # the tree, not the element: a comment before the root is a sibling of RDF
    xml = etree.tostring(root.getroottree(), pretty_print=True, xml_declaration=True, encoding="UTF-8")
    return {"filename": file_name, "file": xml}
