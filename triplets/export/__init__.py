"""Triplet DataFrame export functions.

Formats: Excel, CSV, CIM XML, N-Quads, NetworkX.
Each format has its own {format}_{engine}.py file.

CIM XML engines (mirrors triplets.parser engine setup):
- python_lxml    (pure Python + lxml, always available)
- cython_pugixml (compiled Arrow → pugixml extension, fastest)
Fallback: cython_pugixml → python_lxml

The engine that "auto" picks:
- CSV: by input type — a polars DataFrame uses the polars engine, else pandas.
- N-Quads: polars when installed (pandas input is converted), else pandas.
- CIM XML: the fastest available compiled engine (cython_pugixml → python_lxml).
- Excel / NetworkX: pandas only — polars input is converted to pandas first.
"""

import os
import re
import logging
import time
import functools

from enum import StrEnum
from concurrent.futures import ThreadPoolExecutor

import pandas

from .excel_pandas import export_to_excel as _export_to_excel
from .. import iri
from ..iri import TRIPLETS_NS, TYPE_KEY, load_rdf_map
from .cimxml_pandas import _generate_xml as _generate_xml_lxml, generate_xml
from .cimxml_utils import key_maps
from .files import export_files, memory_file, zip_file
from .networkx_pandas import export_to_networkx as _export_to_networkx

logger = logging.getLogger(__name__)


from .._abi import check_pyarrow as _check_pyarrow
from .._engine_detect import (collected as _collected, flavor as _flavor, instance_text as _instance_text,
                              to_arrow as _to_arrow, to_pandas as _to_pandas)
from .._header import get_graph_relations, split_instances
from .._timing import log_duration as _log_duration
from .._registry import EngineRegistry

# ── per-format engine registries ─────────────────────────────────────────────
# nquads/cimxml auto-pick the fastest available engine (their results are
# flavor-independent bytes). csv is policy="input": each engine is fastest for
# its own input flavor, so the caller picks by flavor(data), never by probe.
_CIMXML = EngineRegistry(
    "exporter_cimxml", __package__,
    modules={"cython_pugixml": ".cimxml_pugixml",  # compiled extension, fastest
             "python_lxml": ".cimxml_pandas"},     # pure python, always available
    aliases={"performance": "cython_pugixml", "pugixml": "cython_pugixml",
             "lxml": "python_lxml", "pandas": "python_lxml"},
    requires={"cython_pugixml": (".cimxml_cython_pugixml", "pyarrow")},
    hints={"cython_pugixml": "Build with: pixi run build-cython-pugixml-arrow."},
    guards={"cython_pugixml": _check_pyarrow},   # ABI check before the compiled import
)
_NQUADS = EngineRegistry(
    "exporter_nquads", __package__,
    modules={"polars": ".nquads_polars", "pandas": ".nquads_pandas"},
    requires={"polars": ("polars",)},
    hints={"polars": "Install with: pip install triplets[polars]."},
)
_CSV = EngineRegistry(
    "exporter_csv", __package__, policy="input",
    modules={"pandas": ".csv_pandas", "polars": ".csv_polars"},
    requires={"polars": ("polars",)},
)


@functools.wraps(_export_to_excel)
def export_to_excel(data, *args, **kwargs):
    return _export_to_excel(_to_pandas(data), *args, **kwargs)


@functools.wraps(_export_to_networkx)
def export_to_networkx(data, *args, **kwargs):
    return _export_to_networkx(_to_pandas(data), *args, **kwargs)


REQUIRED_COLUMNS = ("ID", "KEY", "VALUE", "INSTANCE_ID")


def _check_columns(data):
    """Fail early with a clear message when the input is not a triplets dataset."""
    # pyarrow Table/RecordBatch/RecordBatchReader all expose .schema.names
    if _flavor(data) == "polars":
        names = data.collect_schema().names()    # .columns warns on a LazyFrame
    else:
        names = data.schema.names if _flavor(data) == "pyarrow" else data.columns
    missing = [column for column in REQUIRED_COLUMNS if column not in names]
    if missing:
        raise ValueError(f"Not a triplets dataset — missing columns {missing}, "
                         f"expected {list(REQUIRED_COLUMNS)}, got {list(names)}")


def export_to_arrow(data):
    """Triplet columns (ID, KEY, VALUE, INSTANCE_ID) as a pyarrow.Table.

    Zero-copy where the backing store allows it (arrow-backed pandas from
    read_RDF, polars, DuckDB native arrow); dictionary-encoded columns pass
    through undecoded. Columnar interchange for engines with native Arrow
    ingest (the qlever SPARQL engine's index builder).
    """
    data = _collected(data)
    if _flavor(data) in ("pandas", "polars", "pyarrow"):
        _check_columns(data)
    return _to_arrow(data, columns=list(REQUIRED_COLUMNS))


