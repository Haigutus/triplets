# -------------------------------------------------------------------------------
# Name:        export/cimxml_pandas.py
# Purpose:     Export triplet DataFrames to CIM RDF XML format
# -------------------------------------------------------------------------------
import datetime
import logging

from functools import lru_cache

from lxml import etree
from lxml.builder import ElementMaker
from lxml.etree import QName

from .. import iri
from ..iri import DESCRIPTION_TYPE, RDF_NS, TRIPLETS_NS, TYPE_KEY, UUID_PREFIX, XML_NS
from .cimxml_utils import declared_namespaces, load_rdf_map, resolve_instance_config, warn_undefined_enums

logger = logging.getLogger(__name__)



def _print_duration(text, start_time):
    """Print duration between now and start time.

    Parameters
    ----------
    text : str
        Description of the timed operation to include in the log message.
    start_time : datetime.datetime
        Start time of the operation.

    Returns
    -------
    tuple
        A tuple containing:
        - duration (timedelta): Time elapsed since start_time.
        - end_time (datetime): The current time after the operation.
    """
    end_time = datetime.datetime.now()
    duration = end_time - start_time
    logger.info(f"{text} {duration}")
    return duration, end_time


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
    qname = QName(namespace or None, tag)   # "" is no namespace
    #logger.debug(f"Cache info: {get_qname.cache_info()}")
    return qname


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
                 debug=False,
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
        debug : bool, default False
            If True, log detailed timing and debug information during processing.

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
        ...     comment="Exported on 2025-11-11",
        ...     debug=True
        ... )
        >>> with open(result["filename"], "wb") as f:
        ...     f.write(result["file"])

        Notes
        -----
        - Exports against every profile the instance header declares (``Model.profile``,
          ``Model.messageType``, ``keyword``, ``conformsTo``), merged: a CGMES 3.0 EQ file
          declaring EQ, OP and SC writes the keys of all three.
        - Uses ``lxml.etree`` with ``ElementMaker`` for XML construction.
        - Undefined classes are exported with ``rdf:about="urn:uuid:<ID>"`` when ``export_undefined=True``.
        """
    rdf_map = load_rdf_map(rdf_map)
    # KEY → xsd datatype IRI as the N-Quads export annotates it (Attributes only; string → None);
    # KEY → xml:lang tag, written whatever datatypes says (part of the value, not an annotation)
    return _generate_xml(instance_data, rdf_map, namespace_map, iri.datatypes(rdf_map) if datatypes else {},
                         iri.languages(rdf_map), class_KEY=class_KEY, export_undefined=export_undefined,
                         comment=comment, debug=debug, undefined_namespace=undefined_namespace)


def _generate_xml(instance_data, rdf_map, namespace_map, key_datatypes, key_languages, class_KEY=TYPE_KEY,
                  export_undefined=False, comment=None, debug=False, undefined_namespace=TRIPLETS_NS):
    """:func:`generate_xml` on a loaded *rdf_map* with its KEY maps built:
    :func:`triplets.export.export_to_cimxml` builds them once for every instance."""
    # TODO - Use if logger debug
    if debug:
        start_time = datetime.datetime.now()

    file_name, namespace_map, instance_rdf_map = resolve_instance_config(instance_data, rdf_map, namespace_map)

    namespace_map = declared_namespaces(namespace_map, instance_rdf_map, export_undefined, undefined_namespace)
    schema_namespaces = iri.namespaces(rdf_map)

    # Create element builder; the prefix "" is the default namespace (None for lxml)
    E = ElementMaker(nsmap={prefix or None: uri for prefix, uri in namespace_map.items()})

    # Create xml root element
    RDF = E(QName(RDF_NS, "RDF"))

    # Add comment
    if comment:
        RDF.addprevious(etree.Comment(str(comment)))

    # Store created xml rdf class elements
    objects = {}
    # TODO ensure that the Header class is serialised first

    if debug:
        _, start_time = _print_duration("File root generated", start_time)

    # Generate objects (Class instance)
    # TODO: Maybe group by class name: less lookups
    for class_data in (instance_data[instance_data["KEY"] == class_KEY]).itertuples():

        ID = class_data.ID
        class_name = class_data.VALUE

        # Get class export definition
        class_def = instance_rdf_map.get(class_name, None)

        if isinstance(class_def, dict) and class_def.get("type") == "Class":

            class_namespace = class_def["namespace"]
            id_name = class_def["attrib"]["attribute"]
            id_value_prefix = class_def["attrib"]["value_prefix"]

        elif isinstance(class_def, dict) and class_def.get("namespace"):
            # a name the schema gives a namespace but no Class entry (an enumeration value as rdf:type):
            # that namespace, as export_to_nquads writes it, and the ID form of an undefined class
            class_namespace = class_def["namespace"]
            id_name = f"{{{RDF_NS}}}about"
            id_value_prefix = UUID_PREFIX

        else:
            logger.debug("Definition missing for class: {} with {}: ".format(class_name, ID))

            if export_undefined:
                # rdf:Description is "no shorthand type", not a class: written back as rdf:Description
                class_namespace = RDF_NS if class_name == DESCRIPTION_TYPE else undefined_namespace
                id_name = f"{{{RDF_NS}}}about"
                id_value_prefix = UUID_PREFIX   # undefined-class fallback; defined classes use the schema value_prefix
            else:
                logger.debug(f"{class_name} not Exported")
                continue

        if iri.is_iri(ID):                                   # an absolute IRI is the ID itself
            id_name, id_value_prefix = f"{{{RDF_NS}}}about", ""

        # Create class element
        # logger.debug(class_namespace, class_name) # DEBUG
        rdf_object = E(_get_qname(class_namespace, class_name))
        # Add ID attribute
        rdf_object.attrib[_get_qname(id_name)] = f"{id_value_prefix}{ID}"
        # Add object to RDF
        RDF.append(rdf_object)
        # Add object with it's ID to dict (later we use it to add attributes to that class)
        objects[ID] = rdf_object

    if debug:
        _, start_time = _print_duration("Objects added", start_time)

    # Add attribute to objects
    # TODO - maybe make work que here, all Objects are generated, we now need to just add attributes to them, but we are going object by object
    # TODO - maybe group by KEY: avoid all prefix building lookups
    # TODO - maybe filter out all rows without Type before: avoid checking in the loop
    undefined_enums = set()
    for attribute_data in instance_data[instance_data["KEY"] != class_KEY].dropna(subset=["VALUE"]).itertuples():
    #for attribute_data in instance_data[instance_data["KEY"] != class_KEY].itertuples():

        ID = attribute_data.ID
        KEY = attribute_data.KEY
        VALUE = attribute_data.VALUE

        _object = objects.get(ID, None)

        if _object is not None:

        #if not pandas.isna(VALUE):

            tag_def = instance_rdf_map.get(KEY, None)

            # a KEY is defined by a namespaced entry that is no Class
            if isinstance(tag_def, dict) and tag_def.get("type") != "Class" and tag_def.get("namespace"):
                tag = E(_get_qname(tag_def["namespace"], KEY))
                attrib = tag_def.get("attrib", None)
                text_prefix = tag_def.get("text", "")

                if attrib:

                    value_prefix = attrib.get("value_prefix", "")

                    if iri.is_iri(VALUE):                    # an absolute IRI is the reference itself
                        value_prefix = ""
                    elif not value_prefix:                   # enumeration: namespace from the resolved profile (same as the cython exporter)
                        enum_def = instance_rdf_map.get(VALUE)
                        value_prefix = enum_def.get("namespace") if isinstance(enum_def, dict) else None
                        if not value_prefix and tag_def.get("type") == "Association":   # a schema term: any profile's entry
                            value_prefix = schema_namespaces.get(VALUE)
                        if not value_prefix:                 # undefined enum value: same switch as undefined classes / keys
                            if not export_undefined:
                                undefined_enums.add(str(VALUE))
                                continue
                            value_prefix = undefined_namespace

                    tag.attrib[_get_qname(attrib["attribute"])] = f"{value_prefix}{VALUE}"
                else:
                    tag.text = f"{text_prefix}{VALUE}"
                    _annotate(tag, key_datatypes.get(KEY), key_languages.get(KEY))

                _object.append(tag)

            else:
                logger.debug("Definition missing for tag: " + KEY)

                if export_undefined:
                    tag = E(_get_qname(undefined_namespace, KEY))
                    tag.text = str(VALUE)
                    # key_datatypes / key_languages span all schema profiles, so annotation
                    # works even when instance profile resolution fell through
                    _annotate(tag, key_datatypes.get(KEY), key_languages.get(KEY))

                    _object.append(tag)


        #else:
        #    logger.debug("Attribute VALUE is None, thus not exported: ID: {} KEY: {}".format(ID, KEY))
        #    pass

        else:
            logger.debug("No Object with ID: {}".format(ID))
            pass
    warn_undefined_enums(file_name, undefined_enums)

    # etree.tostring(RDF, pretty_print=True, xml_declaration=True, encoding='UTF-8')
    # logger.debug(etree.tostring(RDF, pretty_print=True).decode())
    if debug:
        _, start_time = _print_duration("Attributes added", start_time)

    # Convert to XML
    # the tree, not the element: a comment before the root is a sibling of RDF
    xml = etree.tostring(RDF.getroottree(), pretty_print=True, xml_declaration=True, encoding="UTF-8")
    # TODO - clean namespaces

    logger.info("Exporting RDF to {}".format(file_name))

    if debug:
        _, start_time = _print_duration("XML created", start_time)

    return {"filename": file_name, "file": xml}
