"""SHACL engine — pyshacl, the reference. It has every SHACL constraint component.

The data is loaded into an rdflib graph through the N-Quads export. The shapes are ``CompiledShapes.graph``
without the malformed shapes, the sh:pattern values and the SERVICE queries pyshacl does not run (named in
``skipped_shapes``) and the SPARQL it cannot run (a ``triplets:invalidSparql`` finding).
"""
import logging
import re

import pandas

from types import SimpleNamespace

from importlib.util import find_spec

from ..iri import CIM_NS, SH_NS
from .._header import without_metadata
from .._rdflib_loader import load_dataset
from ._core import _table_ref
from .context import _scoped
from .shacl_ir import NOT_CODE, _mark_switched_off, _term, every_row, regex_error
from .shacl_pandas import NO_FOCUS, _defective, _invalid_sparql, _not_evaluated, _unchecked_target
from .shacl_report import VALIDATION_FAILURE, VIOLATION_COLUMNS, report_to_violations

if find_spec("pyshacl") is None:  # registry contract: an unavailable engine fails at import
    raise ImportError("pyshacl is not installed")

logger = logging.getLogger(__name__)


def pattern_error(regex, nested=False, flags=""):
    """Why pyshacl cannot run the sh:pattern text *regex* (Python's re), or None."""
    if "q" in flags:                             # pyshacl would read the quoted text as a regex
        return "pyshacl does not support the q of sh:flags"
    return regex_error(re.compile, regex)


def query_error(select):
    """Why pyshacl refuses the text of a sh:sparql query that SPARQL allows, or None. pyshacl would
    stop the whole run."""
    from pyshacl.helper.sparql_query_helper import SPARQLQueryHelper

    if SPARQLQueryHelper.has_service_regex.search(select):   # https://github.com/RDFLib/pySHACL/issues/329
        return ("pyshacl does not run a query with SERVICE and takes a name that ends with it, "
                "such as cim:Equipment.inService, for one")
    return None


def validate(data, compiled, rdf_map=None, data_scope=None, inference="none",
             advanced=True, abort_on_first=False, undefined_namespace=CIM_NS,
             ancestors=None, **kwargs):
    """Validate triplet data against compiled shapes; return a violations DataFrame.

    Parameters
    ----------
    data : triplet DataFrame (pandas/polars), arrow, or DuckDB connection
    compiled : CompiledShapes
        From ``triplets.validation.shacl.compile`` — this engine uses the shapes graph.
    rdf_map : dict, optional
        Scoped export schema (``schema_scope.scoped_rdf_map``) — xsd-typed
        literals and class IRIs in the data graph, and the exact reading of an
        IRI ``sh:value`` back into VALUE (``report_to_violations``); without it
        the form is guessed, and an ``http`` IRI with a ``#`` loses its namespace.
    ancestors : dict, optional
        ``schema_scope.class_ancestors`` map, given to pyshacl as ``rdfs:subClassOf``
        in ``ont_graph`` (already closed, so pyshacl's own closure adds nothing):
        ``sh:targetClass`` / ``sh:class`` see SHACL instances of ancestors.
        None passes no ``ont_graph``.
    data_scope : iterable of INSTANCE_ID, optional
        Validate only these instances' named graphs — data outside the scope
        is not loaded, so references into unscoped instances count as absent.
        Include dependency instances in the scope (or validate the full
        union, data_scope=None) for cross-instance checks. The objects the
        parsers add to every file (``iri.METADATA_TYPES``) are never loaded.
    inference, advanced, abort_on_first : passed to pyshacl.validate;
        abort_on_first also sets ``allow_warnings``, so only a Violation stops the run.
    **kwargs : *table* / *schema* / *table_name* (the relation of DuckDB data), and what
        every engine gets but this one does not use (*lexical*). ``shacl.validate`` raises
        TypeError for the options of the other engines (components, max_workers).
    """
    if compiled.graph is None:
        raise ValueError("schema-compiled (rdfs) shapes carry no SHACL graph — "
                         "the pyshacl engine cannot run them; use polars/pandas/duckdb")

    from pyshacl import validate as pyshacl_validate

    # filter before the export — data outside the scope and the objects the parsers
    # add to every file are never loaded
    data = without_metadata(_scoped(data, data_scope, _table_ref(data, **kwargs)))
    data_graph = load_dataset(data, rdf_map=rdf_map, undefined_namespace=undefined_namespace)
    ont_graph = _ontology_graph(ancestors, rdf_map, undefined_namespace) if ancestors else None

    defective, notes = _defective_queries(compiled, dict(data_graph.namespaces()))
    shapes_graph = _shapes_graph(compiled, defective)
    conforms, report_graph, _report_text = pyshacl_validate(
        data_graph, shacl_graph=shapes_graph, ont_graph=ont_graph,
        inference=inference, advanced=advanced, abort_on_first=abort_on_first,
        allow_warnings=abort_on_first,   # else pyshacl's abort_on_first also stops on a Warning
    )
    logger.debug("SHACL conforms=%s", conforms)
    if isinstance(report_graph, Exception):   # pyshacl returns its ValidationFailure in place of the report
        return pandas.concat([_not_validated(report_graph), notes], ignore_index=True)
    # with the schema an IRI sh:value is read exactly (a reference or a class of another
    # namespace stays whole, as the other engines report it); without one the form is guessed
    violations = report_to_violations(report_graph, shapes_graph=shapes_graph, rdf_map=rdf_map,
                                      undefined_namespace=undefined_namespace)
    return pandas.concat([violations, notes], ignore_index=True)


