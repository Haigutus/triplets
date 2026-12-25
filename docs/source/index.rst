triplets
========

RDF/XML toolkit for ENTSO-E/CGMES power grid data.

Parse, query and export CIM RDF/XML power-grid data as triplet DataFrames (pandas,
polars, DuckDB): SPARQL, SHACL and schema validation, Excel/CSV/CIM XML/N-Quads/NetworkX
exports.

.. toctree::
   :maxdepth: 1
   :caption: Getting Started

   quickstart

.. toctree::
   :maxdepth: 1
   :caption: Guides

   guides/terminology
   guides/parsers
   guides/exports
   guides/difference_models
   guides/export_schemas
   guides/sparql
   guides/validation
   guides/building
   guides/testing
   guides/development
   guides/migration_0.2_to_0.3
   guides/migration_0.0_to_0.1

.. toctree::
   :maxdepth: 2
   :caption: API Reference

   Package (engines, parse, caches) <triplets>
   Parser <triplets.parser>
   IRI contract <triplets.iri>
   Tools <triplets.tools>
   Export <triplets.export>
   SPARQL <triplets.sparql>
   Validation <triplets.validation>
   CLI <triplets.cli>
   CGMES Tools <triplets.cgmes_tools>
   RDFS Tools <triplets.rdfs_tools>
   rdf_parser (deprecated) <triplets.rdf_parser>
   Export Schema <triplets.export_schema>

Indices and tables
==================

* :ref:`genindex`
* :ref:`modindex`
* :ref:`search`
