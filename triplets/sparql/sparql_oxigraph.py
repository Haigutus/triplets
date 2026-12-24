"""SPARQL engine — oxigraph (Rust, in memory; the pyoxigraph wheel).

The data is loaded through the N-Quads export (typed literals, INSTANCE_ID as named graph). A loaded
store is kept in the process and used again for the same content.

``data_scope`` names the default graphs of the query; the query text is not changed, and one store
serves every scope. It takes precedence over a FROM in the query. A triple that is in several scoped
instances gives one solution for each of them: use DISTINCT. Without a scope each triple counts once:
a store with one named graph queries that graph, any other store has a default graph with the
triples of all named graphs, made after loading.

Results are the same as with the other engines:

- SELECT: every value is a string. IRIs without brackets, literals without quotes. An unbound
  variable and an empty string are both null.
- CONSTRUCT / DESCRIBE: triplets, read back with read_nquads.
- ASK: a bool.
"""
import io
import logging

import pandas
import pyoxigraph  # ImportError here → the registry falls back to rdflib

from pyoxigraph import DefaultGraph, NamedNode, QueryResultsFormat, RdfFormat

from .._caches import register_cache
from .._content_key import content_key
from .._engine_detect import as_frame, flavor, to_pandas
from ..export import export_to_nquads
from ..iri import CIM_NS, absolute_id
from ..parser.nquads import read_nquads
from . import json_terms

logger = logging.getLogger(__name__)

_STORES = register_cache({})    # content hash → (in-memory pyoxigraph.Store, unscoped default graph)


def query(data, query_string, rdf_map=None, data_scope=None, return_type="auto", data_unchanged=False,
          undefined_namespace=CIM_NS, terms=False):
    """Execute query_string over data; shape the result by query type.

    Queries are executed exactly as given — the text is never modified.
    A rejected query raises ValueError carrying oxigraph's message plus the
    query text, so the failure is directly actionable. ``data_scope`` travels
    beside the query as SPARQL-protocol default and named graphs: the query runs
    against exactly the union of the scoped instances' named graphs on the
    one shared store, a GRAPH pattern sees only these, and per the protocol they
    take precedence over any FROM inside the query. None → the deduplicated union of all named
    graphs: a single-graph store runs it with its one graph as the protocol
    default graph — which, as with data_scope, takes precedence over any
    FROM; other stores run against the projected default graph. *terms*: SELECT
    values as N-Triples terms, from the JSON results.
    """
    store, default_graph = _store_for(data, rdf_map, data_unchanged, undefined_namespace)
    scope = None if data_scope is None else [NamedNode(absolute_id(instance)) for instance in data_scope]
    if return_type == "auto":
        return_type = "polars" if flavor(data) == "polars" else "pandas"

    result = _run(store, query_string, default_graph if scope is None else scope, scope)
    if isinstance(result, pyoxigraph.QueryBoolean):
        return bool(result)
    if isinstance(result, pyoxigraph.QueryTriples):
        return read_nquads(result.serialize(format=RdfFormat.N_QUADS), return_type=return_type)
    if terms:
        return json_terms(result.serialize(format=QueryResultsFormat.JSON), return_type)
    return _select_frame(result.serialize(format=QueryResultsFormat.CSV), return_type)


def _run(store, query_string, default_graph, named_graphs):
    try:
        return store.query(query_string, default_graph=default_graph, named_graphs=named_graphs)
    except (SyntaxError, ValueError, OSError) as error:   # oxigraph parse/execution error
        raise ValueError(f"oxigraph rejected the query: {error}\n"
                         f"--- query ---\n{query_string.strip()[:2000]}") from error


def _store_for(data, rdf_map, data_unchanged=False, undefined_namespace=CIM_NS):
    """Load (or build) the engine state for this exact data + schema →
    (store, default_graph): the protocol default graph for unscoped queries
    — ``[the one named graph]`` for a single-graph store, None (the store's
    own default graph, holding the projected union) otherwise.

    Identity via content_hash, load via the N-Quads export — executed only
    on a cache miss. Scope does not key the state (it travels with each
    query as protocol default graphs).
    """
    if not hasattr(data, "content_hash"):  # pyarrow — no registered methods
        data = to_pandas(data)
    key = content_key(data, rdf_map, b"triplets-oxigraph-2" + undefined_namespace.encode(), data_unchanged)
    if key in _STORES:
        cached = _STORES[key]
        if isinstance(cached, Exception):   # this exact data+schema already failed to load
            raise cached
        return cached

    buffer = export_to_nquads(as_frame(data), rdf_map=rdf_map, export_to_memory=True,
                              undefined_namespace=undefined_namespace)
    buffer.seek(0)
    store = pyoxigraph.Store()   # in-memory
    try:
        store.bulk_load(buffer, format=RdfFormat.N_QUADS)
    except Exception as error:
        # Cache the failure: the load is deterministic for this content hash,
        # so every retry would pay the full export+load just to fail again.
        _STORES[key] = error
        raise
    graphs = list(store.named_graphs())
    if len(graphs) == 1 and _default_graph_empty(store):
        default_graph = graphs
    else:
        # default graph := deduplicated union of the named graphs (rdflib
        # default_union set-semantics parity for unscoped queries)
        store.update("INSERT { ?s ?p ?o } WHERE { GRAPH ?g { ?s ?p ?o } }")
        default_graph = None
    logger.debug("loaded oxigraph store: %d quads", len(store))
    _STORES[key] = store, default_graph
    return store, default_graph


def _default_graph_empty(store):
    return next(store.quads_for_pattern(None, None, None, DefaultGraph()), None) is None


def _select_frame(csv_bytes, return_type):
    """SPARQL-CSV → DataFrame, decoded vectorized (no per-term Python loop).
    Lexical forms are the shared all-strings convention; the empty CSV field
    (unbound or empty-string literal) → null."""
    if return_type == "polars":
        import polars
        return polars.read_csv(io.BytesIO(csv_bytes), infer_schema_length=0)
    frame = pandas.read_csv(io.BytesIO(csv_bytes), dtype=str, keep_default_na=False, na_values=[""],
                            skip_blank_lines=False)   # the empty value of a one-column result
    if return_type == "arrow":
        import pyarrow
        return pyarrow.Table.from_pandas(frame, preserve_index=False)
    return frame
