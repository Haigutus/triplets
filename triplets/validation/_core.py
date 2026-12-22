"""Shared run plumbing of the validations: the engine registry, the engine pass and
the presentation and metadata passes every entry point (``shacl.validate``,
``schema.validate_structure``, ``schema.validate_associations``) runs."""
from __future__ import annotations

import contextlib
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any

import pandas

from .._engine_detect import flavor, instances
from .._keywords import forwards
from .._registry import EngineRegistry
from ..iri import CIM_NS, LITERAL, REFERENCE, absolute_ids, absolute_value, is_iri, local_value, split_iri
from .shacl_ir import MESSAGE_VARIABLE, _is_iri, _mark_switched_off, _term, is_literal
from .schema_ir import PRESENTED as _PRESENTED, schema_name
from .shacl_report import SHAPE_NOTES, VIOLATION_COLUMNS, has_violation
from .context import file_names as _file_names
from .value_space import pair_operands, range_bound


logger = logging.getLogger(__name__)

# Auto preference: first importable — polars (lazy, fast) → pandas (same
# semantics, eager) → pyshacl (spec reference). duckdb is deliberately NOT in
# auto: it is the explicit choice for larger-than-memory data (polars owns the
# in-memory fast path). The vectorized engines share the IR and judge sh:nodeKind
# by the schema; engine="reference" is pyshacl.
_REGISTRY = EngineRegistry(
    "validation", __package__,
    modules={
        "polars": ".shacl_polars",
        "pandas": ".shacl_pandas",
        "duckdb": ".shacl_duckdb",
        "pyshacl": ".shacl_pyshacl",
    },
    aliases={
        "reference": "pyshacl",
    },
    default_hint="Install with: pip install triplets[validation].",
    auto=["polars", "pandas", "pyshacl"],
    requires={"polars": ("polars",), "duckdb": ("duckdb",),
              "pyshacl": ("pyshacl", "rdflib")},
)
# engines whose datatype check already emits the lexical findings itself
_LEXICAL_BUILTIN = {"polars", "pandas", "duckdb"}


def register_engine(name: str, module: Any) -> None:
    """Register a custom validation engine for future extensibility."""
    _REGISTRY.register(name, module)


def get_engine(name: str = "auto"):
    """Resolve validation engine name (with aliases) and return (name, module)."""
    return _REGISTRY.get(name)


def _engine_validate(name):
    """The chosen engine's ``validate``: its named parameters are the engine's options."""
    return get_engine(name)[1].validate


# the entry points' **kwargs go to the table resolve, the engine pass and the engine
_TO_ENGINE = forwards(lambda: (_table_ref, _run), engine=_engine_validate)


