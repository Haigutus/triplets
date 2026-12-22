"""Triplet DataFrame export functions.

Formats: Excel, CSV, CIM XML, N-Quads, NetworkX.
Each format has its own {format}_{engine}.py file.

CIM XML engines (mirrors triplets.parser engine setup):
- python_lxml    (pure Python + lxml, always available)
- cython_pugixml (compiled Arrow → pugixml extension, fastest)
Fallback: cython_pugixml → python_lxml

Engine auto-selection differs by format (by design):
- CSV: by input type — a polars DataFrame uses the polars engine, else pandas.
- N-Quads: polars when installed (pandas input is converted), else pandas.
- CIM XML: the fastest available compiled engine (cython_pugixml → python_lxml).
- Excel / NetworkX: pandas only — polars input is converted to pandas first.
"""

import os
import logging
import zipfile
import datetime
import functools

from io import BytesIO
from enum import StrEnum
from concurrent.futures import ThreadPoolExecutor

import pandas

from .excel_pandas import export_to_excel as _export_to_excel
from .. import iri
from ..iri import TRIPLETS_NS, TYPE_KEY, load_rdf_map
from .cimxml_pandas import generate_xml
from .networkx_pandas import export_to_networkx as _export_to_networkx

logger = logging.getLogger(__name__)


from .._abi import check_pyarrow as _check_pyarrow
from .._engine_detect import collected as _collected, flavor as _flavor, to_arrow as _to_arrow, to_pandas as _to_pandas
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
    return _fn(data, path=path, multivalue=multivalue, export_to_memory=export_to_memory, single_file=single_file, base_filename=base_filename,
               string_to_number=string_to_number)


