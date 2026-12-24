"""SPARQL engine — rdflib (pure Python, SPARQL 1.1).

The data is loaded into an rdflib Dataset through the N-Quads export. A loaded dataset is kept in the
process and used again for the same content (see _rdflib_loader). The scope is applied after loading
(named graphs), so one dataset serves every scope.

Every SELECT value is a string. An unbound variable and an empty string are both null. The ``rdf_map``
gives the literals their types, which decide comparisons and ORDER BY inside the query.
"""
import io
import logging
import threading

from importlib.util import find_spec

import pandas

from .._engine_detect import flavor, to_return_type
from .._rdflib_loader import literals_as_written, load_dataset, scoped_graph
from ..iri import CIM_NS, CLASS, RDF_TYPE, decode_iri, local_id, local_key, local_value
from . import json_terms

if find_spec("rdflib") is None:  # registry contract: an unavailable engine fails at import
    raise ImportError("rdflib is not installed")

logger = logging.getLogger(__name__)

# rdflib's SPARQL grammar (pyparsing) settles shared parser state on first use without a lock:
# two threads parsing at once can break it for the rest of the process
_PARSER_LOCK = threading.Lock()


def query(data, query_string, rdf_map=None, data_scope=None, return_type="auto", data_unchanged=False,
          undefined_namespace=CIM_NS, terms=False):
    """Execute query_string over data; shape the result by query type (*terms*: SELECT
    values as N-Triples terms, from the JSON results)."""
    dataset = load_dataset(data, rdf_map=rdf_map, data_unchanged=data_unchanged, undefined_namespace=undefined_namespace)
    graph = scoped_graph(dataset, data_scope)
    with _PARSER_LOCK, literals_as_written():   # a literal of the query as the data has it
        result = graph.query(query_string)
    if return_type == "auto":
        return_type = "polars" if flavor(data) == "polars" else "pandas"

    if result.type == "ASK":
        return bool(result.askAnswer)
    if result.type in ("CONSTRUCT", "DESCRIBE"):
        return to_return_type(_graph_to_triplets(result.graph), return_type)
    if terms:
        return json_terms(result.serialize(format="json"), return_type)
    return to_return_type(_select_to_dataframe(result), return_type)


def _select_to_dataframe(result):
    """SELECT result → DataFrame (columns = projected vars, lexical strings).

    The SPARQL-CSV serializer streams lexical forms (IRIs bare, literals
    unquoted; unbound → empty field → null) — the shared all-strings
    convention, same decode as the oxigraph engine."""
    payload = result.serialize(format="csv")
    return pandas.read_csv(io.BytesIO(payload), dtype=str, keep_default_na=False, na_values=[""])


def _graph_to_triplets(graph):
    """CONSTRUCT/DESCRIBE result graph → triplet DataFrame (ID/KEY/VALUE).

    Inverse of the N-Quads export conventions, with read_nquads' rules: IRIs
    decoded once, then local_id on subjects, local_key on predicates (rdf:type →
    'Type'), local_value on IRI objects (kind ``class`` on type rows; a guessed
    value that is a subject shortens like its ID), literals verbatim.
    INSTANCE_ID is None (a constructed graph has no source instance).
    This loop is faster than writing N-Triples and reading them with read_nquads.
    """
    subjects = {str(subject) for subject in graph.subjects()}
    rows = []
    for subject, predicate, obj in graph:
        if type(obj).__name__ == "Literal":
            value = str(obj)
        elif str(predicate) == RDF_TYPE:
            value = local_value(decode_iri(str(obj)), CLASS)
        else:
            value = (local_id if str(obj) in subjects else local_value)(decode_iri(str(obj)))
        # Tuples are faster than dicts to convert to dataframe
        rows.append((local_id(decode_iri(str(subject))),        # ID
                     local_key(decode_iri(str(predicate))),     # KEY
                     value,                                     # VALUE
                     None))                                     # INSTANCE_ID — constructed graph has no source instance

    # query converts it to the return_type (to_return_type)
    return pandas.DataFrame(rows, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])

