"""SHACL polars engine.

The rules become LazyFrame plans on a shared base: one or a few plans for all rules of a component in
``BATCH_BUILDERS``, one plan per rule for the others. One ``polars.collect_all`` runs them all in
parallel, a second one the rules with a SPARQL target. The IDs of each class, the set of all IDs and
the values of the paths with steps (``_Context.add_paths``) are made once for each of the two and used
by all its plans. Keep it so: no Python function per value, no collect per constraint.

The findings are the same as with the pandas engine. sh:or, sh:and, sh:xone, sh:not, sh:node, sh:property
and sh:sparql (``FALLBACK_COMPONENTS``) run in the pandas engine. The IDs of a SPARQL target come from
``shacl_pandas.sparql_targets``, once per run.

The split rules are cached in ``CompiledShapes.plans["polars"]`` — the
IR is split and normalized once per compiled shapes, then only re-bound to
new data.

sh:pattern runs on Rust regex; a pattern it does not know (look-around, a
backreference) runs in the pandas engine (``shacl_ir.split_rules``).
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pandas
import polars

from .._engine_detect import to_pandas, to_polars
from .._header import of_instances, without_metadata
from .schema_scope import ancestor_pairs
from .shacl_report import VIOLATION_COLUMNS, has_violation
from .shacl_ir import (datatype_spec, holds_names, judges_texts, message, number_members, path_key, path_steps, regex_error,
                       rule_members, split_rules, target_class, value_node_kind, value_text, FALLBACK_COMPONENTS, SchemaContext)
from ..iri import CIM_NS, CLASS, ENUM, REFERENCE, REFERENCE_LIKE, TYPE_KEY, UUID_RE, iri_polars
from . import shacl_pandas, value_space

_COLUMNS = ("ID", "KEY", "VALUE", "INSTANCE_ID")


class _Context(SchemaContext):
    """Lazy base + eagerly materialized shared indices (built once per ``collect_all``)."""

    def __init__(self, frame, rdf_map=None, ancestors=(), targets=None, lexical=True, undefined_namespace=CIM_NS,
                 count_elements=False, known_classes=frozenset()):
        super().__init__(rdf_map, lexical, undefined_namespace, count_elements)
        self.base = frame.lazy()
        self.paths = _NO_ROWS        # the values of the paths with steps, as rows under the path's KEY (add_paths)
        # a set: an ID typed in several instances repeats its Type row, and every
        # join on these rows (batch path rows, triplets:range) would count its values again
        type_rows = frame.filter(polars.col("KEY") == TYPE_KEY).select("VALUE", "ID").unique()
        # the objects' own Type rows — what triplets:range judges
        self.types = type_rows.rename({"VALUE": "CLASS"}).lazy()
        # every ID with a Type row — the objects a reference can resolve to
        self.typed_ids = type_rows["ID"].unique().implode()
        # those typed with a class the run defines — the references triplets:range judges
        self.known_ids = type_rows.filter(polars.col("VALUE").is_in(list(known_classes)))["ID"].unique().implode()
        # class membership: Type rows plus each ancestor class (schema inheritance)
        if ancestors:
            pairs = polars.DataFrame(ancestors, schema={"VALUE": polars.String, "ANCESTOR": polars.String}, orient="row")
            wider = type_rows.join(pairs, on="VALUE").select(polars.col("ANCESTOR").alias("VALUE"), "ID")
            type_rows = polars.concat([type_rows, wider]).unique()
        self.membership = type_rows.rename({"VALUE": "CLASS"}).lazy()
        self._class_ids = {key[0]: part["ID"] for key, part
                           in type_rows.partition_by("VALUE", as_dict=True).items()}
        # is_in wants the membership collection as one list value (imploded);
        # precompute per class so thousands of rule plans share them.
        self._class_ids_imploded = {key: ids.implode()
                                    for key, ids in self._class_ids.items()}
        self._all_ids = frame["ID"].unique().implode()
        self._frame = frame
        self._subjects = {}   # (column, KEY) → (ids, imploded) for KEY / VALUE targets
        self._targets = {}    # SPARQL target query → (ids, imploded), from shacl_pandas.sparql_targets
        for query, ids in (targets or {}).items():
            ids = polars.Series("ID", list(ids), dtype=polars.Utf8)
            self._targets[query] = (ids, ids.implode())

    def class_ids(self, class_name):
        """Flat ID Series (plan *data*, e.g. focus_frame)."""
        return self._class_ids.get(class_name, _NO_IDS)

    def class_ids_in(self, class_name):
        """Imploded ID Series for is_in membership tests."""
        return self._class_ids_imploded.get(class_name, _NO_IDS_IMPLODED)

    @property
    def all_ids(self):
        return self._all_ids

    def _ids_of(self, key, column):
        """(ids, imploded) of the KEY's rows at *column* — ID (targetSubjectsOf)
        or VALUE (targetObjectsOf), computed once per KEY."""
        cache_key = (column, key)
        if cache_key not in self._subjects:
            ids = self._frame.filter(polars.col("KEY") == key).select(
                (self.nodes(key) if column == "VALUE" else polars.col(column)).alias("ID"))["ID"].drop_nulls().unique()
            self._subjects[cache_key] = (ids, ids.implode())
        return self._subjects[cache_key]

    def nodes(self, key):
        """The VALUE column under *key* as focus nodes: a class or enumeration value
        is the IRI it stands for (``shacl_ir.holds_names``), any other VALUE its text."""
        if not holds_names(key, self.value_types):
            return polars.col("VALUE")
        if prefix := self.value_prefixes.get(key):   # iri.value_prefixes: namespace + value
            return iri_polars.absolute_name("VALUE", undefined_namespace=prefix)
        return iri_polars.absolute_name("VALUE", self.namespaces, self.undefined_namespace)

    def _focus(self, rule):
        """(flat IDs, imploded IDs) the rule applies to, by ``target_by``."""
        by = rule.target_by
        if by == "SPARQL":
            return self._targets[rule.target_on]
        if by == "KEY":
            return self._ids_of(rule.target_on, "ID")
        if by == "VALUE":
            return self._ids_of(rule.target_on, "VALUE")
        if by == "ID":
            ids = polars.Series("ID", [rule.target_on], dtype=polars.Utf8)
            return ids, ids.implode()
        return self.class_ids(rule.target_on), self.class_ids_in(rule.target_on)

    def add_targets(self, rules):
        """Add the focus nodes of the *rules* not targeted by class to the class membership the batched
        plans join on, each target as a class of its own (``target_class``)."""
        targets = {target_class(rule): rule for rule in rules if rule.target_by != "Type"}
        self.membership = polars.concat([self.membership.select("CLASS", "ID"), *(
            polars.LazyFrame({"ID": self.focus_ids(rule)}).select(polars.lit(name).alias("CLASS"), "ID")
            for name, rule in targets.items())])

    def focus_ids(self, rule):
        """Flat focus ID Series (plan data, e.g. focus_frame)."""
        return self._focus(rule)[0]

    def focus_ids_in(self, rule):
        """Imploded focus IDs for is_in membership tests."""
        return self._focus(rule)[1]

    def add_paths(self, rules):
        """Find the values of every path with steps among the *rules*, once for all of them (``shacl_ir.path_steps``):
        one join per step, from the VALUEs of the step before; a VALUE without a row for the next step ends
        there. They become rows (ID, KEY, VALUE) under the path's KEY, each once."""
        steps = polars.DataFrame(path_steps(rules), orient="row", schema={
            "PATH": polars.Utf8, "WAY": polars.Int64, "STEP": polars.Int64, "LAST": polars.Boolean,
            "KEY": polars.Utf8, "INVERSE": polars.Boolean})
        rows = (self._frame.lazy().filter(polars.col("KEY").is_in(steps["KEY"].unique().implode()) & polars.col("VALUE").is_not_null())
                .select("ID", "KEY", "VALUE").unique().collect())   # a row stated in several instances: once
        # an inverse step goes from the VALUE (a name: the IRI it stands for) to the ID
        names = [polars.when(polars.col("KEY") == key).then(self.nodes(key))
                 for key in steps.filter("INVERSE")["KEY"].unique() if holds_names(key, self.value_types)]
        links = polars.concat([
            rows.select("KEY", INVERSE=polars.lit(False), FROM="ID", TO="VALUE"),
            rows.select("KEY", INVERSE=polars.lit(True), FROM=polars.coalesce(*names, "VALUE"), TO="ID")]).lazy()
        found, ends = None, []
        for step in steps.partition_by("STEP", maintain_order=True):   # the first step first
            onward = links.join(step.lazy(), on=["KEY", "INVERSE"])
            found = (onward.with_columns(ID="FROM") if found is None
                     else found.select("ID", "WAY", FROM="TO").join(onward, on=["WAY", "FROM"]))
            ends.append(found.filter("LAST").select("ID", KEY="PATH", VALUE="TO"))
        self.paths = polars.concat(ends).unique().collect().lazy()

    def path_rows(self, rule):
        """The rule's path as a lazy (FOCUS, PATH_VALUE) plan, restricted to the rule's focus;
        without a path the value node is the focus node; a row without a VALUE is no value node."""
        if rule.path is None:
            return self.focus_frame(rule).with_columns(polars.col("FOCUS").alias("PATH_VALUE"))
        rows = (self.paths if rule.steps else self.base).filter(polars.col("KEY") == path_key(rule))
        return (rows.filter(polars.col("ID").is_in(self.focus_ids_in(rule)) & polars.col("VALUE").is_not_null())
                .select(polars.col("ID").alias("FOCUS"), polars.col("VALUE").alias("PATH_VALUE")))

    def focus_frame(self, rule):
        return polars.LazyFrame({"FOCUS": self.focus_ids(rule)},
                                schema={"FOCUS": polars.Utf8})