def _run(data, compiled, engine_name, engine_mod, rdf_map, data_scope, lexical=True, undefined_namespace=CIM_NS,
         ancestors=None, abort_on_first=False, **kwargs):
    """One engine pass, plus the lexical datatype supplement when the engine
    does not emit it itself — raw violations, presentation columns not yet added."""
    violations = engine_mod.validate(data, compiled, rdf_map=rdf_map, data_scope=data_scope, lexical=lexical,
                                     undefined_namespace=undefined_namespace, ancestors=ancestors,
                                     abort_on_first=abort_on_first, **kwargs)
    if lexical and engine_name not in _LEXICAL_BUILTIN and not (abort_on_first and has_violation(violations)):
        from . import shacl_pandas
        tables = {name: kwargs[name] for name in ("table", "schema", "table_name") if name in kwargs}
        supplement = shacl_pandas.validate(data, compiled, rdf_map=rdf_map, data_scope=data_scope,
                                           components=("sh:datatype",), undefined_namespace=undefined_namespace,
                                           ancestors=ancestors, **tables)
        violations = pandas.concat([violations, supplement], ignore_index=True)
    # a value node without a path that is the focus node is held in ID alone, as the
    # report reader takes pyshacl's echo of it (shacl_report); a sh:sparql literal or name
    # IRI (class, enum) of the focus ID's text is another term
    echo = violations["KEY"].isna() & (violations["VALUE"] == violations["ID"])
    if "VALUE_KIND" in violations.columns:
        echo &= violations["VALUE_KIND"].isna() | (violations["VALUE_KIND"] == REFERENCE)
    if echo.any():
        violations["VALUE"] = violations["VALUE"].astype(object).where(~echo, None)
    # identical findings once: a property shape on a parent and a child node shape
    # both reach a subclass instance, the same triple sits in two instance files
    # (_per_instance names them), the lexical supplement repeats pyshacl (in its own words). The solutions of a
    # sh:sparql constraint are told apart by their message too: two that differ in
    # another variable than ?value are two findings, and by the term kind of ?value
    # (the class Breaker and the literal "Breaker")
    solution = violations["MESSAGE"].where(violations["VIOLATION_TYPE"] == "sh:sparql")
    kinds = ["VALUE_KIND"] if "VALUE_KIND" in violations.columns else []
    repeated = violations.assign(MESSAGE=solution).duplicated(subset=["ID", "KEY", "VALUE", "VIOLATION_TYPE",
                                                                      "SOURCE_SHAPE", "SEVERITY", "MESSAGE", *kinds])
    return violations.loc[~repeated].reset_index(drop=True)


def _focus_kinds(violations, ir, types, subjects):
    """ID_KIND (``iri.TERM_KINDS``) per row when a focus node is a literal. A focus that
    a ``sh:targetObjectsOf`` KEY gives has the term kind the export writes for that VALUE
    (:func:`~triplets.iri.absolute_value`: the KEY's schema entry, else the text — an IRI
    or UUID is a node, any other text a literal); a focus any other target gives is a
    node. When the targets of the row's shape give its ID both kinds, the ID is a node if
    it is a subject in the data (*subjects*: ids → the subjects among them), else a
    literal. No column when no focus is a literal. A frame with the column (the pyshacl
    report's terms) fills the rows without a kind (the lexical supplement) as nodes."""
    if "ID_KIND" in violations.columns:
        violations["ID_KIND"] = violations["ID_KIND"].fillna(REFERENCE)
        return violations
    targets = {}   # shape → the KEYs of its sh:targetObjectsOf, None for any other target
    for shape, target_by, target_on in zip(ir["shape_id"], ir["target_by"], ir["target_on"]):
        targets.setdefault(shape, set()).add(target_on if target_by == "VALUE" else None)
    targets = {shape: keys for shape, keys in targets.items() if keys != {None}}
    if not targets:                # no sh:targetObjectsOf: every focus is a node
        return violations

    def term_kinds(shape, focus):
        """The term kinds the targets of *shape* give *focus*."""
        if shape not in targets or pandas.isna(focus):
            return {REFERENCE}
        return {LITERAL if key is not None and absolute_value(key, str(focus), value_types=types)[0] == LITERAL
                else REFERENCE for key in targets[shape]}

    kinds = [term_kinds(shape, focus) for shape, focus in zip(violations["SOURCE_SHAPE"], violations["ID"])]
    if not any(LITERAL in kind for kind in kinds):
        return violations
    both = {focus for focus, kind in zip(violations["ID"], kinds) if len(kind) > 1}
    nodes = subjects(both) if both else set()
    violations["ID_KIND"] = [LITERAL if kind == {LITERAL} or (len(kind) > 1 and focus not in nodes) else REFERENCE
                             for focus, kind in zip(violations["ID"], kinds)]
    return violations


