"""SPARQL engine — oxigraph (Rust, in memory; the pyoxigraph wheel).

The data is loaded through the N-Quads export (typed literals). A loaded store is kept in the process
and used again for the same content, ``data_scope`` and form:

- A query without GRAPH and FROM reads one graph: the rows of the scope, without their INSTANCE_ID.
- A query with GRAPH or FROM reads a named graph for each INSTANCE_ID of the scope, and a default graph
  with the triples of all of them, made after loading. ``data_scope`` takes precedence over a FROM.

Both count a triple of several instances once. The union that oxigraph makes of named graphs, also
of several FROM, counts it once for each graph.

Results:

- SELECT: every value is a string. IRIs without brackets, literals without quotes. An unbound
  variable and an empty string are both null (qlever keeps the empty string).
- CONSTRUCT / DESCRIBE: triplets, read back with read_nquads.
- ASK: a bool.
"""
import io
import logging
import re
import threading
from collections import defaultdict

import pandas
import pyoxigraph  # ImportError here → the registry falls back to rdflib

from pyoxigraph import DefaultGraph, QueryResultsFormat, RdfFormat

from .._caches import register_cache
from .._content_key import content_key
from .._engine_detect import as_frame, flavor, to_pandas
from .._header import of_instances
from ..export import export_to_nquads
from ..iri import CIM_NS, absolute_id, absolute_ids, load_rdf_map
from ..parser.nquads import read_nquads
from . import json_terms

logger = logging.getLogger(__name__)

_STORES = register_cache({})    # content hash → in-memory pyoxigraph.Store, or the error of its load
_LOADING = register_cache(defaultdict(threading.Lock))   # content hash → lock: threads that need one store load it once
_NAMES_GRAPHS = re.compile(r"\b(?:GRAPH|FROM)\b", re.IGNORECASE)


def query(data, query_string, rdf_map=None, data_scope=None, return_type="auto", data_unchanged=False,
          undefined_namespace=CIM_NS, terms=False):
    """Execute query_string over data; shape the result by query type.

    Queries are executed exactly as given — the text is never modified.
    A rejected query raises ValueError with oxigraph's message and the query
    text. The query sees the rows of ``data_scope`` only (None: all rows), as one
    graph; with GRAPH or FROM in its text also the named graph of each instance
    (see the module docstring). *terms*: SELECT values as N-Triples terms, from
    the JSON results.
    """
    store = _store_for(data, rdf_map, data_unchanged, undefined_namespace, data_scope,
                       graph_names=bool(_NAMES_GRAPHS.search(query_string)))
    if return_type == "auto":
        return_type = "polars" if flavor(data) == "polars" else "pandas"

    # oxigraph then does not read the FROM of the query
    graphs = {} if data_scope is None else {"default_graph": DefaultGraph(), "named_graphs": list(store.named_graphs())}
    result = _run(store, query_string, graphs)
    if isinstance(result, pyoxigraph.QueryBoolean):
        return bool(result)
    if isinstance(result, pyoxigraph.QueryTriples):
        return read_nquads(result.serialize(format=RdfFormat.N_QUADS), return_type=return_type)
    if terms:
        return json_terms(result.serialize(format=QueryResultsFormat.JSON), return_type)
    return _select_frame(result.serialize(format=QueryResultsFormat.CSV), return_type)


def _run(store, query_string, graphs):
    try:
        return store.query(query_string, **graphs)
    except (SyntaxError, ValueError, OSError) as error:   # oxigraph parse/execution error
        raise ValueError(f"oxigraph rejected the query: {error}\n"
                         f"--- query ---\n{query_string.strip()[:2000]}") from error


def _store_for(data, rdf_map, data_unchanged=False, undefined_namespace=CIM_NS, data_scope=None, graph_names=True):
    """The loaded store of the rows of *data_scope*: one default graph, with *graph_names* also a named
    graph for each INSTANCE_ID.

    The key is the content_hash of *data* with the schema and the scope; the rows are
    selected and exported only when no store has it.
    """
    if not hasattr(data, "content_hash"):  # pyarrow — no registered methods
        data = to_pandas(data)
    scope = None if data_scope is None else sorted({absolute_id(instance) for instance in data_scope})
    key = content_key(data, rdf_map, repr(("oxigraph", undefined_namespace, graph_names, scope)).encode(), data_unchanged)
    with _LOADING[key]:
        loaded = _STORES.get(key)
        if loaded is None:
            data = as_frame(data)
            if scope is not None:   # after the ID prefixes: the Type row of an ID can be in another instance
                data = absolute_ids(data, load_rdf_map(rdf_map))
                data = of_instances(data, [i for i in map(str, data["INSTANCE_ID"].unique()) if absolute_id(i) in scope])
            if not graph_names:
                data = data.with_columns(INSTANCE_ID=None) if flavor(data) == "polars" else data.assign(INSTANCE_ID=None)
            buffer = export_to_nquads(data, rdf_map=rdf_map, export_to_memory=True, undefined_namespace=undefined_namespace)
            loaded = _STORES[key] = _load(buffer, graph_names)
    if isinstance(loaded, Exception):
        raise loaded
    return loaded


def _load(buffer, graph_names):
    """The store of the N-Quads, or the error: the same content fails again, after the full export."""
    buffer.seek(0)
    store = pyoxigraph.Store()   # in-memory
    try:
        store.bulk_load(buffer, format=RdfFormat.N_QUADS)
    except Exception as error:
        return error
    if graph_names:   # the default graph with each triple once, as in rdflib and qlever
        store.update("INSERT { ?s ?p ?o } WHERE { GRAPH ?g { ?s ?p ?o } }")
    logger.debug("loaded oxigraph store: %d quads", len(store))
    return store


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