_NO_IDS = polars.Series("ID", [], dtype=polars.Utf8)
_NO_IDS_IMPLODED = _NO_IDS.implode()
_NO_ROWS = polars.LazyFrame(schema=dict.fromkeys(("ID", "KEY", "VALUE"), polars.Utf8))


def _emit(plan, rule, value=True, **words):
    """Attach the canonical violation columns to a (FOCUS[, PATH_VALUE]) plan (*words*: as in
    ``shacl_ir.message``)."""
    return plan.select(
        polars.col("FOCUS").alias("ID"),
        polars.lit(rule.path, dtype=polars.Utf8).alias("KEY"),
        (polars.col("PATH_VALUE") if value else polars.lit(None, dtype=polars.Utf8)).alias("VALUE"),
        polars.lit(rule.component).alias("VIOLATION_TYPE"),
        polars.lit(message(rule, **words), dtype=polars.Utf8).alias("MESSAGE"),
        polars.lit(rule.severity).alias("SEVERITY"),
        polars.lit(rule.shape_id).alias("SOURCE_SHAPE"),
    )


# ── plan builders: (context, rule) → LazyFrame in the violations schema ──────

def _count(context, column):
    """Values per group: SHACL value nodes are a set (the same triple stated in two instances
    is one), XSD counts every element (``count_elements``); a null VALUE is none."""
    values = polars.col(column)
    return (values.count() if context.count_elements else values.drop_nulls().n_unique()).alias("len")