def _subjects(data, ids, data_scope=None, table_name="triplets"):
    """The *ids* that are a subject (an ID) in the data's *data_scope* instances (any input flavor)."""
    ids = [str(identifier) for identifier in ids]
    scope = None if data_scope is None else [str(instance) for instance in data_scope]
    kind = flavor(data)
    if kind == "duckdb":
        where = f"ID IN ({', '.join('?' for _ in ids)})"
        if scope is not None:
            where += f" AND INSTANCE_ID IN ({', '.join('?' for _ in scope) or 'NULL'})"
        return {row[0] for row in data.execute(f"SELECT DISTINCT ID FROM {table_name} WHERE {where}",
                                               [*ids, *(scope or [])]).fetchall()}
    if kind == "pyarrow":
        data = data.to_pandas(types_mapper=pandas.ArrowDtype)
    if kind == "polars":
        rows = data.filter(data["ID"].is_in(ids))
        if scope is not None:
            rows = rows.filter(rows["INSTANCE_ID"].is_in(scope))
        return set(rows["ID"].to_list())
    rows = data.loc[data["ID"].isin(ids)]
    if scope is not None:
        rows = rows.loc[rows["INSTANCE_ID"].astype(str).isin(scope)]
    return set(rows["ID"].astype(str))


# rows of one kind together, the same order in every run and on every engine; the rows of one
# finding stay in the order of their instances in the data
_ORDER = ["KEY", "VIOLATION_TYPE", "ID", "VALUE", "MESSAGE", "SEVERITY", "SOURCE_SHAPE"]


def _present(violations, ir, language):
    """The shared presentation pass — from the rules alone: EXPECTED /
    MESSAGE_SOURCE, the vocabulary-accurate violation types for non-SHACL
    constraint languages, and the order of the rows (``_ORDER``). What was found
    in the data is ``enrich``'s TARGET."""
    violations["EXPECTED"] = _expected(violations, ir)
    violations["MESSAGE_SOURCE"] = _message_sources(violations, ir)
    if language != "shacl":              # present vocabulary-accurate types, not fake SHACL
        violations["VIOLATION_TYPE"] = (violations["VIOLATION_TYPE"].map(_PRESENTED)
                                        .fillna(violations["VIOLATION_TYPE"]))
    return violations.sort_values(_ORDER, ignore_index=True)


@contextlib.contextmanager
def _absolute_ids(data, rdf_map, table=None, schema=None, table_name=None, **_other):
    """(*data* after :func:`~triplets.iri.absolute_ids`, the table keywords that read it) for one
    run — the validated IDs are the IRIs the N-Quads export writes, as in a parsed file. A DuckDB
    connection reads the step through a temporary view of the session (nothing is written to
    its database), dropped on exit; the keywords name the view. Without a step: *data* and no
    keywords."""
    stepped = absolute_ids(data, rdf_map, table=table, schema=schema, table_name=table_name)
    if stepped is data or flavor(data) != "duckdb":
        yield stepped, {}
        return
    view = f"triplets_absolute_ids_{uuid.uuid4().hex}"
    data.execute(f'CREATE TEMP VIEW "{view}" AS {stepped.sql_query()}')
    try:
        yield data, {"table": view, "schema": "temp"}
    finally:
        data.execute(f'DROP VIEW IF EXISTS temp."{view}"')


def _table_ref(data, table=None, schema=None, table_name=None, **_other):
    """The SQL relation the helper queries read: duckdb inputs resolve through
    the connection's configured table/schema exactly like the duckdb engine
    (call keywords → connection config → package default); other flavors never
    read it. Takes the entry point's whole **kwargs, the other keywords unread."""
    if flavor(data) == "duckdb":
        from ..tools.duckdb_engine import _resolve_table
        return _resolve_table(data, table=table, schema=schema, table_name=table_name)
    return table_name or "triplets"


def _shown(member):
    """A sh:in / sh:hasValue member as EXPECTED words it: an IRI by its local name, a literal
    as its text."""
    return local_value(str(member)) if is_iri(str(member)) and not is_literal(member) else str(member)


