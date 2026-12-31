"""SPARQL queries on triplet data.

Engines:

- qlever   — the fastest; compiled extension, built from source (setup_qlever.py)
- oxigraph — fast; the `oxigraph` extra
- rdflib   — the slowest, SPARQL 1.1; the `sparql` extra

"auto" picks the first that is installed, in this order. The data is loaded as the N-Quads export
writes it, with the INSTANCE_ID as named graph (oxigraph: when the query has GRAPH or FROM in it).
"""
from __future__ import annotations

import json
import logging
from typing import Any

import pandas

from .._engine_detect import collected, instances, to_return_type
from .._registry import EngineRegistry
from ..export.nquads_utils import escape_literal
from ..iri import CIM_NS

__all__ = ["query", "json_terms", "register_engine", "get_engine"]

logger = logging.getLogger(__name__)

# Auto preference: first importable — qlever (embedded C++, needs the compiled
# extension: setup_qlever.py) wins over oxigraph (embedded Rust, needs the
# pyoxigraph wheel), which wins over rdflib (reference, always available with
# the sparql extra).
_REGISTRY = EngineRegistry(
    "sparql", __package__,
    modules={
        "qlever": ".sparql_qlever",
        "oxigraph": ".sparql_oxigraph",
        "rdflib": ".sparql_rdflib",
    },
    aliases={
        "reference": "rdflib",
        "performance": "qlever",
    },
    hints={"oxigraph": "Install with: pip install triplets[oxigraph].",
           "qlever": "It is in no package: build it from source, see docs/building.md."},
    default_hint="Install with: pip install triplets[sparql].",
    requires={"qlever": ("._qlever", "pyarrow"), "oxigraph": ("pyoxigraph",),
              "rdflib": ("rdflib",)},
)


def register_engine(name: str, module: Any) -> None:
    """Register a custom SPARQL engine."""
    _REGISTRY.register(name, module)


def get_engine(name: str = "auto"):
    """Resolve SPARQL engine name (with aliases) and return (name, module)."""
    return _REGISTRY.get(name)


def query(data, query_string, rdf_map=None, data_scope=None, engine="auto", return_type="auto",
          data_unchanged=False, undefined_namespace=CIM_NS, terms=False):
    """Run a SPARQL query over triplet data.

    Parameters
    ----------
    data : triplet DataFrame (pandas/polars) or DuckDB connection
        A polars LazyFrame is collected first, on every call: ``data_unchanged`` reuses
        no stored content digest for it.
    query_string : str
        SPARQL query. SELECT → DataFrame (columns = projected vars),
        ASK → bool, CONSTRUCT/DESCRIBE → triplet DataFrame.
    rdf_map : dict or str, optional
        Export schema — enables xsd-typed literals in the queried graph (optional).
    data_scope : INSTANCE_ID or iterable of them, optional
        Query only these instances; the objects of other instances are not
        visible. None = all.
    engine : str, default "auto"
        "qlever" (the fastest; built from source), "oxigraph" (fast; the
        pyoxigraph wheel) or "rdflib" (reference). "auto" picks the first
        available in that order.
    return_type : str, default "auto"
        Output flavor for data results: "auto" matches the input (polars in →
        polars out; pandas/duckdb → pandas), or explicit "pandas" / "polars" /
        "arrow". All SELECT values are lexical strings in every engine
        (triplets are all-string; consumers cast) — N-Triples terms with *terms*.
    data_unchanged : bool, default False
        True says that `data` and the `rdf_map` dict did not change since the last
        query with these same objects: the engine then skips the check of their
        content. If they did change, the answer comes from the old data. On the
        first query it has no effect.
    undefined_namespace : str, default CIM100
        Namespace for names the schema does not declare — every name when no
        rdf_map is given — so schema-less data answers ``cim:`` queries. The
        store keeps every row (the N-Quads ``export_undefined=True`` form).
    terms : bool, default False
        SELECT values as N-Triples terms instead of lexical strings: ``<iri>``,
        ``"text"`` with its ``^^<datatype>`` / ``@lang``, ``_:label`` (unbound →
        null) — the term kind of each binding, which a lexical string loses (a
        literal ``"urn:uuid:b1"`` and the node ``<urn:uuid:b1>``). The built-in
        engines read them from their SPARQL JSON results (:func:`json_terms`); the
        flag reaches an engine only when set, so a registered engine without it
        serves every other query unchanged.
    """
    if return_type not in ("auto", "pandas", "polars", "arrow"):
        raise ValueError(f"Unknown return_type: {return_type}")
    engine_name, engine_mod = get_engine(engine)
    if data_scope is not None:
        data_scope = [str(instance) for instance in instances(data_scope)]   # a null one names no graph
    return engine_mod.query(collected(data), query_string, rdf_map=rdf_map, data_scope=data_scope,
                            return_type=return_type, data_unchanged=data_unchanged,
                            undefined_namespace=undefined_namespace, **({"terms": True} if terms else {}))


def json_terms(payload, return_type="pandas"):
    """SPARQL JSON results (``application/sparql-results+json``) → a frame of N-Triples
    terms, one column per projected variable, null where a variable is unbound — the
    SELECT result of ``query(terms=True)`` on every engine."""
    results = json.loads(payload)
    names = results["head"]["vars"]
    rows = [[_term(binding.get(name)) for name in names] for binding in results["results"]["bindings"]]
    return to_return_type(pandas.DataFrame(rows, columns=names, dtype=object), return_type)


def _term(binding):
    """One SPARQL JSON binding → its N-Triples term (the N-Quads export's quoting)."""
    if binding is None:
        return None
    if binding["type"] == "uri":
        return f"<{binding['value']}>"
    if binding["type"] == "bnode":
        return f"_:{binding['value']}"
    text = f'"{escape_literal(binding["value"])}"'
    if "xml:lang" in binding:
        return f"{text}@{binding['xml:lang']}"
    return f"{text}^^<{binding['datatype']}>" if "datatype" in binding else text