def _text(context, rule):
    """PATH_VALUE as the text sh:pattern / sh:minLength / sh:maxLength read (``shacl_ir.value_text``)."""
    value = polars.col("PATH_VALUE")
    kind, prefix = value_text(rule, context.value_types, context.value_prefixes)
    if prefix:
        return iri_polars.encode_iri(polars.when(iri_polars.is_iri(value)).then(value).otherwise(polars.lit(prefix) + value))
    if kind in (CLASS, ENUM):
        return iri_polars.absolute_name(value, context.namespaces, context.undefined_namespace)
    if kind == REFERENCE:
        return iri_polars.absolute_id(value)
    if kind is None:
        node = iri_polars.is_iri(value) | value.str.contains(UUID_RE.pattern).fill_null(False)
        return polars.when(node).then(iri_polars.absolute_id(value)).otherwise(value)
    return value


def _pattern(context, rule):
    plan = context.path_rows(rule).filter(~_text(context, rule).str.contains(rule.params))
    return _emit(plan, rule)


def _min_length(context, rule):
    plan = context.path_rows(rule).filter(_text(context, rule).str.len_chars() < rule.params)
    return _emit(plan, rule)


def _max_length(context, rule):
    plan = context.path_rows(rule).filter(_text(context, rule).str.len_chars() > rule.params)
    return _emit(plan, rule)


# value space → text expression → comparable expression, null where a value does not parse;
# an unzoned dateTime gets a Z (read as UTC: it only compares with an unzoned bound)
_PARSE = {
    "number": lambda text: text.str.strip_chars().cast(polars.Float64, strict=False),
    "date": lambda text: text.str.slice(0, 10).str.to_date("%Y-%m-%d", strict=False),
    "dateTime": lambda text: (text.str.replace(value_space.UNZONED_END, "${1}Z")
                              .str.to_datetime("%Y-%m-%dT%H:%M:%S%.f%#z", time_zone="UTC", strict=False)),
}