def _defective_queries(compiled, namespaces):
    """The run's SPARQL that rdflib cannot parse with the prefixes pyshacl gives it (an
    undeclared prefix, a syntax error), and the queries that project no ?this —
    pyshacl would raise on them and stop every shape:
    (the ``sh:sparql`` and ``sh:target`` triples to drop, the ``triplets:invalidSparql``
    Violations the other engines give a query no engine can run). A logical operator over a
    shape left without constraints is satisfied."""
    import rdflib

    SH = rdflib.Namespace(SH_NS)
    graph = compiled.graph
    notes, reasons = [pandas.DataFrame(columns=VIOLATION_COLUMNS)], {}
    rows = compiled.ir.to_dict("records")
    # pyshacl runs every query of the shapes graph, also those no compiled row holds (a shape
    # the compile skips, a SPARQL target of a shape without constraints): the other engines
    # judge nothing with them, so they go without a note
    for predicate in (SH.sparql, SH.target):
        for triple in graph.triples((None, predicate, None)):
            if reason := _query_error(graph, SH, triple, namespaces):
                reasons[triple] = reason
    for rule in (SimpleNamespace(**row) for row in every_row(rows) if row["component"] == "sh:sparql"):
        if reason := reasons.get((_term(rule.shape_id), SH.sparql, _term(rule.shapes[-1]))):
            notes.append(_invalid_sparql(rule.shape_id, rule.path, _not_evaluated(rule, reason), severity="Violation"))
    for shape in sorted({row["shapes"][0] for row in rows if row["target_by"] == "SPARQL"}):
        for target in graph.objects(_term(shape), SH.target):
            if reason := reasons.get((_term(shape), SH.target, target)):
                notes.append(_unchecked_target([shape], reason))
    return set(reasons), pandas.concat(notes, ignore_index=True).drop_duplicates(ignore_index=True)


