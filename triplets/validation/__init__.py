"""Validation over triplet data — three generic validations, scoped by the caller:

- ``shacl.validate`` — SHACL shapes;
- ``schema.validate_structure`` — the export schema's cardinality, datatypes
  and enumerations, per instance;
- ``schema.validate_associations`` — the reference types of associations, per
  source instance, against target instances and profiles;
- ``schema.validate`` runs both (associations need the referenced data loaded).

Each returns a violations DataFrame; ``report`` enriches, locates, joins and
exports it. The DataFrame accessor mirrors these paths for the functions that
take its object first (the data; the violations frame for ``report``):
``data.validation.shacl.validate(shapes)``,
``violations.validation.report.to_sarif(path=...)``.

Every input has a scope named after it: ``data`` + ``data_scope`` (INSTANCE_IDs),
``rdf_map`` + ``rdf_map_scope`` (profiles, merged — ``schema_scope``). Nothing
here reads instance headers; ``triplets.cgmes_tools.validate_by_header`` does.
``report.enrich`` adds the context columns in a separate call.

Engines (registry dispatch, mirroring triplets.parser / triplets.sparql):

- pyshacl — reference, spec-complete, rdflib-based; always available with the
  `validation` extra
- polars — compiled-IR executor (performance; one lazy plan per constraint,
  single collect_all; auto-preferred when polars is installed)
- pandas — compiled-IR executor (debugging; same complete registry and
  semantics, eager. sh:sparql delegates to triplets.sparql with optional
  max_workers; sh:node runs the compile-time-expanded referenced shape against
  the value nodes (on a node shape, the focus node); sh:nodeKind is decided by the rdf_map schema)
- duckdb — compiled-IR executor for larger-than-memory data (one SQL query
  per constraint against the triplets table, streams/spills via DuckDB;
  explicit engine="duckdb", not in auto — polars owns the in-memory fast path)

Compile once: ``shacl.compile(shapes)`` parses the shapes with rdflib exactly once
into ``CompiledShapes`` (shapes graph + flat constraint table, cached by
content hash and file names). Engines receive the compiled object::

    validate(data, compiled, rdf_map=None, data_scope=None, ancestors=None, **kwargs) → violations DataFrame

(``rdf_map`` the scoped schema, ``ancestors`` the ``class_ancestors`` map.)

pyshacl consumes the graph; the vectorized engines consume the IR (and cache
their own plan per engine in ``CompiledShapes.plans``) — they never touch
rdflib. sh:sparql IR rows and SPARQL targets are delegated to triplets.sparql
by the vectorized engines (pyshacl evaluates both itself via advanced=True).

A deliberate deviation from pyshacl: the datatype check inspects the raw
lexical form of VALUE (see shacl_pandas) — with ``lexical=True`` (default)
every engine's report carries the triplets:lexicalForm Warnings, with
``lexical=False`` none does.
"""
from ._core import get_engine, register_engine
from .schema_scope import class_ancestors, scoped_rdf_map
from . import report, schema, shacl  # noqa: F401 — public submodules

__all__ = ["register_engine", "get_engine", "class_ancestors", "scoped_rdf_map"]