# what a violated constraint requires, worded from its IR parameter — the
# report states what IS allowed even when the authored message does not
_EXPECTED = {
    "sh:minCount": "at least {} value(s)".format,
    "sh:maxCount": "at most {} value(s)".format,
    "sh:minLength": "length >= {}".format,
    "sh:maxLength": "length <= {}".format,
    "sh:minInclusive": lambda params: f"value >= {range_bound(params)[1]}",
    "sh:maxInclusive": lambda params: f"value <= {range_bound(params)[1]}",
    "sh:minExclusive": lambda params: f"value > {range_bound(params)[1]}",
    "sh:maxExclusive": lambda params: f"value < {range_bound(params)[1]}",
    "sh:pattern": "value matching {}".format,
    "sh:datatype": "a {} value".format,
    "sh:class": "a reference to a {}".format,
    "sh:nodeKind": "an {} value".format,
    "sh:hasValue": lambda param: f"value {_shown(param)}",
    "sh:in": lambda params: "one of: " + ", ".join(dict.fromkeys(_shown(param) for param in params)),
    "triplets:range": lambda params: "a reference to one of: " + ", ".join(map(str, params)),
    "triplets:missing": lambda params: "a referenced object in the data, one of: " + ", ".join(map(str, params)),
    "sh:equals": "equal to {}".format,
    "sh:disjoint": "different from {}".format,
    "sh:lessThan": lambda params: f"less than {pair_operands(params)[0]}",
    "sh:lessThanOrEquals": lambda params: f"at most {pair_operands(params)[0]}",
    "sh:xone": lambda params: f"exactly one of {len(params)} alternatives",
}


def _expected(violations, ir):
    """EXPECTED column: the violated constraint's requirement in words."""
    params = {(rule.shape_id, rule.path, rule.component): rule.params
              for rule in ir.itertuples() if rule.component in _EXPECTED}

    def words(shape, key, violation_type):
        component = "sh:datatype" if violation_type == "triplets:lexicalForm" else violation_type
        value = params.get((shape, key, component))
        return None if value is None else _EXPECTED[component](value)

    rules = list(zip(violations["SOURCE_SHAPE"], violations["KEY"], violations["VIOLATION_TYPE"]))
    expected = {rule: words(*rule) for rule in set(rules)}   # worded once per rule, not per finding
    return [expected[rule] for rule in rules]


def _source_shapes(violations, compiled):
    """{shape id: N-Triples text} of the violated shapes' definitions (CBD) — the
    SHACL report embeds these so sh:sourceShape is never an empty node. Text, so
    the frame's attrs stay plain values; the blank-node labels in it are the
    compiled graph's, the ones SOURCE_SHAPE names (shacl_report.shape_triples
    reads them back unchanged). sh:deactivated as the run used it."""
    texts = {}
    if compiled.graph is None:           # schema-compiled IR — no shapes graph to embed
        return texts
    for shape in set(violations["SOURCE_SHAPE"].dropna().astype(str)):
        cbd = compiled.graph.cbd(_term(shape))
        if len(cbd):
            texts[shape] = _mark_switched_off(cbd, compiled).serialize(format="nt")
    return texts


def _message_sources(violations, ir):
    """Per row: "shacl" when the text is the shape's own sh:message (engines
    use it verbatim; post-pass suffixes append after it), else "engine"."""
    authored = tuple(sorted({rule.message for rule in ir.itertuples()
                             if isinstance(rule.message, str) and rule.message},
                            key=len, reverse=True))
    # the sh:sparql messages of a shape, their {?variable} placeholders filled with any values
    filled = {}
    for rule in ir.itertuples():
        if rule.component == "sh:sparql" and isinstance(rule.message, str) and MESSAGE_VARIABLE.search(rule.message):
            parts = MESSAGE_VARIABLE.sub("\0", rule.message).split("\0")
            filled.setdefault(rule.shape_id, []).append(re.compile(".*".join(map(re.escape, parts)), re.DOTALL))

    def is_authored(message, violation_type, shape):
        return message.startswith(authored) or (violation_type == "sh:sparql"
                                                and any(pattern.match(message) for pattern in filled.get(shape, ())))
    return ["shacl" if isinstance(message, str) and is_authored(message, violation_type, shape) else "engine"
            for message, violation_type, shape in zip(violations["MESSAGE"], violations["VIOLATION_TYPE"],
                                                      violations["SOURCE_SHAPE"])]


