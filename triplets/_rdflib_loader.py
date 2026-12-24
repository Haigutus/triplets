"""Shared rdflib loading for the SPARQL and SHACL reference engines.

Both engines turn triplet data into an in-memory rdflib graph by going through
the existing N-Quads export (datatype-annotated, INSTANCE_ID as named graph).
No temp files: the export is taken in memory as a BytesIO and parsed directly.

Loaded datasets are cached in-process keyed by content (same logic as the
qlever engine's index cache): the export/parse runs only on a cache miss.
Consumers must treat the returned dataset as read-only. The SPARQL engine
applies scope after loading (``scoped_graph``), so one cached dataset serves
all its scopes; the SHACL engine loads only the scoped rows.
"""
import logging
import threading

from contextlib import contextmanager

from ._caches import register_cache
from ._content_key import content_key
from ._engine_detect import as_frame, to_pandas
from ._registry import require
from .iri import CIM_NS, absolute_id

logger = logging.getLogger(__name__)

_DATASETS = register_cache({})   # content key → loaded rdflib.Dataset
_LITERALS_LOCK = threading.RLock()


@contextmanager
def literals_as_written():
    """rdflib keeps the text of a typed literal it reads in this block. Its default writes
    ``"30"^^xsd:float`` as ``30.0`` and the ``Z`` of a dateTime as ``+00:00``. The switch is one for
    the process, so one thread at a time has the block."""
    import rdflib

    with _LITERALS_LOCK:
        normalize, rdflib.NORMALIZE_LITERALS = rdflib.NORMALIZE_LITERALS, False
        try:
            yield
        finally:
            rdflib.NORMALIZE_LITERALS = normalize


def load_dataset(data, rdf_map=None, data_unchanged=False, undefined_namespace=CIM_NS):
    """Triplet data (any flavor) → rdflib.Dataset with named graphs per INSTANCE_ID.

    Parameters
    ----------
    data : pandas/polars DataFrame, pyarrow Table/RecordBatch, or DuckDB connection
        Triplet dataset with columns [ID, KEY, VALUE, INSTANCE_ID].
    rdf_map : dict or str, optional
        Export schema — enables correct xsd datatypes / enum namespaces in the
        loaded graph. Works without it.
    data_unchanged : bool, default False
        Assert the data object is unmutated since last hashed — reuses the
        stored content digest for this exact object (see _content_key) — and
        so is an rdf_map dict passed again with it (same object → stored
        schema serialization reused).
    undefined_namespace : str, default CIM100
        Namespace for names the schema does not declare (every name without
        a schema); every row is loaded (``export_undefined=True``).

    Returns
    -------
    rdflib.Dataset
        A literal has the text of the VALUE. Queries/validation see the deduplicated union across the
        per-INSTANCE_ID named graphs (default_union=True). Treat as read-only
        (cached, shared).
    """
    from .export import export_to_nquads

    rdflib = require("rdflib", "sparql")

    if isinstance(data, rdflib.Graph):  # incl. Dataset — already loaded, reuse as-is
        return data

    if not hasattr(data, "content_hash"):  # pyarrow — no registered methods
        data = to_pandas(data)
    key = content_key(data, rdf_map, b"triplets-rdflib-2" + undefined_namespace.encode(), data_unchanged)
    if key in _DATASETS:
        return _DATASETS[key]

    # nquads accepts pandas/polars; materialize arrow/duckdb only
    buffer = export_to_nquads(as_frame(data), rdf_map=rdf_map, export_to_memory=True,
                              undefined_namespace=undefined_namespace)
    buffer.seek(0)
    dataset = rdflib.Dataset(default_union=True)
    with literals_as_written():
        dataset.parse(source=buffer, format="nquads")
    logger.debug("loaded rdflib Dataset: %d quads", len(dataset))
    _DATASETS[key] = dataset
    return dataset


def scoped_graph(dataset, data_scope=None):
    """Return the graph to query/validate: full union, or just the scoped instances.

    Parameters
    ----------
    dataset : rdflib.Dataset
    data_scope : iterable of INSTANCE_ID (str), optional
        When given, return a concrete Graph holding the union of those
        instances' named graphs (the quad's graph component does the
        filtering). The copy is only the reduced scope. When None, the full
        default-union dataset is used.
    """
    if data_scope is None:
        return dataset

    import rdflib

    graph = rdflib.Graph()
    for instance_id in data_scope:
        graph += dataset.get_context(rdflib.URIRef(absolute_id(instance_id)))
    return graph