def export_to_nquads(data, path=None, rdf_map=None, engine="auto", export_to_memory=False,
                     export_undefined=True, undefined_namespace=TRIPLETS_NS):
    """Export triplet DataFrame to N-Quads file.

    A table runs :func:`~triplets.iri.absolute_ids` first: an ID of a class with an ID
    prefix and a reference of a KEY with an absolute ``value_prefix`` are written as the
    IRIs CIM XML writes. A ``pyarrow.RecordBatchReader`` is written as it is — the
    ``Type`` row of an ID may sit in another batch.

    Parameters
    ----------
    path : str or Path, optional
        Output file path (.nq); defaults to "export.nq" in the current
        directory. Ignored when export_to_memory=True.
    rdf_map : dict or str, optional
        Export schema for proper enum detection, literal datatype
        annotations and language tags. If None, enums exported as literals.
    engine : str, default "auto"
        "polars" (lazy expression plan, ~4x faster) or "pandas".
        "auto" picks polars when installed, converting pandas input
        (~17 ms per million rows); falls back to pandas otherwise.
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
    if not export_to_memory:
        path = "export.nq" if path is None else os.fspath(path)
    engine_name, engine_module = _NQUADS.get(engine)
    logger.debug(f"format=nquads, engine={engine_name}")

    if hasattr(data, "read_next_batch"):
        # pyarrow.RecordBatchReader: stream one batch at a time — memory stays
        # bounded by a single batch (out-of-core export, e.g. a large duckdb table)
        if engine_name != "polars":
            raise ValueError("streaming N-Quads export (RecordBatchReader input) requires "
                             "the polars engine. Install with: pip install triplets[polars].")
        if export_to_memory:
            buffer = BytesIO()
            engine_module.write_nquads_batches(data, buffer, rdf_map=rdf_map, export_undefined=export_undefined,
                                               undefined_namespace=undefined_namespace)
            buffer.name = "export.nq"
            buffer.seek(0)
            return buffer
        with open(path, "wb") as handle:
            engine_module.write_nquads_batches(data, handle, rdf_map=rdf_map, export_undefined=export_undefined,
                                               undefined_namespace=undefined_namespace)
        return None

    rdf_map = load_rdf_map(rdf_map)
    data = iri.absolute_ids(data, rdf_map)
    if engine_name != _flavor(data):
        from .._engine_detect import to_polars
        data = to_polars(data) if engine_name == "polars" else _to_pandas(data)
    return engine_module.export_to_nquads(data, path, rdf_map=rdf_map, export_to_memory=export_to_memory,
                                          export_undefined=export_undefined, undefined_namespace=undefined_namespace)


def get_cimxml_engine(name="auto"):
    """Resolve CIM XML engine name (with aliases) and return (name, module)."""
    return _CIMXML.get(name)


def _split_instances(data):
    """Per-INSTANCE_ID frames in the input's own flavor (frame ops bind to input flavor).

    Empty groups are skipped: on ArrowDtype dictionary columns (the parser's
    INSTANCE_ID default) groupby yields every dictionary value — including
    values filtered out of the frame — and observed=True does not apply
    (pandas Categorical only), so a filtered frame would otherwise export
    phantom empty instances."""
    if _flavor(data) == "polars":
        return data.partition_by("INSTANCE_ID", maintain_order=True)
    return (frame for _, frame in data.groupby("INSTANCE_ID", observed=True) if len(frame))


def _zipped(document):
    """A generated document as a ZIP of its own, in memory."""
    file_object = BytesIO()
    file_object.name = document["filename"].replace('.xml', '.zip').replace('.XML', '.zip')
    with zipfile.ZipFile(file_object, mode='w', compression=zipfile.ZIP_DEFLATED) as zip_file:
        zip_file.writestr(document["filename"], document["file"])
    return file_object


class ExportType(StrEnum):
    XML_PER_INSTANCE = "xml_per_instance"
    XML_PER_INSTANCE_ZIP_PER_ALL = "xml_per_instance_zip_per_all"
    XML_PER_INSTANCE_ZIP_PER_XML = "xml_per_instance_zip_per_xml"


def export_to_cimxml(data,
                     rdf_map=None,
                     namespace_map=None,
                     class_KEY=TYPE_KEY,
                     export_undefined=False,
                     export_type=ExportType.XML_PER_INSTANCE_ZIP_PER_XML,
                     global_zip_filename="Export.zip",
                     debug=False,
                     export_to_memory=False,
                     export_base_path="",
                     comment=None,
                     max_workers=None,
                     engine="auto",
                     datatypes=False,
                     undefined_namespace=TRIPLETS_NS):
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
    debug : bool, default False
        Enable detailed timing and debug logging.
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
    if debug:
        start_time = datetime.datetime.now()
        init_time = start_time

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

    instances = _split_instances(data)

    if debug:
        _, start_time = _print_duration("All file instance ID-s identified", start_time)

    # the schema and its KEY maps serve every instance; the header config stays per instance
    rdf_map = load_rdf_map(rdf_map)
    if not rdf_map:
        # without a schema every name is undefined: dropping undefined names would write empty files
        logger.warning("No rdf_map given: every class and key is exported under %s", undefined_namespace)
        export_undefined = True
    key_datatypes = iri.datatypes(rdf_map) if datatypes else {}
    key_languages = iri.languages(rdf_map)

    zip_per_xml = export_type == ExportType.XML_PER_INSTANCE_ZIP_PER_XML

    def export_instance(instance):
        """The instance's document, as its ZIP file when each XML gets one."""
        document = generate(instance, rdf_map, namespace_map, key_datatypes, key_languages,
                            class_KEY=class_KEY, export_undefined=export_undefined,
                            comment=comment, debug=debug, undefined_namespace=undefined_namespace)
        ids = instance["INSTANCE_ID"]; return (ids.iloc[0] if hasattr(ids, "iloc") else ids[0]), _zipped(document) if zip_per_xml else document

    if max_workers and zip_per_xml:
        with ThreadPoolExecutor(max_workers) as executor:
            exported_with_ids = list(executor.map(export_instance, instances)); exported = [r for _, r in exported_with_ids]; _warn_duplicate_export_names((r["filename"] if isinstance(r, dict) else r.name, i) for i, r in exported_with_ids)
    else:
        exported_with_ids = [export_instance(instance) for instance in instances]; exported = [r for _, r in exported_with_ids]; _warn_duplicate_export_names((r["filename"] if isinstance(r, dict) else r.name, i) for i, r in exported_with_ids)

    if debug:
        _, start_time = _print_duration("All XML created in memory ", start_time)

    ### Export XML ###
    exported_files = []

    if export_type == ExportType.XML_PER_INSTANCE:
        for document in exported:

            file_object = BytesIO(document["file"])
            file_object.name = document["filename"]

            exported_files.append(file_object)

            logger.info(f"Exported {document['filename']} to memory")

    ### Export ZIP containing all xml ###
    elif export_type == ExportType.XML_PER_INSTANCE_ZIP_PER_ALL:

        gloabl_zip_fileobject = BytesIO()
        gloabl_zip_fileobject.name = global_zip_filename

        with zipfile.ZipFile(gloabl_zip_fileobject, "a", zipfile.ZIP_DEFLATED, False) as zip_file:

            for document in exported:
                zip_file.writestr(document["filename"], document["file"])
                logger.info(f'Added {document["filename"]} to ZIP')

        exported_files.append(gloabl_zip_fileobject)
        logger.info(f'Exported ZIP named {global_zip_filename} to memory')

    ### Each xml is in its own zip already ###
    else:
        exported_files = exported

    if debug:
        _print_duration("Files saved in", start_time)
        _print_duration("Whole Export done in", init_time)

    # Save files to disk
    if export_to_memory:
        return exported_files

    else:
        exported_file_names = []

        for file_object in exported_files:
            export_path = os.path.join(export_base_path, file_object.name)
            os.makedirs(os.path.dirname(export_path) or ".", exist_ok=True)
            with open(export_path, 'wb') as export_file_object:

                # Ensure that the read pointer is at the start of the file
                file_object.seek(0)
                export_file_object.write(file_object.read())

            exported_file_names.append(file_object.name)
            logger.info(f'Saved {export_path}')

        return exported_file_names


def _print_duration(text, start_time):
    """Log duration since start_time; return (duration, now)."""
    end_time = datetime.datetime.now()
    duration = end_time - start_time
    logger.info(f"{text} {duration}")
    return duration, end_time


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


def _warn_duplicate_export_names(named_instances):
    by_name = {}
    for name, instance_id in named_instances:
        by_name.setdefault(name, []).append(instance_id)
    for name, instance_ids in by_name.items():
        if len(instance_ids) > 1:
            logger.warning(
                "Duplicate export file name %r for instances %s: "
                "exporting will overwrite one instance with another",
                name,
                ", ".join(str(instance_id) for instance_id in instance_ids),
            )
