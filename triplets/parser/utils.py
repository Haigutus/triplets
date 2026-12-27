"""Shared utilities for CIM/RDF XML parsers (python_lxml and cython_pugixml)."""

from io import BytesIO
from itertools import chain
import os
import uuid
import logging
import time
import zipfile
from typing import List, Union, IO, Any
from xml.etree import ElementTree

from lxml import etree

logger = logging.getLogger(__name__)

from .._timing import log_duration
from .._header import GRAPH_KEYS, GRAPH_TYPE
from ..iri import RDF_NS, TRIPLETS_NS, TYPE_KEY, UUID_PREFIX, is_absolute, local_id, local_value, resolve_iri

RDF_ID = f"{{{RDF_NS}}}ID"
RDF_ABOUT = f"{{{RDF_NS}}}about"
RDF_NODEID = f"{{{RDF_NS}}}nodeID"
RDF_RESOURCE = f"{{{RDF_NS}}}resource"
XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"
# file name suffixes of an RDF/XML file; ``.owl`` is read as RDF/XML only (no Turtle, no OWL/XML)
RDF_XML_SUFFIXES = (".xml", ".rdf", ".owl")


def opens_as_rdf_xml(content: bytes) -> bool:
    """Whether *content* is an XML document whose root element is in a namespace, as
    every RDF/XML node element is — read by the XML parser up to the root's start tag,
    in any encoding XML declares (a BOM, UTF-16). An ontology in Turtle is not: it is no
    XML, or its first ``<a>`` is an element without a namespace."""
    try:
        _, root = next(ElementTree.iterparse(BytesIO(content), events=("start",)))
    except (ElementTree.ParseError, StopIteration):
        return False
    return root.tag.startswith("{")


def is_rdf_xml(name: str) -> bool:
    """Whether a path or zip member name ends in an RDF/XML suffix (:data:`RDF_XML_SUFFIXES`,
    any case) — its file name, never a directory of the path."""
    return base_name(name).lower().endswith(RDF_XML_SUFFIXES)


def document_base(root, default_base=TRIPLETS_NS):
    """Base for the absolute form: the root's declared ``xml:base`` when it is absolute
    (:func:`~triplets.iri.is_absolute`), else *default_base* (None: no base). The document's own location (file path, zip entry) is never used —
    it is not an identity and would differ per machine."""
    declared = root.get(XML_BASE)
    return declared if is_absolute(declared) else default_base


def _split_prefixed_name(name: str) -> str:
    """Split 'prefix:localname' or {ns}local -> localname.

    Native QName mirror of :func:`triplets.iri.split_iri`: XML already separates
    namespace and local name, so no IRI string exists to shorten
    (parity: tests/test_iri.py ``test_parse_engines_follow_iri_rules``).
    """
    if not name:
        return ""
    if name.startswith("{"):
        idx = name.find("}")
        if idx >= 0:
            return name[idx + 1:]
    idx = name.find(":")
    if idx >= 0:
        return name[idx + 1:]
    return name


def iter_rdf_rows(rdf_objects, local_resources=True, base=None):
    """RDF/XML object elements (lxml) → ``(ID, KEY, VALUE)`` rows, the one python copy of the
    XML → triplet rules (the cython engine mirrors the local form in C++).

    KEY and Type VALUE: the element local name. VALUE: the ``rdf:resource`` /
    ``rdf:nodeID`` reference, else the element text (whitespace-only text included);
    ``""`` when there is neither. The ID
    (``rdf:ID`` > ``rdf:about`` > ``rdf:nodeID``, ``""`` when none) and references are:

    - ``local_resources=True`` — local: :func:`~triplets.iri.local_id` for the ID,
      :func:`~triplets.iri.local_value` for references (the CIM instance convention).
    - ``local_resources=False`` — absolute: resolved against *base* (:func:`document_base`:
      the declared absolute ``xml:base``, else ``default_base``) with
      :func:`~triplets.iri.resolve_iri`, so nothing downstream needs the base again.
      ``rdf:ID="X"`` is ``base#X``. ``rdf:nodeID`` labels stay as written (blank nodes are
      not supported).
    """
    if local_resources:                  # the hot path: first attribute that exists wins
        for rdf_object in rdf_objects:

            # Class: its ID and Type
            attribs = rdf_object.attrib
            ID = local_id(attribs.get(RDF_ID) or attribs.get(RDF_ABOUT) or attribs.get(RDF_NODEID) or "")
            yield ID, TYPE_KEY, _split_prefixed_name(rdf_object.tag)

            # Attributes of the class
            for element in rdf_object.iterchildren():
                KEY = _split_prefixed_name(element.tag)
                reference = (element.get(RDF_RESOURCE) or element.get(RDF_NODEID)) if element.attrib else None
                if reference:            # association or enumeration
                    VALUE = local_value(reference)
                else:                    # literal
                    VALUE = element.text or ""
                yield ID, KEY, VALUE
        return

    for rdf_object in rdf_objects:

        # Class: its ID and Type
        attribs = rdf_object.attrib
        rdf_id, about = attribs.get(RDF_ID), attribs.get(RDF_ABOUT)
        if rdf_id:
            ID = resolve_iri("#" + rdf_id, base)
        elif about:
            ID = resolve_iri(about, base)
        else:
            ID = attribs.get(RDF_NODEID) or ""
        yield ID, TYPE_KEY, _split_prefixed_name(rdf_object.tag)

        # Attributes of the class
        for element in rdf_object.iterchildren():
            KEY = _split_prefixed_name(element.tag)
            reference = element.get(RDF_RESOURCE)
            if reference:                # association or enumeration
                VALUE = resolve_iri(reference, base)
            else:                        # rdf:nodeID reference, else literal
                VALUE = element.get(RDF_NODEID) or element.text or ""
            yield ID, KEY, VALUE


