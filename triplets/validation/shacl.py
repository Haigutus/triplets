"""SHACL validation of triplet data.

``validate(data, shapes, ...)`` runs SHACL shapes over the data on the chosen
engine and returns a violations DataFrame (see ``triplets.validation``).
``compile(shapes)`` parses the shapes once into ``CompiledShapes``, which
``validate`` takes in place of the shapes to reuse the parse across runs.
"""
from __future__ import annotations

from datetime import datetime, timezone

from .._engine_detect import collected
from ..iri import CIM_NS, load_rdf_map, value_prefixes, value_types
from ._core import (_TO_ENGINE, _absolute_ids, _focus_kinds, _per_instance, _present, _report_metadata, _run, _subjects,
                    _scope, _table_ref, get_engine)
from .schema_scope import SCOPE_KEY, _class_ancestors, require_entries, scoped_rdf_map
from .shacl_ir import CompiledShapes, compile, without_value_sparql  # noqa: A001 — public API name
from .shacl_report import VALIDATION_FAILURE, has_violation

__all__ = ["validate", "compile", "CompiledShapes"]


# rows of one kind together, the same order in every run and on every engine; the rows of one
# finding stay in the order of their instances in the data
_ORDER = ["KEY", "VIOLATION_TYPE", "ID", "VALUE", "MESSAGE", "SOURCE_SHAPE"]