def export_to_csv(data, path=None, multivalue=True, export_to_memory=False, single_file=False, base_filename=None,
                  string_to_number=False):
    """Export triplet DataFrame to CSV files.

    Auto-detects engine: polars if input is polars DataFrame, else pandas.
    *string_to_number*: False writes every VALUE as its text, True the columns that
    hold only numbers in the number's form.
    """
    data = _collected(data)
    if _flavor(data) not in ("pandas", "polars"):
        data = _to_pandas(data)          # arrow-backed dtypes — near zero-copy for arrow input
    engine = "polars" if _flavor(data) == "polars" else "pandas"
    logger.debug("format=csv, engine=%s (input flavor)", engine)
    _fn = _CSV.get(engine)[1].export_to_csv
    files = _fn(data, path=path, multivalue=multivalue, export_to_memory=export_to_memory, single_file=single_file, base_filename=base_filename,
                string_to_number=string_to_number)
    if not files:
        logger.warning("No object with a Type, no CSV file")
    return files


def export_to_nquads(data, path=None, rdf_map=None, engine="auto", export_to_memory=False,
                     export_undefined=True, undefined_namespace=TRIPLETS_NS):
    """Export triplet DataFrame to N-Quads file.

    A table runs :func:`~triplets.iri.absolute_ids` first: an ID of a class with an ID
    prefix and a reference of a KEY with an absolute ``value_prefix`` are written as the
    IRIs CIM XML writes. A ``pyarrow.RecordBatchReader`` is written as it is — the
    ``Type`` row of an ID may sit in another batch.

    Parameters
    ----------
    data : pandas or polars DataFrame, pyarrow Table, RecordBatch or RecordBatchReader
        Triplet dataset with columns [ID, KEY, VALUE, INSTANCE_ID]. A RecordBatchReader is
        written batch by batch and needs the polars engine.
    path : str or Path, optional
        Output file path (.nq); defaults to "export.nq" in the current
        directory. Ignored when export_to_memory=True.
    rdf_map : dict or str, optional
        Export schema for proper enum detection, literal datatype
        annotations and language tags. If None, enums exported as literals.
    engine : str, default "auto"
        "polars" (faster) or "pandas".
        "auto" picks polars when installed, also for pandas input, else pandas.
    export_to_memory : bool, default False
        If True, return an in-memory BytesIO (with .name) instead of
        writing to disk — same convention as export_to_csv / export_to_cimxml.
    export_undefined : bool, default True
        Keep rows the schema does not account for: an unknown class, KEY or
        enum value — every row when no rdf_map is given. False drops them
        (the CIM XML default). N-Quads is lossless interchange, so it keeps them.
    undefined_namespace : str, default "http://triplets#"
        Namespace those names are written in. ``sparql.query`` / ``validate``
        load with CIM100 here so schema-less data answers ``cim:`` queries.
    """
    _check_columns(data)
    if export_undefined and not undefined_namespace:
        raise ValueError("undefined_namespace is empty: undefined classes and KEYs need a namespace in N-Quads")
    if not export_to_memory:
        path = "export.nq" if path is None else os.fspath(path)
    engine_name, engine_module = _NQUADS.get(engine)
    logger.debug(f"format=nquads, engine={engine_name}")

    rdf_map = load_rdf_map(rdf_map)
    if hasattr(data, "read_next_batch"):
        # pyarrow.RecordBatchReader: stream one batch at a time — memory stays
        # bounded by a single batch (out-of-core export, e.g. a large duckdb table)
        if engine_name != "polars":
            raise ValueError("streaming N-Quads export (RecordBatchReader input) requires "
                             "the polars engine. Install with: pip install triplets[polars].")
        if export_to_memory:
            buffer = memory_file("export.nq")
            engine_module.write_nquads_batches(data, buffer, rdf_map=rdf_map, export_undefined=export_undefined,
                                               undefined_namespace=undefined_namespace)
            buffer.seek(0)
            return buffer
        with open(path, "wb") as handle:
            engine_module.write_nquads_batches(data, handle, rdf_map=rdf_map, export_undefined=export_undefined,
                                               undefined_namespace=undefined_namespace)
        return None

    data = iri.absolute_ids(data, rdf_map)
    if engine_name != _flavor(data):
        from .._engine_detect import to_polars
        data = to_polars(data) if engine_name == "polars" else _to_pandas(data)
    return engine_module.export_to_nquads(data, path, rdf_map=rdf_map, export_to_memory=export_to_memory,
                                          export_undefined=export_undefined, undefined_namespace=undefined_namespace)


