"""Turtle and N-Triples as a triplets table that keeps every part of a statement: the SHACL compile reads the shapes with it.

One row for each triple of the file, in the columns ID, KEY, VALUE, INSTANCE_ID, CONTEXT:

- ID, KEY and VALUE are texts: an IRI in full, a blank node as ``_:label``, a literal without its quotes. No two files share
  the label of a blank node.
- CONTEXT is a struct with what the text of a VALUE does not tell, the CONTEXT_FIELDS: ``rdf_value_kind`` (iri, blank or
  literal), ``rdf_datatype`` (its IRI) and ``rdf_language``. An Arrow struct from cython_serd_arrow, a dict from python_rdflib.
"""
from __future__ import annotations

from .._registry import EngineRegistry

CONTEXT_FIELDS = ["rdf_value_kind", "rdf_datatype", "rdf_language"]

_REGISTRY = EngineRegistry(
    "parser_turtle", __package__,
    modules={
        "cython_serd_arrow": ".cython_serd_arrow",  # compiled extension, fastest
        "python_rdflib": ".python_rdflib",          # also reads RDF/XML and JSON-LD
    },
    hints={"cython_serd_arrow": "Build with: pixi run build-cython-pugixml-arrow "
                                "(or python setup_cython_parser.py build_ext --inplace).",
           "python_rdflib": "Install with: pip install triplets[validation]."},
    requires={"cython_serd_arrow": ("pyarrow",), "python_rdflib": ("rdflib",)},
)


def read_statements(content, syntax, base, blank_prefix, engine="auto"):
    """The *content* (bytes) of a file as the table above, a pandas.DataFrame, and its prefixes, {prefix: namespace}.

    *syntax*: "turtle" or "nt"; "xml" and "json-ld" are read with rdflib. *base*: the IRI that relative IRIs start from.
    *blank_prefix*: the first part of the labels of the blank nodes, one for each file.

    ValueError, with line and column, when the file is wrong (cython_serd_arrow; rdflib has its own exceptions)."""
    name, module = _REGISTRY.get(engine if syntax in ("turtle", "nt") else "python_rdflib")
    table, prefixes = module.read_statements(content, syntax, base, blank_prefix)
    if name == "cython_serd_arrow":
        import pandas
        table = table.to_pandas(types_mapper=pandas.ArrowDtype)
    return table, prefixes
