"""SPARQL reference engine — rdflib's built-in SPARQL 1.1.

Correctness-first reference; the data is loaded into an in-memory rdflib
Dataset via the N-Quads export — cached in-process by content key (see
_rdflib_loader), so the export/parse runs only on a cache miss, same logic
as the qlever engine's index cache. Scope is applied after loading (named
graphs), so one cached dataset serves all scopes.

Results follow the shared engine contract — all SELECT values are lexical
strings (triplets are all-string; consumers cast), decoded through rdflib's
SPARQL-CSV result serializer (measured ~1.5x faster than iterating the
result's term objects, and the same decode the oxigraph engine uses).
rdf_map still matters: typed literals in the loaded graph drive
comparisons/ORDER BY *inside* the query — only the returned representation
is string.
"""
import io
import logging

from importlib.util import find_spec

import pandas

from .._engine_detect import flavor, to_return_type
from .._rdflib_loader import _load_dataset, scoped_graph
from ..export import _loaded_iri_maps
from ..iri import CIM_NS, CLASS, RDF_TYPE, _mapped_local_id, decode_iri, local_id, local_key, local_value
from . import json_terms

if find_spec("rdflib") is None:  # registry contract: an unavailable engine fails at import
    raise ImportError("rdflib is not installed")

logger = logging.getLogger(__name__)



def query(data, query_string, rdf_map=None, data_scope=None, return_type="auto", data_unchanged=False,
          undefined_namespace=CIM_NS, terms=False):
    """Execute query_string over data; shape the result by query type (*terms*: SELECT
    values as N-Triples terms, from the JSON results)."""
    key, dataset = _load_dataset(data, rdf_map, data_unchanged, undefined_namespace=undefined_namespace)
    graph = scoped_graph(dataset, data_scope)
    result = graph.query(query_string)
    if return_type == "auto":
        return_type = "polars" if flavor(data) == "polars" else "pandas"

    if result.type == "ASK":
        return bool(result.askAnswer)
    if result.type in ("CONSTRUCT", "DESCRIBE"):
        iri_to_id, iri_to_value = _loaded_iri_maps(key, data, rdf_map)
        return to_return_type(_graph_to_triplets(result.graph, iri_to_id, iri_to_value), return_type)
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


def _graph_to_triplets(graph, iri_to_id=None, iri_to_value=None):
    """CONSTRUCT/DESCRIBE result graph → triplet DataFrame (ID/KEY/VALUE).

    Inverse of the N-Quads export conventions, with read_nquads' rules: IRIs
    decoded once, then local_id on subjects, local_key on predicates (rdf:type →
    'Type'), local_value on IRI objects (kind ``class`` on type rows; a guessed
    value that is a subject shortens like its ID), literals verbatim. A subject in
    *iri_to_id*, an object in the entries of its KEY in *iri_to_value*
    (``triplets.export._iri_maps`` of the data) is that ID / VALUE.
    INSTANCE_ID is None (a constructed graph has no source instance).

    Measured: serialize(format="nt") + read_nquads loses to this loop (~9%
    slower per 84k triples — rdflib's NT serializer overhead exceeds the
    vectorized decode gain), so the direct iteration stays.
    """
    iri_to_id, iri_to_value = iri_to_id or {}, iri_to_value or {}
    subjects = {str(subject) for subject in graph.subjects()}
    rows = []
    for subject, predicate, obj in graph:
        key = local_key(decode_iri(str(predicate)))
        if type(obj).__name__ == "Literal":
            value = str(obj)
        elif str(predicate) == RDF_TYPE:
            value = local_value(decode_iri(str(obj)), CLASS)
        else:
            iri = decode_iri(str(obj))
            value = iri_to_value.get(key, {}).get(iri)
            if value is None:
                value = (local_id if str(obj) in subjects else local_value)(iri)
        # Tuples are faster than dicts to convert to dataframe
        rows.append((_mapped_local_id(decode_iri(str(subject)), iri_to_id),  # ID
                     key,                                       # KEY
                     value,                                     # VALUE
                     None))                                     # INSTANCE_ID — constructed graph has no source instance

    # return_type conversion happens in _finalize
    return pandas.DataFrame(rows, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])

