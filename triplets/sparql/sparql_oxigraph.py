"""SPARQL engine — pyoxigraph (embedded Rust oxigraph, in-memory store).

The portable performance engine: a plain pip wheel, no compiled extension,
Rust-speed queries. Sits between qlever (fastest, needs the compiled
extension) and rdflib (pure-Python reference) in auto preference.

Data is loaded through the N-Quads export (datatype-annotated, INSTANCE_ID as
named graph) via Store.bulk_load — loaded stores are cached in-process by
content key, same logic as the qlever engine's index cache. Unscoped queries
match rdflib's default_union set semantics (oxigraph's own union of named
graphs keeps one solution per graph): a single-graph store (exactly one
named graph, nothing in its default graph) runs unscoped queries with its
one graph as the protocol default graph — which, as with data_scope,
takes precedence over any FROM; other stores run against the projected
default graph (the deduplicated union of the named graphs, copied in once
after loading).

Scope is not a data operation: the scoped instances' named graphs are passed
to Store.query as SPARQL-protocol default graphs, so one store serves every
scope and the query text is never modified. Caveat: a multi-instance scope is
a protocol dataset union — a triple present in several scoped instances
yields one solution per instance (DISTINCT dedupes; rdflib and the unscoped
default graph deduplicate by construction).

Results follow the engine contract shared with qlever — all values are
lexical strings (triplets are all-string; consumers cast):

- SELECT decodes via oxigraph's SPARQL-CSV serializer (lexical forms: IRIs
  bare, literals unquoted; unbound → null, indistinguishable from an
  empty-string literal — the W3C CSV-results tradeoff) straight into
  pandas/polars, no per-term Python loop.
- CONSTRUCT/DESCRIBE serializes to N-Quads (Rust-side) and comes back
  through the read_nquads decode — the same round-trip that loaded the data,
  with the IRIs the export wrote under a schema prefix read back as bare IDs.
- ASK stays a bool.
"""
import io
import logging

import pandas
import pyoxigraph  # ImportError here → the registry falls back to rdflib

from pyoxigraph import DefaultGraph, NamedNode, QueryResultsFormat, RdfFormat

from .._caches import register_cache
from .._content_key import content_key
from .._engine_detect import as_frame, flavor, to_pandas, to_return_type
from ..export import export_to_nquads
from ..export import _loaded_iri_maps
from ..iri import CIM_NS, absolute_id, load_rdf_map
from ..parser.nquads import _nquads_to_triplets
from . import json_terms

logger = logging.getLogger(__name__)

_STORES = register_cache({})    # content hash → (in-memory pyoxigraph.Store, unscoped default graph)


def query(data, query_string, rdf_map=None, data_scope=None, return_type="auto", data_unchanged=False,
          undefined_namespace=CIM_NS, terms=False):
    """Execute query_string over data; shape the result by query type.

    Queries are executed exactly as given — the text is never modified.
    A rejected query raises ValueError carrying oxigraph's message plus the
    query text, so the failure is directly actionable. ``data_scope`` travels
    beside the query as SPARQL-protocol default graphs: the query runs
    against exactly the union of the scoped instances' named graphs on the
    one shared store, and per the protocol these take precedence over any
    FROM inside the query. None → the deduplicated union of all named
    graphs: a single-graph store runs it with its one graph as the protocol
    default graph — which, as with data_scope, takes precedence over any
    FROM; other stores run against the projected default graph. *terms*: SELECT
    values as N-Triples terms, from the JSON results.
    """
    key, store, default_graph = _store_for(data, rdf_map, data_unchanged, undefined_namespace)
    graphs = [NamedNode(absolute_id(instance)) for instance in data_scope] if data_scope is not None else default_graph
    if return_type == "auto":
        return_type = "polars" if flavor(data) == "polars" else "pandas"

    result = _run(store, query_string, graphs)
    if isinstance(result, pyoxigraph.QueryBoolean):
        return bool(result)
    if isinstance(result, pyoxigraph.QueryTriples):
        iri_to_id, iri_to_value = _loaded_iri_maps(key, data, rdf_map)
        return to_return_type(_nquads_to_triplets(result.serialize(format=RdfFormat.N_QUADS), iri_to_id=iri_to_id,
                                                  iri_to_value=iri_to_value), return_type)
    if terms:
        return json_terms(result.serialize(format=QueryResultsFormat.JSON), return_type)
    return _select_frame(result.serialize(format=QueryResultsFormat.CSV), return_type)


def _run(store, query_string, default_graph):
    try:
        return store.query(query_string, default_graph=default_graph)
    except (SyntaxError, ValueError, OSError) as error:   # oxigraph parse/execution error
        raise ValueError(f"oxigraph rejected the query: {error}\n"
                         f"--- query ---\n{query_string.strip()[:2000]}") from error


def _store_for(data, rdf_map, data_unchanged=False, undefined_namespace=CIM_NS):
    """Load (or build) the engine state for this exact data + schema →
    (cache key, store, default_graph): the protocol default graph for unscoped queries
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
        return key, *cached

    rdf_map = load_rdf_map(rdf_map)   # one read for the export and the IRI maps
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
    _loaded_iri_maps(key, data, rdf_map)   # built with the store, under its key
    _STORES[key] = store, default_graph
    return key, store, default_graph


def _default_graph_empty(store):
    return next(store.quads_for_pattern(None, None, None, DefaultGraph()), None) is None


def _select_frame(csv_bytes, return_type):
    """SPARQL-CSV → DataFrame, decoded vectorized (no per-term Python loop).
    Lexical forms are the shared all-strings convention; the empty CSV field
    (unbound or empty-string literal) → null."""
    if return_type == "polars":
        import polars
        return polars.read_csv(io.BytesIO(csv_bytes), infer_schema_length=0)
    frame = pandas.read_csv(io.BytesIO(csv_bytes), dtype=str, keep_default_na=False, na_values=[""])
    if return_type == "arrow":
        import pyarrow
        return pyarrow.Table.from_pandas(frame, preserve_index=False)
    return frame