def _range(comparison):
    """Range builder factory: the values parse in the bound's value space; a value
    that does not (no cast, NaN, another form) fails every range component (SHACL:
    the comparison is not true). A number bound is a float already; any other is
    parsed like the values, after the comparable-form gate the three engines share."""
    def builder(context, rule):
        space, bound = value_space.range_bound(rule.params)
        parsed = _PARSE[space](polars.col("PATH_VALUE"))
        if space == "number":
            # NaN sorts above every number in polars, so it is caught explicitly for min*
            bad = comparison(parsed, bound) | parsed.is_null() | parsed.is_nan()
        else:
            gate = polars.col("PATH_VALUE").str.contains(f"^(?:{value_space.comparable(space, bound)})$")
            parsed = polars.when(gate).then(parsed)
            bad = comparison(parsed, _PARSE[space](polars.lit(bound))) | parsed.is_null()
        plan = context.path_rows(rule).filter(polars.col("PATH_VALUE").is_not_null() & bad)
        return _emit(plan, rule)
    return builder


def _in_form(column):
    """The form sh:in compares: an IRI's local id, any other value as it is."""
    return polars.when(iri_polars.is_iri(column)).then(iri_polars.local_value(column)).otherwise(polars.col(column))


def _has_value(context, rule):
    value = polars.col("PATH_VALUE")
    is_value = value == rule_members(rule, context, [rule.params])[1][0]
    if numbers := number_members(rule, context, [rule.params]):
        is_value |= _PARSE["number"](value).is_in(numbers)
    having = context.path_rows(rule).filter(is_value).select("FOCUS")
    plan = context.focus_frame(rule).join(having, on="FOCUS", how="anti")
    return _emit(plan, rule, value=False)


def _class(context, rule):
    plan = context.path_rows(rule).filter(~polars.col("PATH_VALUE").is_in(context.class_ids_in(rule.params)))
    return _emit(plan, rule)


def _pair(context, rule, other_path):
    left = context.path_rows(rule)
    right = (context.base.filter((polars.col("KEY") == other_path) & polars.col("VALUE").is_not_null())
             .filter(polars.col("ID").is_in(context.focus_ids_in(rule)))
             .select(polars.col("ID").alias("FOCUS"), polars.col("VALUE").alias("OTHER")))
    return left, right


def _equals(context, rule):
    """sh:equals is set equality per focus node: a value present at only one
    of the two properties is a violation; matching multi-valued sets conform."""
    left, right = _pair(context, rule, rule.params)
    right = right.rename({"OTHER": "PATH_VALUE"})
    plan = polars.concat([left.join(right, on=["FOCUS", "PATH_VALUE"], how="anti"),
                          right.join(left, on=["FOCUS", "PATH_VALUE"], how="anti")])
    return _emit(plan, rule)


def _disjoint(context, rule):
    left, right = _pair(context, rule, rule.params)
    plan = (left.join(right, on="FOCUS")
            .filter(polars.col("PATH_VALUE") == polars.col("OTHER")))
    return _emit(plan, rule)


def _typed_pair_holds(space, operator):
    """The comparison of a date or dateTime pair: both values in a comparable form and,
    for a dateTime, zoned alike (null where a value does not parse); never for operands
    in different spaces (*space* None)."""
    if space is None:
        return polars.lit(False)
    form, zone = value_space.pair_forms(space)
    a, b = polars.col("PATH_VALUE"), polars.col("OTHER")
    holds = operator(*(polars.when(text.str.contains(f"^(?:{form})$")).then(_PARSE[space](text)) for text in (a, b)))
    return holds & (a.str.contains(zone) == b.str.contains(zone)) if zone else holds


def _pair_compare(operator):
    """sh:lessThan(-OrEquals): violation when the comparison does not hold in the pair's
    value space (``value_space.pair_space``; null comparisons count as failed, like pandas)."""
    def builder(context, rule):
        other, space = value_space.pair_space(rule, context.entries, context.prefixes)
        left, right = _pair(context, rule, other)
        if space == "number":
            a, b = _PARSE[space](polars.col("PATH_VALUE")), _PARSE[space](polars.col("OTHER"))
            holds = operator(a, b) & a.is_not_nan() & b.is_not_nan()
        else:
            holds = _typed_pair_holds(space, operator)
        plan = left.join(right, on="FOCUS").filter(~holds.fill_null(False))
        return _emit(plan, rule)
    return builder