def base_name(label: str) -> str:
    """The file name in a source label (``nfo:fileName``): the part after the last ``/``
    or ``\\``, on any platform; ``""`` for an empty label."""
    return label.replace("\\", "/").rpartition("/")[2]


def _metadata_rows(root, file_name, container):
    """The rows the parsers add to each graph: the ``Distribution`` object (the names of the file) and the
    ``NamespaceMap`` object (the prefixes and the ``xml:base`` the root declares)."""
    # Distribution: where the data comes from
    ID = str(uuid.uuid4())
    yield ID, TYPE_KEY, "Distribution"
    yield ID, "label", file_name
    if base_name(file_name):
        yield ID, "fileName", base_name(file_name)      # nfo:fileName: label without directories
    if container is not None:
        yield ID, "belongsToContainer", container       # the zip this file came from (iter_all_xml)

    # NamespaceMap: prefixes and xml:base
    ID = str(uuid.uuid4())
    yield ID, TYPE_KEY, "NamespaceMap"
    for prefix, uri in root.nsmap.items():
        yield ID, prefix or "", uri or ""
    declared_base = document_base(root, None)           # a declared absolute one only, never the file location
    if declared_base:
        yield ID, "xml_base", declared_base


def _take_graphs(root, graph_keys):
    """The named graphs of the file, a list of RDF object elements for each: the objects inside a property with a KEY in
    *graph_keys* that is no reference and has no text. The first element is the ``GRAPH_TYPE`` object of the graph, it has a
    new ID. In *root* the property becomes a reference to it."""
    if not graph_keys:                   # iter() without a name gives every element
        return []
    elements = [element for element in root.iter(*(f"{{*}}{KEY}" for KEY in graph_keys))
                if (rdf_object := element.getparent()) is not None and rdf_object.getparent() is root
                and not (element.get(RDF_RESOURCE) or element.get(RDF_NODEID) or (element.text or "").strip(" \t\r\n"))]
    graphs = []
    for element in elements:
        IRI = f"{UUID_PREFIX}{uuid.uuid4()}"
        graphs.append([etree.Element(f"{{{RDF_NS}}}{GRAPH_TYPE}", {RDF_ABOUT: IRI}), *element])
        element.clear()
        element.set(RDF_RESOURCE, IRI)
    return graphs


def read_cimrdf_xml(path_or_fileobject, local_resources=True, default_base=TRIPLETS_NS, graph_keys=GRAPH_KEYS):
    """One CIM RDF/XML file, read with lxml → the ``(ID, KEY, VALUE)`` rows of each of its graphs, one at a time.

    The rows of a graph: the ``Distribution`` and the ``NamespaceMap`` object (:func:`_metadata_rows`), then the RDF
    objects (:func:`iter_rdf_rows`).

    The first graph is the file itself. Each property with a KEY in *graph_keys* (``forwardDifferences`` and
    ``reverseDifferences`` of a CIM difference model) is a graph more: a ``Statements`` object with a new ID, then the
    objects inside the property. In the first graph the property is a reference to the ``Statements`` object."""
    # Name of the file
    if isinstance(path_or_fileobject, (str, os.PathLike)):
        path_or_fileobject = file_name = os.fspath(path_or_fileobject)
    else:
        file_name = str(getattr(path_or_fileobject, "name", ""))
        if getattr(path_or_fileobject, "seekable", lambda: hasattr(path_or_fileobject, "seek"))():   # a stream is read as it is
            path_or_fileobject.seek(0)
    container = getattr(path_or_fileobject, "container", None)

    # Load XML
    start_time = time.perf_counter()
    parser = etree.XMLParser(remove_comments=True, collect_ids=False, remove_blank_text=True, remove_pis=True)
    root = etree.parse(path_or_fileobject, parser=parser).getroot()
    base = document_base(root, default_base)
    start_time = log_duration(logger, f"[{file_name}] XML parse", start_time)

    # RDF objects of the file, then of each named graph: classes and their attributes
    graphs = _take_graphs(root, graph_keys)
    for rdf_objects in (root.iterchildren(), *graphs):
        yield chain(_metadata_rows(root, file_name, container), iter_rdf_rows(rdf_objects, local_resources, base))
    log_duration(logger, f"[{file_name}] Extraction", start_time)