def _concat_instances(frames):
    """The per-instance raw frames as one, each row carrying the INSTANCE_ID it was found in."""
    return (pandas.concat(frames, ignore_index=True) if frames
            else pandas.DataFrame(columns=[*VIOLATION_COLUMNS, "INSTANCE_ID"]))


def _schema_metadata(compiled, rdf_map, engine_name, started, data, table_name, sections):
    """Run metadata of the schema validations (no shapes graph, rdfs language)."""
    import triplets

    finished = datetime.now(timezone.utc)
    return {
        "started_at": _iso(started),
        "generated_at": _iso(finished),
        "duration_seconds": round((finished - started).total_seconds(), 3),
        "engine": engine_name,
        "creator": f"triplets {triplets.__version__}",
        "source": _source_labels(data, table_name=table_name),
        # the entry point's own argument: the compile below it was handed the loaded dict
        "references": [schema_name(rdf_map)],
        "compiled_hash": compiled.hash,
        "language": "rdfs",
        "profiles": sections,
        "node_shapes": compiled.stats["node_shapes"],
        "constraints": compiled.stats["constraints"],
        "skipped_shapes": list(compiled.stats["skipped_shapes"]),
        "relaxed_constraints": list(compiled.stats["relaxed_constraints"]),
        "skipped_components": sorted(compiled.plans.get(engine_name, ((), (), ()))[2]),
        "source_shapes": {},
    }


def _numbered(table_name):
    """The DuckDB table or view with the number of each row, to ORDER BY."""
    return f"(SELECT *, row_number() OVER () AS _row FROM {table_name})"


def _rows(data, keys, ids=None, instances=None, table_name="triplets"):
    """The data's ID, KEY, VALUE, INSTANCE_ID rows at *keys*, of the *ids* and *instances*
    (None: every one), in data order, as a pandas frame, compared and returned as text
    whatever the column types; a row with a missing ID, KEY or VALUE is no triple and is
    left out (any input flavor)."""
    triple = ["ID", "KEY", "VALUE"]
    columns = [*triple, "INSTANCE_ID"]
    wanted = {column: [str(value) for value in values]
              for column, values in (("KEY", keys), ("ID", ids), ("INSTANCE_ID", instances)) if values is not None}
    kind = flavor(data)
    if kind == "duckdb":
        where = " AND ".join(f"{column}::VARCHAR IN (SELECT unnest(?::VARCHAR[]))" for column in wanted)
        rows = pandas.DataFrame(data.execute(f"SELECT {', '.join(columns)} FROM {_numbered(table_name)} "
                                             f"WHERE {where} ORDER BY _row",
                                             list(wanted.values())).fetchall(), columns=columns)
    elif kind == "polars":
        for column, values in wanted.items():
            data = data.filter(data[column].cast(str).is_in(values))
        rows = data.select(columns).to_pandas()
    else:
        rows = data.to_pandas(types_mapper=pandas.ArrowDtype) if kind == "pyarrow" else data
        for column, values in wanted.items():
            rows = rows.loc[(rows[column] if column == "KEY" else rows[column].astype(str)).isin(values)]
        rows = rows[columns]
    return rows.dropna(subset=triple).astype(dict.fromkeys(triple, str))


