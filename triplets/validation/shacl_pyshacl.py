"""SHACL reference engine — pyshacl (spec-complete, rdflib-based).

Correctness-first reference; the data is loaded into an in-memory rdflib graph
via the N-Quads export. Consumes ``CompiledShapes.graph`` (shapes are parsed
once by the IR compiler) without its malformed shapes; the constraint table is
for the vectorized engines.
"""
import logging

import pandas

from importlib.util import find_spec

from ..iri import CIM_NS
from .._header import without_metadata
from .._rdflib_loader import load_dataset
from ..export.nquads_pandas import _node_ids
from ._core import _table_ref
from .context import _scoped
from .shacl_ir import _mark_switched_off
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

    shapes_graph = _shapes_graph(compiled)
    conforms, report_graph, _report_text = pyshacl_validate(
        data_graph, shacl_graph=shapes_graph, ont_graph=ont_graph,
        inference=inference, advanced=advanced, abort_on_first=abort_on_first,
        allow_warnings=abort_on_first,   # else pyshacl's abort_on_first also stops on a Warning
    )
    logger.debug("SHACL conforms=%s", conforms)
    if isinstance(report_graph, Exception):   # pyshacl returns its ValidationFailure in place of the report
        return _not_validated(report_graph)
    # with the schema an IRI sh:value is read exactly (a reference or a class of another
    # namespace stays whole, as the other engines report it); without one the form is guessed
    # a node the export wrote under a schema prefix reads back as the bare ID the data holds
    return report_to_violations(report_graph, shapes_graph=shapes_graph, rdf_map=rdf_map,
                                undefined_namespace=undefined_namespace, nodes=_node_ids(data, rdf_map))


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


def _shapes_graph(compiled):
    """The shapes graph pyshacl validates with: the compiled graph without its
    malformed shapes (pyshacl would refuse the whole graph) — their triples, the
    references to them and the rows the compile drops over them — and with
    exactly the run's switched-off set marked ``sh:deactivated true``. A copy
    (prefixes included — pyshacl renders its messages with them) only when one
    of the two changes it — pyshacl (advanced=True) may mutate the graph it is
    given. Every triple with a malformed shape as object goes, not only the
    references the compile walked: pyshacl reads a list cell without rdf:first
    as a list without that member."""
    import rdflib

    base = compiled.base or compiled
    drops = {drop for _, _, drop in base._skipped if drop is not None}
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