@_TO_ENGINE
def validate(data, shapes, rdf_map=None, data_scope=None, rdf_map_scope=None, engine="auto", lexical=True,
             undefined_namespace=CIM_NS, inheritance=False, deactivated_shapes=None, abort_on_first=False,
             **kwargs):
    """Validate triplet data against SHACL shapes; return a violations DataFrame.

    Parameters
    ----------
    data : triplet DataFrame (pandas/polars), arrow, or DuckDB connection
        A polars LazyFrame is collected first.
    shapes : str | path | list of paths | rdflib.Graph | CompiledShapes
        SHACL shapes (format auto-detected by extension). Pass the result of
        ``compile(shapes)`` to reuse the parsed shapes across validations.
    rdf_map : dict or str, optional
        Export schema — xsd-typed literals in the data graph, the schema-driven
        sh:nodeKind decision, the value space of the sh:lessThan /
        sh:lessThanOrEquals operands and the class inheritance (see
        ``inheritance``), from the profiles in ``rdf_map_scope``.
    data_scope : INSTANCE_ID or iterable of them, optional
        Validate only these instances' named graphs — data outside the scope
        is not loaded, so references into unscoped instances count as absent.
        Include dependency instances in the scope (or validate the full
        union, data_scope=None) for cross-instance checks.
    rdf_map_scope : profile identifier or sequence of them, optional
        The rdf_map profiles the run uses, merged into one: section keys
        (``"EQ"``) and/or declared profile IRIs; ``"*"`` = every section;
        None = the rdf_map's root entries. A scope without entries raises
        ValueError (see ``triplets.validation.schema_scope``).
    engine : str, default "auto"
        "polars" (performance), "pandas" (debugging), "duckdb"
        (larger-than-memory) or "pyshacl" (reference). "auto" picks
        polars → pandas → pyshacl; duckdb is always an explicit choice.
    lexical : bool, default True
        Report valid-but-narrower datatype forms (``"1"`` for xsd:float) as
        triplets:lexicalForm Warnings — a deliberate deviation from pyshacl,
        see shacl_pandas. The vectorized engines check them inline, pyshacl
        gets the pandas datatype check as a supplement. False skips the check
        on every engine (pyshacl: the pure pyshacl report); values outside the
        lexical space stay sh:datatype violations.
    undefined_namespace : str, default CIM100
        Namespace for names the schema does not declare (every name without
        an rdf_map) in the graph the sh:sparql constraints and pyshacl see.
    inheritance : bool, default False
        False matches the exact ``rdf:type`` only: plain SHACL reads
        ``rdfs:subClassOf`` from the data graph, and CIM files carry none. True:
        ``sh:targetClass`` and ``sh:class`` also match instances of subclasses,
        from the scoped profiles' ``inheritance`` lists
        (:func:`~triplets.validation.schema_scope.class_ancestors`; pyshacl: as
        ``rdfs:subClassOf`` in ``ont_graph``). The ancestor map is one per run,
        built from all profiles in ``rdf_map_scope``: same-named Class entries
        union their ``inheritance`` lists, and the closure goes only through
        ancestors that have a Class entry in the scope. No effect without an rdf_map.
    deactivated_shapes : shape IRI or iterable of them, optional
        The shapes to switch off for this run — replaces the set the graph
        declares (``compiled.deactivated``): None = the declared set, ``[]`` =
        every shape runs, the declared ones included; extend or reduce it
        freely. The NC validation aggregates switch off different shapes of a
        shared base this way, and one compile serves every aggregate
        (``CompiledShapes.active``).
    abort_on_first : bool, default False
        Stop at the first Violation — for a yes/no gate, not a full report.
        Warning and Info findings and ``triplets:invalidSparql`` / ``triplets:validationFailure`` rows never
        stop the run. The result holds the findings of the work finished
        before the stop, so engines agree on whether a Violation exists, not
        on the rows. polars / duckdb stop after the vectorized pass, pandas
        between rules, pyshacl after its first failing constraint (the lexical
        supplement is then skipped).
    **kwargs
        Passed on: ``table`` / ``schema`` / ``table_name`` (the relation of
        DuckDB data) and the chosen engine's own ``validate`` parameters (e.g.
        ``max_workers``, ``components``; pyshacl ``store``, ``inference``,
        ``advanced``). A keyword none of them takes raises TypeError before the run.

    Notes
    -----
    SHACL judges the merged graph of the run's instances, where a triple several
    of them state is one. The frame has a row for each instance to fix: a finding
    whose triple (ID, KEY, VALUE) is in two files is two rows, INSTANCE_ID naming
    the file's instance. A finding of no stated triple (an absent property, a
    count, a value found over an inverse or sequence path) is one row, its
    INSTANCE_ID null (``enrich`` attributes it). With one instance in
    ``data_scope`` every finding about the data has its INSTANCE_ID.
    The rows are sorted by KEY, VIOLATION_TYPE, ID and VALUE, the same on every
    engine and in every run.

    The returned frame carries the validation-run metadata in
    ``violations.attrs["validation"]`` (start/end timestamps and duration,
    engine, tool version, data/shape file names, shape and constraint counts,
    any shapes/components the run skipped, and ``aborted``: True when
    ``abort_on_first`` met a Violation) — every report exporter reads
    it, so SARIF, the sh:ValidationReport and the csv/excel exports tell the
    same story.
    """
    data = collected(data)
    engine_name, engine_mod = get_engine(engine)
    compiled = (shapes if isinstance(shapes, CompiledShapes) else compile(shapes)).active(deactivated_shapes)
    rdf_map = load_rdf_map(rdf_map)        # dict from here on — the engines and enrich take only dicts
    started = datetime.now(timezone.utc)   # after compile — duration is the run, cache-independent
    if not rdf_map and rdf_map_scope is not None:
        raise ValueError("rdf_map_scope names profiles of an rdf_map — pass the rdf_map too")
    scoped, notes = scoped_rdf_map(rdf_map, rdf_map_scope) if rdf_map else ({}, None)
    if rdf_map:
        require_entries(scoped[SCOPE_KEY], rdf_map_scope)
    ancestors = _class_ancestors(scoped[SCOPE_KEY]) if rdf_map and inheritance else None
    types = value_types(scoped[SCOPE_KEY]) if rdf_map else {}
    if engine_name != "pyshacl":   # pyshacl binds $this to the value node itself
        compiled = without_value_sparql(compiled, types, value_prefixes(scoped[SCOPE_KEY]) if rdf_map else {})
    table_ref = _table_ref(data, **kwargs)
    if data_scope is not None:   # None: one graph of every row, with or without an INSTANCE_ID
        data_scope = _scope(data, data_scope, table_ref)
    # one step before the engines, which filter the instances: every engine reads the same IDs
    with _absolute_ids(data, scoped, **kwargs) as (stepped, tables):
        kwargs = {**kwargs, **tables}
        violations = _run(stepped, compiled, engine_name, engine_mod, scoped, data_scope, lexical,
                          undefined_namespace=undefined_namespace, ancestors=ancestors,
                          abort_on_first=abort_on_first, **kwargs)
        violations = _focus_kinds(violations, compiled.ir, types,
                                  lambda ids: _subjects(stepped, ids, data_scope, _table_ref(stepped, **kwargs)))
        violations = _per_instance(violations, compiled.ir, stepped, data_scope, _table_ref(stepped, **kwargs))
    violations = _present(violations, compiled.ir, compiled.language).sort_values(_ORDER, ignore_index=True)
    violations.attrs["validation"] = _report_metadata(
        violations, data, compiled, engine_name, started, table_name=table_ref, notes=notes)
    # a run the engine gave up on (pyshacl's ValidationFailure) is partial: said where the coverage is read
    violations.attrs["validation"]["skipped_shapes"] += list(
        violations.loc[violations["VIOLATION_TYPE"] == VALIDATION_FAILURE, "MESSAGE"])
    violations.attrs["validation"]["aborted"] = abort_on_first and has_violation(violations)
    violations.attrs["validation"]["inheritance"] = bool(ancestors)   # applied: an rdf_map with classes, the flag on
    violations.attrs["validation"]["profiles"] = (scoped[SCOPE_KEY].get("ProfileMetadata", {}).get("sections")
                                                  if rdf_map else None)
    return violations