def _per_instance(violations, ir, data, data_scope=None, table_name="triplets"):
    """The findings of a merged-graph run, one row per instance to fix: a finding whose triple
    (ID, KEY, VALUE) several of the run's instances state is a row for each, INSTANCE_ID naming
    it, in data order. A finding of no stated triple (an absent property, a count, a value
    found over an inverse or sequence path) stays one row without an INSTANCE_ID. In a run of
    one instance every finding is that instance's."""
    if data_scope is not None and len(data_scope) == 1:
        instance = pandas.Series(str(data_scope[0]), index=violations.index, dtype=object)
        return violations.assign(INSTANCE_ID=instance.mask(violations["VIOLATION_TYPE"].isin(SHAPE_NOTES), None))
    triple = ["ID", "KEY", "VALUE"]
    stepped = ir.loc[ir["inverse"].astype(bool) | ir["via_type"].astype(bool), "shape_id"]   # VALUE is not the KEY's
    stated = violations[triple].notna().all(axis=1) & ~violations["SOURCE_SHAPE"].isin(stepped)
    if not stated.any():
        return violations.assign(INSTANCE_ID=pandas.Series(None, index=violations.index, dtype=object))
    found = violations.loc[stated, triple].astype(str)
    rows = _rows(data, found["KEY"].unique(), found["ID"].unique(), data_scope, table_name).dropna()
    rows = rows.astype({"INSTANCE_ID": str}).drop_duplicates()
    holders = found.rename_axis("ROW").reset_index().merge(rows, on=triple).set_index("ROW")["INSTANCE_ID"]
    return violations.join(holders.astype(object)).reset_index(drop=True)


def _instance_triples(data, instances, keys, table_name="triplets"):
    """{INSTANCE_ID: {(ID, KEY, VALUE)}} of the *instances*' rows at *keys* — one pass
    over the data for every source instance (any input flavor)."""
    triples = {}
    if instances and keys:
        for *triple, instance in _rows(data, keys, None, instances, table_name).itertuples(index=False, name=None):
            triples.setdefault(str(instance), set()).add(tuple(triple))
    return triples


def _profile_column(violations, sections):
    """PROFILE: the list of scoped section keys on every row (None for the root entries)."""
    return pandas.Series([None if sections is None else list(sections) for _ in range(len(violations))],
                         index=violations.index, dtype=object)


def _instances(data, table_name="triplets"):
    """Every INSTANCE_ID in the data, in first-seen order (any input flavor)."""
    kind = flavor(data)
    if kind == "duckdb":
        return [row[0] for row in data.execute(f"SELECT INSTANCE_ID FROM {_numbered(table_name)} "
                                                f"GROUP BY INSTANCE_ID ORDER BY min(_row)").fetchall()]
    if kind == "pyarrow":
        data = data.to_pandas(types_mapper=pandas.ArrowDtype)
    if kind == "polars":
        return data["INSTANCE_ID"].unique(maintain_order=True).to_list()
    return data["INSTANCE_ID"].unique().tolist()


def _scope(data, data_scope, table_name="triplets"):
    """The INSTANCE_IDs to validate, as text: those of *data_scope* that the data holds, every one
    for None. What is left out is logged: an ID the data does not hold, rows without an ID, no data."""
    found = _instances(data, table_name)
    loaded = [str(instance) for instance in found if not pandas.isna(instance)]
    if data_scope is None:
        if len(loaded) < len(found) or not found:
            logger.warning("not validated: %s", "rows without an INSTANCE_ID" if found else "the data is empty")
        return loaded
    wanted = instances(data_scope)
    if absent := [instance for instance in wanted if instance not in loaded]:
        logger.warning("not validated: no INSTANCE_ID %s in the data", ", ".join(absent))
    return [instance for instance in wanted if instance in loaded]