def _closed(context, rule):
    """The rows of the value nodes (the focus nodes without a path) with a KEY that is not allowed, each
    reported on the focus node; None for texts, which have no rows (``shacl_ir.judges_texts``)."""
    if judges_texts(rule, context.value_types):
        return None
    allowed = list(set(rule.params) | {TYPE_KEY})
    not_allowed = ~polars.col("KEY").is_in(allowed)
    if rule.path is None:   # the IDs of the rows are the focus nodes: a filter, no join
        focus, rows = "ID", context.base.filter(polars.col("ID").is_in(context.focus_ids_in(rule)) & not_allowed)
    else:
        focus, rows = "FOCUS", context.path_rows(rule).join(context.base.filter(not_allowed), left_on="PATH_VALUE", right_on="ID")
    return rows.select(
        polars.col(focus).alias("ID"),
        polars.col("KEY"),
        polars.col("VALUE"),
        polars.lit(rule.component).alias("VIOLATION_TYPE"),
        polars.lit(message(rule)).alias("MESSAGE"),
        polars.lit(rule.severity).alias("SEVERITY"),
        polars.lit(rule.shape_id).alias("SOURCE_SHAPE"),
    )


# component → lazy plan builder (FALLBACK_COMPONENTS run via shacl_pandas)
PLAN_BUILDERS = {
    "sh:pattern": _pattern,
    "sh:minLength": _min_length,
    "sh:maxLength": _max_length,
    "sh:minInclusive": _range(lambda v, limit: v < limit),
    "sh:maxInclusive": _range(lambda v, limit: v > limit),
    "sh:minExclusive": _range(lambda v, limit: v <= limit),
    "sh:maxExclusive": _range(lambda v, limit: v >= limit),
    "sh:hasValue": _has_value,
    "sh:class": _class,
    "sh:equals": _equals,
    "sh:disjoint": _disjoint,
    "sh:lessThan": _pair_compare(lambda a, b: a < b),
    "sh:lessThanOrEquals": _pair_compare(lambda a, b: a <= b),
    "sh:closed": _closed,
}


# ── batched builders: (context, rules) → [LazyFrame] ─────────────────────────
# One join-plan per component instead of one plan per rule: the rules become
# plan *data* (a frame joined on KEY + class membership) and the per-rule
# metadata rides along as columns. The components below run batched only, the others
# (PLAN_BUILDERS) one plan per rule.

_RULE_COLUMNS = ["KEY", "PATH", "CLASS", "MESSAGE", "SEVERITY", "SOURCE_SHAPE"]


def _rules_frame(rules, text=message, **extra):
    """The rules of one component as plan data (*text*: a rule's message). KEY: where the values of the path
    are (``path_key``), PATH: the KEY of the findings; both null without a path."""
    columns = {
        "KEY": [path_key(rule) for rule in rules],
        "PATH": [rule.path for rule in rules],
        "CLASS": [target_class(rule) for rule in rules],
        "MESSAGE": [text(rule) for rule in rules],
        "SEVERITY": [rule.severity for rule in rules],
        "SOURCE_SHAPE": [rule.shape_id for rule in rules],
    }
    columns |= {name: [fn(rule) for rule in rules] for name, fn in extra.items()}
    return polars.DataFrame(columns, schema_overrides={"KEY": polars.Utf8, "PATH": polars.Utf8})


def _batch_path_rows(context, rules_frame):
    """Every rule's path rows in one plan: (focus ID, KEY, value node VALUE) ×
    matching rule, focus in class — the batched ``_Context.path_rows``.

    Class membership joins first: a KEY join first would pair each row with
    every rule on that KEY, whatever the class, before the class filter drops
    most of them. A row without a VALUE is no value node."""
    # without a path the value node is the focus node
    own = rules_frame.filter(polars.col("KEY").is_null())
    parts = [context.membership.join(own.lazy(), on="CLASS")
             .select("ID", polars.col("ID").alias("VALUE"), *own.columns)] if own.height else []
    rows = polars.concat([context.base.filter(polars.col("VALUE").is_not_null()).select("ID", "KEY", "VALUE"), context.paths])
    parts.append(rows.join(context.membership, on="ID").join(rules_frame.lazy(), on=["KEY", "CLASS"])
                 .select("ID", "VALUE", *rules_frame.columns))
    return polars.concat(parts)


def _batch_emit(plan, violation_type, value=True):
    return plan.select(
        polars.col("ID"),
        polars.col("PATH").alias("KEY"),
        (polars.col("VALUE") if value else polars.lit(None, dtype=polars.Utf8)).alias("VALUE"),
        polars.lit(violation_type, dtype=polars.Utf8).alias("VIOLATION_TYPE"),
        polars.col("MESSAGE"), polars.col("SEVERITY"), polars.col("SOURCE_SHAPE"))