def get_cimxml_engine(name="auto"):
    """Resolve CIM XML engine name (with aliases) and return (name, module)."""
    return _CIMXML.get(name)


class ExportType(StrEnum):
    XML_PER_INSTANCE = "xml_per_instance"
    XML_PER_INSTANCE_ZIP_PER_ALL = "xml_per_instance_zip_per_all"
    XML_PER_INSTANCE_ZIP_PER_XML = "xml_per_instance_zip_per_xml"


def _nest_graphs(data):
    """``(instances, graphs)``: the instances that get a file, and INSTANCE_ID → ``(ID, KEY, graph ID, instance)`` of each
    named graph that an object of this instance refers to."""
    relations, graphs = get_graph_relations(data), {}
    instances = {_instance_text(next(iter(instance["INSTANCE_ID"].head(1)))): instance for instance in split_instances(data)}
    for ID, KEY, graph_ID, INSTANCE_ID, graph_INSTANCE_ID in relations.itertuples(index=False, name=None):
        graphs.setdefault(INSTANCE_ID, []).append((ID, KEY, graph_ID, _to_pandas(instances[graph_INSTANCE_ID])))
    nested = set(relations["INSTANCE_ID_TO"])
    return [instance for INSTANCE_ID, instance in instances.items() if INSTANCE_ID not in nested], graphs