def _report_metadata(violations, data, compiled, engine_name, started, table_name="triplets", notes=None):
    """The validation-run facts every report exporter reads (violations.attrs).

    Coverage (skipped_shapes / skipped_components) is what THIS run did not
    evaluate: the schema merge's skips in *notes* (every engine), compile-level skips
    plus the engine's own gaps for vectorized engines — only the malformed shapes'
    entries for the spec-complete pyshacl reference engine. relaxed_constraints: the
    merge's loosened checks.
    """
    import triplets

    finished = datetime.now(timezone.utc)
    notes = notes or {"skipped_shapes": [], "relaxed_constraints": []}
    if engine_name == "pyshacl":
        skipped_shapes = [*notes["skipped_shapes"], *compiled.stats.get("malformed_shapes", [])]
        skipped_components = []
    else:
        skipped_shapes = [*notes["skipped_shapes"], *compiled.stats.get("skipped_shapes", [])]
        skipped_components = sorted({*compiled.stats.get("unknown_components", ()),
                                     *compiled.plans.get(engine_name, ((), (), ()))[2]})
    return {
        "started_at": _iso(started),
        "generated_at": _iso(finished),
        "duration_seconds": round((finished - started).total_seconds(), 3),
        "engine": engine_name,
        "creator": f"triplets {triplets.__version__}",
        "source": _source_labels(data, table_name=table_name),
        "references": list(compiled.sources),
        "compiled_hash": compiled.hash,
        "deactivated_shapes": sorted(compiled.deactivated),
        "node_shapes": compiled.stats.get("node_shapes", 0),
        "constraints": compiled.stats.get("constraints", 0),
        "language": compiled.language,
        "skipped_shapes": skipped_shapes,
        "relaxed_constraints": list(notes["relaxed_constraints"]),
        "skipped_components": skipped_components,
        "anonymous_shapes": _anonymous_shapes(violations, compiled),
        # the violated shapes' definitions as N-Triples — the SHACL report embeds
        # them; SARIF properties and the csv/excel sidecars skip this key
        "source_shapes": _source_shapes(violations, compiled),
    }


def _anonymous_shapes(violations, compiled):
    """{blank-node label: stable name} of the violated shapes without an IRI — the label
    is new at every parse, the stable name is the shape part of the SARIF ruleId: the
    nearest named shape above it, its path, and eight hex digits of the SHA-1 of that
    shape's IRI and the canonical definition (``BreakerShape.IdentifiedObject.name-5c1d07aa``;
    ``BreakerShape-5c1d07aa`` without a path, ``shape-5c1d07aa`` with no named shape
    above). Two anonymous shapes of one parent and path have two names."""
    labels = {shape for shape in violations["SOURCE_SHAPE"].dropna().astype(str) if not _is_iri(shape)}
    if not labels or compiled.graph is None:
        return {}
    ir = (compiled.base or compiled).ir
    rows = ir.loc[ir["shape_id"].isin(labels)].drop_duplicates("shape_id").set_index("shape_id")
    stable = {}
    for label in sorted(labels):
        lineage = rows.at[label, "shapes"] if label in rows.index else ()
        lineage = lineage[:lineage.index(label)] if label in lineage else ()   # the shapes above it
        path = rows.at[label, "path"] if label in rows.index else None
        named = next((shape for shape in reversed(lineage) if _is_iri(shape)), None)
        name = ".".join(filter(None, (split_iri(named)[1] if named else "shape", path if isinstance(path, str) and named else None)))
        stable[label] = f"{name}-{_definition_digest(compiled.graph, label, named)}"
    return stable


def _definition_digest(graph, label, parent=None):
    """Eight hex digits of the SHA-1 of a blank-node shape's definition (CBD), its
    blank nodes labelled canonically, and the IRI of the named shape above it: the
    same for the same Turtle in every parse."""
    import hashlib
    from rdflib.compare import to_canonical_graph

    lines = sorted(to_canonical_graph(graph.cbd(_term(label))).serialize(format="nt").splitlines())
    return hashlib.sha1("\n".join([parent or "", *lines]).encode("utf-8")).hexdigest()[:8]


def _iso(moment):
    """UTC datetime → Zulu ISO string — one lexical form across RDF and SARIF."""
    return moment.isoformat().replace("+00:00", "Z")


def _source_labels(data, table_name="triplets"):
    """The distinct file names of the data's instances, any input flavor — the
    names context.enrich writes as INSTANCE_LABEL (context.file_names)."""
    return list(dict.fromkeys(_file_names(data, table_name).values()))