def _batch_max_count(context, rules):
    rules_frame = _rules_frame(rules, PARAM=lambda r: float(r.params))
    plan = (_batch_path_rows(context, rules_frame)
            .group_by(["ID", *_RULE_COLUMNS, "PARAM"]).agg(_count(context, "VALUE"))
            .filter(polars.col("len") > polars.col("PARAM")))
    return [_batch_emit(plan, "sh:maxCount", value=False)]


def _batch_min_count(context, rules):
    rules_frame = _rules_frame(rules, PARAM=lambda r: float(r.params))
    keys = ["ID", *_RULE_COLUMNS, "PARAM"]
    counts = _batch_path_rows(context, rules_frame).group_by(keys).agg(_count(context, "VALUE"))
    universe = context.membership.join(rules_frame.lazy(), on="CLASS")   # every focus × its rules
    plan = (universe.join(counts, on=keys, how="left")
            .filter(polars.col("len").fill_null(0) < polars.col("PARAM")))
    return [_batch_emit(plan, "sh:minCount", value=False)]


def _batch_datatype(context, rules):
    """One plan per distinct datatype spec (a handful) — the regex is per spec,
    the two-level message/severity/type stay per rule via conditional columns."""
    groups = {}
    for rule in rules:
        spec = datatype_spec(rule, context.value_types, context.lexical)
        if spec is not None:
            groups.setdefault(spec, []).append(rule)
    plans = []
    for (valid_pattern, warn_pattern), group in groups.items():
        rules_frame = _rules_frame(
            group, MESSAGE_WARN=lambda r: message(r, "triplets:lexicalForm"))
        invalid = ~polars.col("VALUE").str.contains(f"^(?:{valid_pattern})$")
        warned = (polars.col("VALUE").str.contains(f"^(?:{warn_pattern})$") & ~invalid
                  if warn_pattern else polars.lit(False))
        plans.append(
            _batch_path_rows(context, rules_frame)
            .with_columns(invalid.alias("_invalid"), warned.alias("_warned"))
            .filter(polars.col("_invalid") | polars.col("_warned"))
            .select(
                polars.col("ID"), polars.col("PATH").alias("KEY"), polars.col("VALUE"),
                polars.when(polars.col("_invalid")).then(polars.lit("sh:datatype"))
                      .otherwise(polars.lit("triplets:lexicalForm")).alias("VIOLATION_TYPE"),
                polars.when(polars.col("_invalid")).then(polars.col("MESSAGE"))
                      .otherwise(polars.col("MESSAGE_WARN")).alias("MESSAGE"),
                polars.when(polars.col("_invalid")).then(polars.col("SEVERITY"))
                      .otherwise(polars.lit("Warning")).alias("SEVERITY"),
                polars.col("SOURCE_SHAPE"),
            ))
    return plans


def _batch_node_kind(context, rules):
    """Schema-decided rules collapse to skip / violate-all; heuristic rules
    share one is_iri expression per expected kind (two plans at most)."""
    always, heuristic = [], []
    for rule in rules:
        kind = value_node_kind(rule, context.value_types)
        if kind is not None:                 # schema decides for the whole path
            if (kind == "iri") == (rule.params == "IRI"):
                continue                     # every value conforms — no plan at all
            always.append(rule)              # every value violates
        else:
            heuristic.append(rule)
    plans = []
    if always:
        plans.append(_batch_emit(
            _batch_path_rows(context, _rules_frame(always)), "sh:nodeKind"))
    for expected in ("IRI", "Literal"):
        group = [rule for rule in heuristic if rule.params == expected]
        if not group:
            continue
        is_iri = (polars.col("VALUE").str.contains(f"^(?:{REFERENCE_LIKE.pattern})$")
                  | polars.col("VALUE").is_in(context.all_ids))
        plan = (_batch_path_rows(context, _rules_frame(group))
                .filter(~is_iri if expected == "IRI" else is_iri))
        plans.append(_batch_emit(plan, "sh:nodeKind"))
    return plans


