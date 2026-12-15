"""SHACL reference engine — pyshacl (spec-complete, rdflib-based).

Correctness-first reference; the data is loaded into an in-memory rdflib graph
via the N-Quads export. Consumes ``CompiledShapes.graph`` (shapes are parsed
once by the IR compiler) without its malformed shapes and without the SPARQL
rdflib cannot parse (reported as the other engines report it); the constraint
table is for the vectorized engines.
"""
import logging

import pandas

from types import SimpleNamespace

from importlib.util import find_spec

from ..iri import CIM_NS, SH_NS
from .._header import without_metadata
from .._rdflib_loader import load_dataset
from ._core import _table_ref
from .context import _scoped
from .shacl_ir import _mark_switched_off, _nested, _term
from .shacl_pandas import _defective, _invalid_sparql, _not_evaluated, _unchecked_target
from .shacl_report import VALIDATION_FAILURE, VIOLATION_COLUMNS, report_to_violations

if find_spec("pyshacl") is None:  # registry contract: an unavailable engine fails at import
    raise ImportError("pyshacl is not installed")

logger = logging.getLogger(__name__)


def validate(data, compiled, rdf_map=None, data_scope=None, inference="none",
             advanced=True, abort_on_first=False, store="memory", undefined_namespace=CIM_NS,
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
    **kwargs : other engines' options (components, max_workers, table_name, lexical) —
        accepted and ignored, per the shared engine contract.
    store : str, default "memory"
        rdflib store backend for the data graph (see ``load_dataset``):
        "oxigraph" loads through the oxigraph engine's cached store
        (Rust N-Quads parse instead of rdflib's Python parser); "auto" picks
        it when pyoxigraph + oxrdflib are installed. Measured (2026-07-12):
        results are identical, but memory stays the default — pyshacl
        force-clones the data graph into rdflib Memory regardless
        (advanced=True), and the clone through the oxrdflib wrapper costs
        more than the Rust parse saves (95k warm: 1.8 s vs 1.2 s; 1.14M
        load+clone: 40 s vs 33 s). The store holds the validated rows (the
        scope, without the parser's metadata objects), cached by their content.
    """
    if compiled.graph is None:
        raise ValueError("schema-compiled (rdfs) shapes carry no SHACL graph — "
                         "the pyshacl engine cannot run them; use polars/pandas/duckdb")

    from pyshacl import validate as pyshacl_validate

    # filter before the export — data outside the scope and the objects the parsers
    # add to every file are never loaded
    data = without_metadata(_scoped(data, data_scope, _table_ref(data, **kwargs)))
    data_graph = load_dataset(data, rdf_map=rdf_map, store=store, undefined_namespace=undefined_namespace)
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
    undeclared prefix, a syntax error) — pyshacl would raise on it and stop every shape:
    (shapes graph terms to drop, the ``triplets:invalidSparql`` Violations the other
    engines give a query no engine can run). A sh:sparql constraint — under a logical
    operator, sh:node or sh:property too — drops its constraint node (an operator member
    left without constraints is satisfied), a SPARQL target that ``sh:target`` of its
    NodeShape."""
    import rdflib

    SH = rdflib.Namespace(SH_NS)
    graph = compiled.graph
    drops, notes, errors = set(), [pandas.DataFrame(columns=VIOLATION_COLUMNS)], {}
    rows = compiled.ir.to_dict("records")
    for rule in (SimpleNamespace(**row) for row in _sparql_rows(rows)):
        node = _term(rule.shapes[-1])
        if node not in errors:   # one parse per query: a constraint repeats per target and sh:node use
            errors[node] = _query_error(graph, SH, node, namespaces)
        if error := errors[node]:
            drops.add(node)
            notes.append(_invalid_sparql(rule.shape_id, rule.path, _not_evaluated(rule, error), severity="Violation"))
    for shape in sorted({row["shapes"][0] for row in rows if row["target_by"] == "SPARQL"}):
        for target in graph.objects(_term(shape), SH.target):
            if graph.value(target, SH.select) is not None and (error := _query_error(graph, SH, target, namespaces)):
                drops.add(target)
                notes.append(_unchecked_target([shape], _defective(error)))
            errors[target] = None
    # pyshacl runs every query of the shapes graph, also those no compiled row holds (a shape
    # the compile skips, a SPARQL target of a shape without constraints): the other engines
    # judge nothing with them, so they go without a note
    for predicate in (SH.sparql, SH.target):
        for node in set(graph.objects(None, predicate)) - errors.keys():
            if graph.value(node, SH.select) is not None and _query_error(graph, SH, node, namespaces):
                drops.add(node)
    return drops, pandas.concat(notes, ignore_index=True).drop_duplicates(ignore_index=True)


def _sparql_rows(rows):
    """Every sh:sparql row of the IR row dicts *rows*, the nested ones included."""
    for row in rows:
        if row["component"] == "sh:sparql":
            yield row
        for member in _nested(row["component"], row["params"]):
            yield from _sparql_rows(member)


def _query_error(graph, SH, node, namespaces):
    """rdflib's error preparing the sh:select of a SPARQL *node* as pyshacl runs it — after
    the data graph's *namespaces* (rdflib's query default) and the declarations pyshacl
    collects (``SPARQLQueryHelper.collect_prefixes``): those of each ``sh:prefixes`` node, and
    every ``owl:Ontology``'s unless that node is an ontology with declarations of its own.
    None when it parses."""
    import rdflib
    from rdflib.plugins.sparql import prepareQuery

    ontologies = set(graph.subjects(rdflib.RDF.type, rdflib.OWL.Ontology))
    shared = {declaration for ontology in ontologies for declaration in graph.objects(ontology, SH.declare)}
    declarations = set()
    for holder in graph.objects(node, SH.prefixes):
        own = set(graph.objects(holder, SH.declare))
        declarations |= own if own and holder in ontologies else own | shared
    header = "".join(f"PREFIX {graph.value(declaration, SH.prefix)}: <{graph.value(declaration, SH.namespace)}>\n"
                     for declaration in declarations)
    try:
        prepareQuery(header + str(graph.value(node, SH.select)), initNs=namespaces)
    except Exception as error:                            # noqa: BLE001 — rdflib raises a bare Exception
        return error
    return None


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