def _query_error(graph, SH, triple, namespaces):
    """Why pyshacl cannot run the query of a ``sh:sparql`` or ``sh:target`` *triple*: a variable
    name it takes for one of its own (``$shapesGraph``, ``$PATHS``), a ``$PATH`` it does not fill in,
    rdflib's error preparing the query, or no ?this in its result. None when it runs.

    The query is prepared as pyshacl does it: with the data graph's *namespaces* (rdflib's query
    default) and the declarations pyshacl collects (``SPARQLQueryHelper.collect_prefixes``): those of
    each ``sh:prefixes`` node, and every ``owl:Ontology``'s unless that node is an ontology with
    declarations of its own."""
    import rdflib
    from pyshacl.helper.path_helper import shacl_path_to_sparql_path
    from rdflib.plugins.sparql import prepareQuery

    shape, predicate, node = triple
    select, path = graph.value(node, SH.select), graph.value(shape, SH.path)
    if select is None:
        return None
    ontologies = set(graph.subjects(rdflib.RDF.type, rdflib.OWL.Ontology))
    shared = {declaration for ontology in ontologies for declaration in graph.objects(ontology, SH.declare)}
    declarations = set()
    for holder in graph.objects(node, SH.prefixes):
        own = set(graph.objects(holder, SH.declare))
        declarations |= own if own and holder in ontologies else own | shared
    prefixes = {str(graph.value(declaration, SH.prefix)): str(graph.value(declaration, SH.namespace))
                for declaration in declarations}
    header = "".join(f"PREFIX {prefix}: <{namespace}>\n" for prefix, namespace in prefixes.items())
    if predicate == SH.sparql:   # pyshacl looks for its variables after a space or a bracket, in texts and comments too
        if taken := re.search(r"[\s{}()]([$?](?:PATH\w|shapesGraph)\w*)", select):
            return f"pyshacl reads {taken[1]} as a variable of its own"
        if path is not None:
            text = shacl_path_to_sparql_path(SimpleNamespace(graph=graph, objects=graph.objects), path, prefixes)
            select = re.sub(r"([\s{}()])[$?]PATH", lambda found: found[1] + text, select)
        if re.search(r"[\s{}()][$?]PATH", select) or re.search(r"[$?]PATH\b", NOT_CODE.sub("", select)):
            return "pyshacl fills in $PATH only in a property shape, after a space or a bracket"
    try:
        query = prepareQuery(header + select, initNs=namespaces)
    except Exception as error:                            # noqa: BLE001 — rdflib raises a bare Exception
        return _defective(error)
    projected = query.algebra.PV if query.algebra.name == "SelectQuery" else ()   # an ASK query has a PV too
    return None if rdflib.Variable("this") in projected else NO_FOCUS


def _not_validated(failure):
    """The one row of a run pyshacl gave up on (its ``ValidationFailure``: a sh:sparql
    query it does not accept, or any other cause it reports that way) — a
    ``triplets:validationFailure`` Violation without a focus node. pyshacl stops at the
    first such shape and names none, so the row has no SOURCE_SHAPE and pyshacl
    reports nothing else; ``shacl.validate`` lists the stop in ``skipped_shapes``."""
    reason = " ".join(str(getattr(failure, "message", failure)).split())
    logger.error("pyshacl stopped the validation: %s", reason)
    message = f"pyshacl stopped the validation — {reason} Nothing was evaluated: no data finding, the run is partial."
    return pandas.DataFrame([[None, None, None, VALIDATION_FAILURE, message, "Violation", None]],
                            columns=VIOLATION_COLUMNS)


def _shapes_graph(compiled, defective=frozenset()):
    """The shapes graph pyshacl validates with: the compiled graph without its
    malformed shapes (pyshacl would refuse the whole graph) — their triples, the
    references to them and the rows the compile drops over them — and its
    *defective* SPARQL nodes (``_defective_queries``), and with
    exactly the run's switched-off set marked ``sh:deactivated true``. A copy
    (prefixes included — pyshacl renders its messages with them) only when one
    of the two changes it — pyshacl (advanced=True) may mutate the graph it is
    given. Every triple with a malformed shape as object goes, not only the
    references the compile walked: pyshacl reads a list cell without rdf:first
    as a list without that member."""
    import rdflib

    base = compiled.base or compiled
    drops = {drop for _, _, drop in base._skipped if drop is not None} | defective
    if not drops and compiled.deactivated == base.deactivated:
        return compiled.graph
    graph = rdflib.Graph()
    for prefix, namespace in compiled.graph.namespaces():
        graph.bind(prefix, namespace, override=True, replace=True)
    graph += compiled.graph
    for drop in drops:   # a malformed shape's term (its triples and every reference to it) or a dropped row's triple
        for triple in [drop] if isinstance(drop, tuple) else [(drop, None, None), (None, None, drop)]:
            graph.remove(triple)
    return _mark_switched_off(graph, compiled)


def _ontology_graph(ancestors, rdf_map, undefined_namespace):
    """``rdfs:subClassOf`` triples of the ancestor map, as a pyshacl ont_graph.

    Same IRIs as the data graph's ``rdf:type``: one *undefined_namespace* for both.
    The instance data graph is not mutated.
    """
    import rdflib
    from .schema_scope import ancestor_triples

    graph = rdflib.Graph()
    for child, parent in ancestor_triples(ancestors, rdf_map, undefined_namespace):
        graph.add((rdflib.URIRef(child), rdflib.RDFS.subClassOf, rdflib.URIRef(parent)))
    return graph