def _batch_in(context, rules):
    """Anti-join against the exploded allowed values: a path row with no
    (rule, allowed-value) match is a violation. A second one against the numbers
    (``shacl_ir.number_members``), when a rule has some."""
    members = {id(rule): rule_members(rule, context, rule.params) for rule in rules}
    rules_frame = _rules_frame(rules, lambda r: message(r, params=sorted(members[id(r)][1])),
                               LOCAL=lambda r: members[id(r)][0] is None)
    allowed = polars.LazyFrame({
        "KEY": [path_key(rule) for rule in rules for _ in rule.params],
        "CLASS": [target_class(rule) for rule in rules for _ in rule.params],
        "SOURCE_SHAPE": [rule.shape_id for rule in rules for _ in rule.params],
        "_FORM": [value for rule in rules for value in members[id(rule)][1]],
    }, schema=dict.fromkeys(("KEY", "CLASS", "SOURCE_SHAPE", "_FORM"), polars.Utf8))   # an empty sh:in types no column
    form = polars.when(polars.col("LOCAL")).then(_in_form("VALUE")).otherwise(polars.col("VALUE"))
    plan = (_batch_path_rows(context, rules_frame)
            .with_columns(form.alias("_FORM"))
            .join(allowed, on=["KEY", "CLASS", "SOURCE_SHAPE", "_FORM"], how="anti", nulls_equal=True))
    if numbers := [(path_key(rule), target_class(rule), rule.shape_id, number)
                   for rule in rules for number in number_members(rule, context, rule.params)]:
        numbers = polars.LazyFrame(numbers, orient="row", schema={
            **dict.fromkeys(("KEY", "CLASS", "SOURCE_SHAPE"), polars.Utf8), "_NUMBER": polars.Float64})
        plan = (plan.with_columns(_PARSE["number"](polars.col("VALUE")).alias("_NUMBER"))
                .join(numbers, on=["KEY", "CLASS", "SOURCE_SHAPE", "_NUMBER"], how="anti", nulls_equal=True))
    return [_batch_emit(plan, "sh:in")]


def _batch_range(context, rules):
    """triplets:range — ANY of the target's types in the allowed set conforms;
    a target without a Type row is left to triplets:missing, one
    typed with no known class (``known_classes``) is not judged."""
    rule_key = ["KEY", "CLASS", "SOURCE_SHAPE"]
    rows = (_batch_path_rows(context, _rules_frame(rules))
            .filter(polars.col("VALUE").is_in(context.known_ids)))
    allowed = polars.LazyFrame([(rule.path, target_class(rule), rule.shape_id, name) for rule in rules for name in rule.params],
                               schema=dict.fromkeys([*rule_key, "_TYPE"], polars.Utf8), orient="row")
    types = context.types.select(polars.col("ID").alias("VALUE"), polars.col("CLASS").alias("_TYPE"))
    conforming = rows.select("VALUE", *rule_key).unique().join(types, on="VALUE").join(allowed, on=[*rule_key, "_TYPE"], how="semi")
    return [_batch_emit(rows.join(conforming, on=["VALUE", *rule_key], how="anti"), "triplets:range")]


def _batch_missing(context, rules):
    """triplets:missing — the referenced object has no Type row in the validated data."""
    rows = _batch_path_rows(context, _rules_frame(rules))
    return [_batch_emit(rows.filter(~polars.col("VALUE").is_in(context.typed_ids)), "triplets:missing")]


BATCH_BUILDERS = {
    "triplets:range": _batch_range,
    "triplets:missing": _batch_missing,
    "sh:maxCount": _batch_max_count,
    "sh:minCount": _batch_min_count,
    "sh:datatype": _batch_datatype,
    "sh:nodeKind": _batch_node_kind,
    "sh:in": _batch_in,
}


def _own_regex_error(regex):
    return regex_error(polars.Series([""]).str.contains, regex)


def pattern_error(regex, nested=False, flags=""):
    """Why neither polars nor the pandas fallback, which runs every *nested* pattern, can run
    the sh:pattern text *regex*, or None."""
    return shacl_pandas.pattern_error(regex) if nested or _own_regex_error(regex) else None