def iter_all_xml(list_of_paths_to_zip_globalzip_xml: Union[str, List, Any]):
    """Yield XML file objects and/or str paths, one at a time (lazy).

    Supports str paths, file-like, .xml/.rdf/.owl, .zip (recursive). Same items and
    order as :func:`find_all_xml`: direct .xml/.rdf/.owl items first in input order,
    then zip members in zip order. Zip members are read into memory only when
    yielded, so a consumer that processes-and-drops each file keeps at most one
    member in RAM (out-of-core ingest). Zip handles this function opens are
    closed after their archive is exhausted.

    A zip member is a ``BytesIO`` with ``.name`` = its member name and ``.container`` =
    the file name of the zip it came from, without directories (:func:`base_name` of the
    zip path, of the zip file object's ``.name``, or of a nested zip's member name).

    A missing file is skipped with a warning; an input that names no RDF/XML file
    yields nothing and logs a warning.
    """
    found = False
    for xml_file in _iter_all_xml(list_of_paths_to_zip_globalzip_xml):
        found = True
        yield xml_file
    if not found:
        logger.warning("No RDF/XML file found in %r", list_of_paths_to_zip_globalzip_xml)


def _iter_all_xml(list_of_paths_to_zip_globalzip_xml):
    items = list_of_paths_to_zip_globalzip_xml
    if isinstance(items, (str, bytes, os.PathLike)) or hasattr(items, "read"):
        items = [items]

    pending_zips: List = []   # str paths (we open+close) or file-likes (caller owns)

    for item in items:
        if isinstance(item, os.PathLike):
            item = os.fspath(item)  # Path takes the str branch (keeps the cython mmap fast path)
        if isinstance(item, str):
            item_lower = item.lower()
        elif hasattr(item, "name"):
            item_lower = getattr(item, "name", "").lower()
        else:
            item_lower = str(item).lower()

        if isinstance(item, str) and is_rdf_xml(item_lower) and not os.path.isfile(item):
            logger.warning("File not found, skipped: %s", item)
        elif is_rdf_xml(item_lower):
            # str paths stay str (no open fd; enables the cython mmap fast path)
            yield item
            logger.debug("Added: %s", getattr(item, "name", item))
        elif ".zip" in item_lower:
            pending_zips.append(item)
            logger.debug("Added for zip processing: %s", getattr(item, "name", item))
        else:
            logger.warning("Not supported file: %s", getattr(item, "name", item))

    for zip_source in pending_zips:   # appends during iteration handle nested zips
        # nfo:belongsToContainer, same rule as fileName; None (no row) for a zip without a name
        zip_name = base_name(zip_source if isinstance(zip_source, str) else getattr(zip_source, "name", "")) or None
        opened = None
        if isinstance(zip_source, str):
            try:
                opened = open(zip_source, "rb")
            except Exception:
                logger.warning("Could not open zip: %s", zip_source)
                continue
        try:
            try:
                zip_container = zipfile.ZipFile(opened if opened is not None else zip_source)
            except Exception as e:
                logger.warning("Bad zip %s: %s", getattr(zip_source, "name", zip_source), e)
                continue
            with zip_container:
                for zipped_file in zip_container.namelist():
                    zipped_file_lower = zipped_file.lower()
                    if is_rdf_xml(zipped_file_lower):
                        try:
                            content = zip_container.read(zipped_file)
                            file_object = BytesIO(content)
                            file_object.name = zipped_file
                            file_object.container = zip_name
                        except Exception as e:
                            logger.warning("Zip member read fail %s: %s", zipped_file, e)
                            continue
                        # an ontology in Turtle or another syntax: not RDF/XML, skipped like any other member
                        if zipped_file_lower.endswith(".owl") and not opens_as_rdf_xml(content):
                            logger.warning("Skipped in zip, not RDF/XML: %s", zipped_file)
                            continue
                        logger.debug("Added from zip: %s", zipped_file)
                        yield file_object
                    elif ".zip" in zipped_file_lower:
                        try:
                            inner_zip = BytesIO(zip_container.read(zipped_file))
                            inner_zip.name = zipped_file
                            pending_zips.append(inner_zip)
                        except Exception:
                            pass
                    else:
                        logger.debug("Skipped in zip: %s", zipped_file)
        finally:
            if opened is not None:
                opened.close()


def find_all_xml(list_of_paths_to_zip_globalzip_xml: Union[str, List, Any]) -> List:
    """Returns list of XML file objects and/or paths in ZIP file.

    Supports str paths, file-like, .xml/.rdf/.owl, .zip (recursive). Eager form of
    :func:`iter_all_xml` — every zip member is read into memory up front.
    """
    return list(iter_all_xml(list_of_paths_to_zip_globalzip_xml))