def export_to_cimxml(data,
                     rdf_map=None,
                     namespace_map=None,
                     class_KEY=TYPE_KEY,
                     export_undefined=False,
                     export_type=ExportType.XML_PER_INSTANCE_ZIP_PER_XML,
                     global_zip_filename="Export.zip",
                     export_to_memory=False,
                     export_base_path="",
                     comment=None,
                     max_workers=None,
                     engine="auto",
                     datatypes=False,
                     undefined_namespace=TRIPLETS_NS,
                     nested_graphs=False):
    """Export a full triplet dataset to CIM RDF XML files or ZIP archives.

    Processes all instances (grouped by ``INSTANCE_ID``) and exports them according to the
    specified ``export_type``. Supports parallel processing and in-memory or disk output.

    Parameters
    ----------
    data : pandas.DataFrame
        Full triplet dataset with columns ['INSTANCE_ID', 'ID', 'KEY', 'VALUE'].
    rdf_map : dict or str, optional
        RDF mapping configuration (see :func:`generate_xml`). Without one, every
        class and key is undefined: the whole dataset is exported under
        ``undefined_namespace`` whatever ``export_undefined`` says, with a warning.
    namespace_map : dict, optional
        Namespace prefix-to-URI mapping (see :func:`generate_xml`).
    class_KEY : str, default "Type"
        Key identifying object types in triplet data.
    export_undefined : bool, default False
        If True, also export classes, attributes and enum values without a
        schema definition (internal structures like Distribution/NamespaceMap)
        under ``undefined_namespace``. Normal exports carry only schema-defined
        content. Both engines agree. Treated as True when no ``rdf_map`` is given.
    undefined_namespace : str, default "http://triplets#"
        Namespace for the undefined names ``export_undefined`` writes; the
        ``triplets`` xmlns prefix is kept for a custom URI.
    export_type : ExportType or str, default ExportType.XML_PER_INSTANCE_ZIP_PER_XML
        Export format:
        - ``XML_PER_INSTANCE``: One XML file per instance.
        - ``XML_PER_INSTANCE_ZIP_PER_ALL``: All XMLs in a single ZIP.
        - ``XML_PER_INSTANCE_ZIP_PER_XML``: Each XML in its own ZIP.
        Any other value raises ``ValueError``.
    global_zip_filename : str, default "Export.zip"
        Filename for the global ZIP archive (used with ``ZIP_PER_ALL``).
    export_to_memory : bool, default False
        If True, return file-like objects (``BytesIO``); if False, save to disk.
    export_base_path : str, default ""
        Directory to save files when ``export_to_memory=False``. Uses current directory if empty.
    comment : str, optional
        Optional XML comment added to each generated file.
    max_workers : int, optional
        Number of threads for ``XML_PER_INSTANCE_ZIP_PER_XML``, one instance each. If
        ``None``, runs sequentially, as the other export types always do: only the
        compression runs in parallel, the XML is generated under the GIL.
    engine : str, default "auto"
        XML generation engine. "auto" picks best available.
        Options: "python_lxml" (lxml, always available), "cython_pugixml" (compiled, fastest).
        Aliases: "performance"/"pugixml" → cython_pugixml, "lxml"/"pandas" → python_lxml.
    datatypes : bool, default False
        If True, annotate literal elements with rdf:datatype from the schema's
        xsd:type, like the N-Quads export ("44.84" → rdf:datatype xsd#float;
        xsd:string stays plain). Both engines. A schema ``language`` writes
        ``xml:lang`` either way.
    nested_graphs : bool, default False
        If True, an instance that an object of another instance refers to as a named graph is written inside this object,
        in the same file: the three instances of a CIM difference model are one file. python_lxml writes these files,
        whatever *engine* says. If False, each instance is a file of its own.

    Returns
    -------
    list
        - If ``export_to_memory=True``: List of ``BytesIO`` objects with ``.name`` attribute.
        - If ``export_to_memory=False``: List of saved filenames (relative to ``export_base_path``).

    Examples
    --------
    >>> files = export_to_cimxml(
    ...     data,
    ...     rdf_map="config/cim_map.json",
    ...     export_type=ExportType.XML_PER_INSTANCE_ZIP_PER_XML,
    ...     export_to_memory=True,
    ...     max_workers=4
    ... )
    >>> for f in files:
    ...     print(f"name:", f.name)

    Notes
    -----
    - All XML files are UTF-8 encoded with XML declaration.
    - ZIP files use DEFLATED compression.
    - A file is named by the ``label`` of the instance's ``Distribution`` object (the source
      file name the parsers write); an instance without one gets ``<uuid>.xml``.
    """
    start_time = init_time = time.perf_counter()
    data = _collected(data)
    _check_columns(data)
    export_type = ExportType(export_type)    # ValueError for an unsupported value, before any work
    if _flavor(data) == "pyarrow":
        data = _to_pandas(data)          # arrow-backed dtypes — near zero-copy
    engine_name, engine_module = get_cimxml_engine(engine)
    generate = engine_module._generate_xml

    if engine_name == "python_lxml" and _flavor(data) == "polars":
        # the lxml engine's per-instance pipeline is pandas; the cython engine
        # consumes polars frames directly (arrow large_utf8 via the shared accessor)
        logger.debug("format=cimxml: polars input → pandas (python_lxml engine)")
        data = data.to_pandas(use_pyarrow_extension_array=True)

    instances, graphs = _nest_graphs(data) if nested_graphs else (split_instances(data), {})
    start_time = _log_duration(logger, "All file instance ID-s identified", start_time)

    # the schema and its KEY maps serve every instance; the header config stays per instance
    rdf_map = load_rdf_map(rdf_map)
    if not rdf_map:
        # without a schema every name is undefined: dropping undefined names would write empty files
        logger.warning("No rdf_map given: every class and key is exported under %s", undefined_namespace)
        export_undefined = True

    zip_per_xml = export_type == ExportType.XML_PER_INSTANCE_ZIP_PER_XML

    schema_args = rdf_map, namespace_map, *key_maps(rdf_map, datatypes)
    options = {"class_KEY": class_KEY, "export_undefined": export_undefined, "comment": comment,
               "undefined_namespace": undefined_namespace}

    def export_instance(instance):
        """``(INSTANCE_ID, file)`` of one instance, the file a ZIP archive when each XML gets one."""
        INSTANCE_ID = next(iter(instance["INSTANCE_ID"].head(1)))
        # a file with named graphs is small: the lxml engine writes it, whatever the engine of the other files is
        if own_graphs := graphs.get(_instance_text(INSTANCE_ID)):
            document = _generate_xml_lxml(_to_pandas(instance), *schema_args, own_graphs, **options)
        else:
            document = generate(instance, *schema_args, **options)
        exported = INSTANCE_ID, memory_file(document["filename"], document["file"])
        if zip_per_xml:
            # only .xml is replaced: m.xml and m.rdf, or grid_1.0 and grid_1.1, are different files
            return INSTANCE_ID, zip_file(re.sub(r"(?i)\.xml$", "", document["filename"]) + ".zip", [exported])
        return exported

    if max_workers and zip_per_xml:
        with ThreadPoolExecutor(max_workers) as executor:
            files = list(executor.map(export_instance, instances))
    else:
        files = [export_instance(instance) for instance in instances]
    if export_type == ExportType.XML_PER_INSTANCE_ZIP_PER_ALL:
        files = [(None, zip_file(global_zip_filename, files))]
    start_time = _log_duration(logger, "All XML created in memory", start_time)

    exported_files = export_files(files, export_base_path, export_to_memory)
    _log_duration(logger, "Files saved", start_time)
    _log_duration(logger, "Whole export done", init_time)
    return exported_files


__all__ = [
    "export_to_excel",
    "export_to_csv",
    "export_to_cimxml",
    "export_to_nquads",
    "export_to_networkx",
    "generate_xml",
    "get_cimxml_engine",
    "ExportType",
]