def validate(data, compiled, rdf_map=None, data_scope=None, components=None, max_workers=4,
             undefined_namespace=CIM_NS, ancestors=None, lexical=True, abort_on_first=False, **kwargs):
    """Validate triplet data against the compiled constraint table (lazy polars).

    Parameters mirror shacl_pandas.validate. Vectorized components run as one
    ``polars.collect_all`` over their LazyFrame plans; the nested and
    query components (FALLBACK_COMPONENTS) are delegated to the pandas engine
    so results are identical across both. The other rules run on a thread beside
    them and the rules with a SPARQL target; with *max_workers* 1 or None before
    them, and with *abort_on_first* too: a Violation then skips them.
    """
    frame = _to_polars(data, table=kwargs.get("table"), schema=kwargs.get("schema"),
                       table_name=kwargs.get("table_name"))
    if data_scope is not None:
        frame = of_instances(frame, data_scope)
    frame = without_metadata(frame.drop_nulls("ID"))   # a row without an ID is no triple

    if "polars" not in compiled.plans:   # setdefault would re-split on every call
        compiled.plans["polars"] = split_rules(compiled.ir, {**PLAN_BUILDERS, **BATCH_BUILDERS}, FALLBACK_COMPONENTS,
                                               "polars", _own_regex_error)
    vectorized, fallback, _ = compiled.plans["polars"]
    if components is not None:
        vectorized = [rule for rule in vectorized if rule.component in components]
        fallback = [rule for rule in fallback if rule.component in components]

    targeted = [rule for rule in vectorized if rule.target_by == "SPARQL"]
    plain = [rule for rule in vectorized if rule.target_by != "SPARQL"]

    def native(rules, targets=None):
        """The findings of the vectorized *rules*, as one ``polars.collect_all``."""
        context = _Context(frame, rdf_map, ancestor_pairs(ancestors), targets, lexical, undefined_namespace,
                           compiled.count_elements, compiled.known_classes)
        if any(rule.steps for rule in rules):
            context.add_paths(rules)
        batched, plans = {}, []
        context.add_targets([rule for rule in rules if rule.component in BATCH_BUILDERS])
        for rule in rules:
            if rule.component in BATCH_BUILDERS:
                batched.setdefault(rule.component, []).append(rule)
            elif (plan := PLAN_BUILDERS[rule.component](context, rule)) is not None:
                plans.append(plan)
        for component, group in batched.items():
            plans.extend(BATCH_BUILDERS[component](context, group))
        # polars leaves group_by / unique / join order open: each plan's rows (one rule, or a batch of
        # rules) sorted, the same on every run
        frames = [result.sort(result.columns, nulls_last=True) for result in polars.collect_all(plans) if result.height]
        if not frames:
            return pandas.DataFrame(columns=VIOLATION_COLUMNS)
        # canonical schema convention: object columns, nulls as None (like the other engines)
        violations = polars.concat(frames).to_pandas()
        return violations.astype(object).where(violations.notna(), None)

    def with_sparql():
        """The findings of the *targeted* rules and of the *fallback* rules, which run on the pandas engine. Both
        read one pandas frame, so the SPARQL engine loads the data once."""
        pandas_frame = shacl_pandas.one_graph(to_pandas(frame), compiled)
        violations = pandas.DataFrame(columns=VIOLATION_COLUMNS)
        if targeted:
            targets, notes = shacl_pandas.sparql_targets(pandas_frame, targeted, rdf_map=rdf_map,
                                                         undefined_namespace=undefined_namespace)
            violations = pandas.concat([native(targeted, targets), notes], ignore_index=True)
        if fallback and not (abort_on_first and has_violation(violations)):
            rules = replace(compiled, ir=compiled.ir.loc[[rule.Index for rule in fallback]])
            supplement = shacl_pandas.validate(pandas_frame, rules, rdf_map=rdf_map,
                                               max_workers=max_workers, undefined_namespace=undefined_namespace,
                                               ancestors=ancestors, lexical=lexical, abort_on_first=abort_on_first,
                                               **kwargs)
            violations = pandas.concat([violations, supplement], ignore_index=True)
        return violations

    if not (targeted or fallback):
        return native(plain)
    if abort_on_first or not max_workers or max_workers == 1:
        violations = native(plain)
        if not (abort_on_first and has_violation(violations)):
            violations = pandas.concat([violations, with_sparql()], ignore_index=True)
        return violations
    with ThreadPoolExecutor(1) as pool:   # polars runs its rules while the SPARQL engine loads the data
        first, second = pool.submit(native, plain), with_sparql()
        return pandas.concat([first.result(), second], ignore_index=True)


def _to_polars(data, table=None, schema=None, table_name=None):
    """Any supported flavor → polars DataFrame with Utf8 columns (DuckDB: that relation)."""
    frame = to_polars(data, table=table, schema=schema, table_name=table_name)
    if list(frame.columns) != list(_COLUMNS):
        frame = frame.select(list(_COLUMNS))
    return frame.with_columns([polars.col(column).cast(polars.Utf8) for column in _COLUMNS])
