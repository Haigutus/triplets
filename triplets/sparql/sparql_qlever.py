"""SPARQL engine — qlever (C++, in the process, no server).

It needs the extension ``triplets.sparql._qlever`` (build: setup_qlever.py).

- Input: pandas, polars or a DuckDB connection. The columns go to the index builder as Arrow batches,
  with the terms that the N-Quads export writes.
- Output: the result comes back as Arrow columns; ``return_type`` sets the flavor. Every value is a
  string, an unbound variable is null, ASK is a bool.
- ``data_scope`` names the default graphs of the query (``default-graph-uri``): one index serves every
  scope, and the query text is not changed.

There is one index on disk per content (data and rdf_map), in ``$TRIPLETS_QLEVER_DIR`` or the temporary
directory. A loaded index is kept in the process and used again. Building, queries and decoding release
the GIL, so Python threads run in parallel.
"""
import os
import re
import json
import shutil
import logging
import tempfile

from pathlib import Path

import pandas
import pyarrow
import pyarrow.compute

from . import _qlever  # ImportError here → the registry falls back to oxigraph
from .._caches import register_cache
from .._content_key import content_key
from .._engine_detect import flavor, to_pandas, to_return_type
from ..iri import (CIM_NS, absolute_id, absolute_ids, datatypes, languages, load_rdf_map, namespaces, value_prefixes,
                   value_types)
from ..parser.nquads import terms_to_triplets
from . import json_terms

logger = logging.getLogger(__name__)

# qlever writes its own INFO log to stdout — keep it quiet unless triplets
# debugging is on (re-enable per-process with _qlever.set_quiet(False))
_qlever.set_quiet(not logger.isEnabledFor(logging.DEBUG))

_INDEXES = register_cache({})    # content hash → loaded _qlever.QleverIndex

# SPARQL grammar: [comments +] prologue (PREFIX/BASE declarations), then the
# query form keyword — anchored so 'select' inside a comment, PREFIX IRI or
# string literal cannot misclassify the query.
_PROLOGUE = re.compile(r"^(?:\s*(?:#[^\n]*|PREFIX\s+\S*\s*<[^>]*>|BASE\s*<[^>]*>))*\s*",
                       re.IGNORECASE)
_QUERY_FORM = re.compile(r"(select|ask|construct|describe)\b", re.IGNORECASE)


def query(data, query_string, rdf_map=None, data_scope=None, return_type="auto", data_unchanged=False,
          undefined_namespace=CIM_NS, terms=False):
    """Execute query_string over data; shape the result by query type.

    Queries are executed exactly as given — the text is never modified.
    qlever's parser is strict; a rejected query raises ValueError carrying
    qlever's message and the query text.
    ``data_scope`` travels beside the query as SPARQL-protocol dataset clauses
    (``default-graph-uri``): the query runs against exactly the union of the
    scoped instances' named graphs on the one shared index, and per the
    protocol these take precedence over any FROM inside the query. *terms*:
    SELECT values as N-Triples terms, from the JSON results.
    """
    index = _index_for(data, rdf_map, data_unchanged, undefined_namespace)
    graphs = None
    if data_scope is not None:   # qlever reads an empty list as no scope: an IRI that names no graph selects nothing
        graphs = [absolute_id(instance) for instance in data_scope] or ["urn:triplets:no-graph"]
    form = _query_form(query_string)
    if return_type == "auto":
        return_type = "polars" if flavor(data) == "polars" else "pandas"

    if form == "ask":
        return bool(json.loads(_run(index.query, query_string, "sparqljson", graphs))["boolean"])
    if form in ("construct", "describe"):
        return _finalize(_terms_to_triplets(_run(index.construct_arrow, query_string, graphs)),
                         return_type)
    if terms:   # the Arrow decode keeps lexical forms only; the JSON results keep the term kinds
        return json_terms(_run(index.query, query_string, "sparqljson", graphs), return_type)
    return _finalize(_run(index.select_arrow, query_string, graphs), return_type)


def _run(call, query_string, *args):
    try:
        return call(query_string, *args)
    except RuntimeError as error:                          # qlever parse/execution error
        raise ValueError(f"qlever rejected the query: {error}\n"
                         f"--- query ---\n{query_string.strip()[:2000]}") from error


def _finalize(result, return_type):
    """Canonical result (RecordBatch from the C++ decode, or the pandas
    triplet frame from _terms_to_triplets) → requested flavor. Arrow is the
    hub: pandas/polars conversions are zero-copy buffer wraps."""
    if isinstance(result, pyarrow.RecordBatch):
        if return_type == "polars":
            import polars
            return polars.from_arrow(result)
        if return_type == "arrow":
            return pyarrow.Table.from_batches([result])
        return result.to_pandas(types_mapper=pandas.ArrowDtype)
    return to_return_type(result, return_type)


