"""Validation of triplet data. Three validations; the caller says which data and which profiles:

- ``shacl.validate`` — SHACL shapes
- ``schema.validate_structure`` — cardinality, datatypes and enumerations of the export schema,
  for each instance
- ``schema.validate_associations`` — the class of each referenced object; load the referenced data too

``schema.validate`` runs both schema validations. Each function returns a DataFrame with one finding
per row. ``report`` adds columns to the findings, joins them and writes reports.

The accessor has the same paths: ``data.validation.shacl.validate(shapes)``,
``violations.validation.report.to_sarif(path=...)``.

Each input has its scope: ``data`` + ``data_scope`` (INSTANCE_IDs), ``rdf_map`` + ``rdf_map_scope``
(profiles, merged into one schema). The instance headers are not read here:
``triplets.cgmes_tools.validate_by_header`` does that.

Engines (the schema validations have the same ones, without pyshacl):

- polars — the fastest; "auto" picks it when it is installed
- pandas — the same findings as polars
- duckdb — for data larger than the memory; only with ``engine="duckdb"``
- pyshacl — the reference; it has every SHACL constraint component

``shacl.compile(shapes)`` reads the shapes once into ``CompiledShapes`` (the shapes graph and a table
of constraints). pyshacl uses the graph, the other engines the table. An engine is a module with this function::

    validate(data, compiled, rdf_map=None, data_scope=None, ancestors=None, **kwargs) → findings

with ``rdf_map`` the merged schema and ``ancestors`` the ``class_ancestors`` map.
"""
from ._core import get_engine, register_engine
from .schema_scope import class_ancestors, scoped_rdf_map
from . import report, schema, shacl  # noqa: F401 — public submodules

__all__ = ["register_engine", "get_engine", "class_ancestors", "scoped_rdf_map"]