def _index_for(data, rdf_map, data_unchanged=False, undefined_namespace=CIM_NS):
    """Load (or build) the engine state for this exact data + schema.

    Everything goes through the flavor-registered methods: identity via
    content_hash, index input via export_to_arrow — executed only on a
    cache miss. Scope does not key the state (it travels with each query
    as dataset clauses).
    """
    if not hasattr(data, "content_hash"):  # pyarrow — no registered methods
        data = to_pandas(data)
    key = content_key(data, rdf_map, b"triplets-qlever-10" + undefined_namespace.encode(), data_unchanged)

    if key in _INDEXES:
        cached = _INDEXES[key]
        if isinstance(cached, Exception):   # this exact data+schema already failed to build
            raise cached
        return cached

    index_dir = Path(os.environ.get("TRIPLETS_QLEVER_DIR", tempfile.gettempdir())) \
        / "triplets-qlever" / key
    if not (index_dir / "build-complete").exists():
        # Concurrency-safe publish: build into a private directory, then rename
        # it into place — atomic, so no process/thread ever sees a half-built
        # index. build-complete marks the directory as a finished build.
        index_dir.parent.mkdir(parents=True, exist_ok=True)
        build_dir = Path(tempfile.mkdtemp(prefix=f"{key}.build-", dir=index_dir.parent))
        try:
            _build_index(data.export_to_arrow(), rdf_map, str(build_dir / "index"), undefined_namespace)
        except Exception as error:
            # Cache the failure: the build is deterministic for this content
            # hash, so every retry would pay the full build just to fail again.
            shutil.rmtree(build_dir, ignore_errors=True)
            _INDEXES[key] = error
            raise
        (build_dir / "build-complete").touch()
        try:
            os.rename(build_dir, index_dir)
        except OSError:
            if not (index_dir / "build-complete").exists():  # leftover of a crashed build — replace it
                shutil.rmtree(index_dir, ignore_errors=True)
                os.rename(build_dir, index_dir)
            else:                                            # a concurrent build won — use its index
                shutil.rmtree(build_dir)

    _INDEXES[key] = _qlever.QleverIndex(str(index_dir / "index"))
    return _INDEXES[key]


def _build_index(table, rdf_map, basename, undefined_namespace=CIM_NS):
    """Feed the triplet columns to qlever's index builder directly — zero-copy
    Arrow batches into an injected parser, no RDF text round-trip. The term
    mapping is the N-Quads export rules, applied on the C++ side from the
    triplets.iri flat maps (the single source of truth for rdf_map
    interpretation; the C++ mirrors absolute_name / absolute_value / is_iri / UUID_RE)."""
    rdf_map = load_rdf_map(rdf_map)
    logger.debug("building qlever index from %d arrow rows", table.num_rows)
    if table["ID"].null_count or table["KEY"].null_count:   # no subject or predicate: no statement, as in N-Quads
        table = table.filter(pyarrow.compute.and_(pyarrow.compute.is_valid(table["ID"]),
                                                  pyarrow.compute.is_valid(table["KEY"])))
    if pyarrow.types.is_null(table["INSTANCE_ID"].type):   # no row has a graph: the ingest takes text columns only
        table = table.set_column(table.schema.get_field_index("INSTANCE_ID"), "INSTANCE_ID",
                                 table["INSTANCE_ID"].cast(pyarrow.string()))
    table = absolute_ids(table, rdf_map)   # the ingest knows no ID prefix: an absolute ID it writes as it is
    _qlever.build_index_from_arrow(table.to_batches(), basename, value_types(rdf_map),
                                   namespaces(rdf_map), datatypes(rdf_map), languages(rdf_map),
                                   value_prefixes(rdf_map), undefined_namespace)


def _query_form(query_string):
    match = _QUERY_FORM.match(_PROLOGUE.sub("", query_string, count=1))
    return match.group(1).lower() if match else "select"


def _terms_to_triplets(batch):
    """CONSTRUCT/DESCRIBE term columns (N-Triples-form, decoded on the C++
    side) → triplet DataFrame via the shared term conversion (the inverse of
    the N-Quads export conventions, see parser.nquads.terms_to_triplets)."""
    frame = batch.to_pandas(types_mapper=pandas.ArrowDtype)
    frame.columns = ["ID", "KEY", "VALUE"]
    return terms_to_triplets(frame)
