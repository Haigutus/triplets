"""SHACL polars engine — compiled-IR executor (performance).

Lazy by construction: every constraint becomes one LazyFrame plan against a
shared base, and everything executes in a single ``polars.collect_all`` —
parallel across plans, with common subplans (the per-path filters, the Type
scan) eliminated once. Shared indices (per-class focus IDs, the set of all
IDs) are materialized eagerly once and reused across plans — speed over
memory, per the engine guidance in docs/validation.md. No Python UDFs, no
per-constraint collects, no streaming.

Semantics are identical to the pandas engine (same IR, same canonical
violations schema, same lexical-form datatype deviation — see shacl_pandas).
The rare nested/query components (sh:or, sh:and, sh:not, sh:node, sh:sparql —
a handful of rows even in the real profiles) are delegated to the pandas
implementations, so coverage is complete while the hot path stays lazy.
SPARQL targets resolve through ``shacl_pandas.sparql_targets`` once per run;
their rules then plan like any other.

Per-rule plan builders are cached in ``CompiledShapes.plans["polars"]`` — the
IR is split and normalized once per compiled shapes, then only re-bound to
new data.

sh:pattern runs on Rust regex; a pattern it does not know (look-around, a
backreference) runs in the pandas engine (``shacl_ir.split_rules``).
"""
from dataclasses import replace

import pandas
import polars

from .._header import of_instances, without_metadata
from .schema_scope import ancestor_pairs
from .shacl_report import VIOLATION_COLUMNS, has_violation
from .shacl_ir import (datatype_spec, has_value_message, holds_names, member_values,  # noqa: F401 — re-exported
                       path_kind, path_prefix, regex_error, split_rules, value_node_kind, value_text, FALLBACK_COMPONENTS)
from ..iri import (CIM_NS, CLASS, ENUM, REFERENCE, REFERENCE_LIKE, TYPE_KEY, UUID_RE, iri_polars, namespaces, prefixes,
                   rdf_map_entries, value_prefixes, value_types)
from . import shacl_pandas, value_space
from .value_space import datatype_patterns

_COLUMNS = ("ID", "KEY", "VALUE", "INSTANCE_ID")


class _Context:
    """Lazy base + eagerly materialized shared indices (built once per validate)."""

    def __init__(self, frame, rdf_map=None, ancestors=(), targets=None, lexical=True, undefined_namespace=CIM_NS,
                 count_elements=False, known_classes=frozenset()):
        self.base = frame.lazy()
        self.rdf_map = rdf_map
        self.lexical = lexical       # sh:datatype also reports triplets:lexicalForm
        self.count_elements = count_elements   # cardinality: every element (XSD), else distinct value nodes
        self.value_types = value_types(rdf_map)   # sh:nodeKind: schema-driven IRI/literal decision
        self.value_prefixes = value_prefixes(rdf_map)   # an enumeration's own value namespace
        self.entries = dict(rdf_map_entries(rdf_map))   # sh:lessThan*: the operands' schema types
        self.prefixes = prefixes(rdf_map)
        self.namespaces = namespaces(rdf_map)     # sh:targetNode on a class / enum value: its local name
        self.undefined_namespace = undefined_namespace
        # a set: an ID typed in several instances repeats its Type row, and every
        # join on these rows (batch path rows, via_type) would count its values again
        type_rows = frame.filter(polars.col("KEY") == TYPE_KEY).select("VALUE", "ID").unique()
        # the objects' own Type rows — what a ( assoc rdf:type ) path yields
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
        by = getattr(rule, "target_by", "Type")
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

    def focus_ids(self, rule):
        """Flat focus ID Series (plan data, e.g. focus_frame)."""
        return self._focus(rule)[0]

    def focus_ids_in(self, rule):
        """Imploded focus IDs for is_in membership tests."""
        return self._focus(rule)[1]

    def path_rows(self, rule):
        """The rule's path as a lazy (FOCUS, PATH_VALUE) plan, restricted to the rule's focus;
        without a path the value node is the focus node; a row without a VALUE is no value node."""
        if rule.path is None:
            return self.focus_frame(rule).with_columns(polars.col("FOCUS").alias("PATH_VALUE"))
        rows = self.base.filter(polars.col("KEY") == rule.path)
        ids = self.focus_ids_in(rule)
        if rule.inverse:
            plan = rows.select(self.nodes(rule.path).alias("FOCUS"), polars.col("ID").alias("PATH_VALUE")).filter(
                polars.col("FOCUS").is_in(ids))
        else:
            plan = rows.filter(polars.col("ID").is_in(ids) & polars.col("VALUE").is_not_null()).select(
                polars.col("ID").alias("FOCUS"), polars.col("VALUE").alias("PATH_VALUE"))
        if getattr(rule, "via_type", False):
            # ( assoc rdf:type ) sequence path: PATH_VALUE = referenced object's
            # type; a target without a Type row yields no value node (inner join)
            plan = (plan.join(self.types, left_on="PATH_VALUE", right_on="ID")
                    .select("FOCUS", polars.col("CLASS").alias("PATH_VALUE")))
        return plan

    def focus_frame(self, rule):
        return polars.LazyFrame({"FOCUS": self.focus_ids(rule)},
                                schema={"FOCUS": polars.Utf8})


_NO_IDS = polars.Series("ID", [], dtype=polars.Utf8)
_NO_IDS_IMPLODED = _NO_IDS.implode()


def _emit(plan, rule, message, violation_type=None, severity=None, value=True):
    """Attach the canonical violation columns to a (FOCUS[, PATH_VALUE]) plan."""
    return plan.select(
        polars.col("FOCUS").alias("ID"),
        polars.lit(rule.path, dtype=polars.Utf8).alias("KEY"),
        (polars.col("PATH_VALUE") if value else polars.lit(None, dtype=polars.Utf8)).alias("VALUE"),
        polars.lit(violation_type or rule.component).alias("VIOLATION_TYPE"),
        polars.lit(rule.message or message, dtype=polars.Utf8).alias("MESSAGE"),
        polars.lit(severity or rule.severity).alias("SEVERITY"),
        polars.lit(rule.shape_id).alias("SOURCE_SHAPE"),
    )


# ── plan builders: (context, rule) → LazyFrame in the violations schema ──────

def _count(context, column):
    """Values per group: SHACL value nodes are a set (the same triple stated in two instances
    is one), XSD counts every element (``count_elements``); a null VALUE is none."""
    values = polars.col(column)
    return (values.count() if context.count_elements else values.drop_nulls().n_unique()).alias("len")


def _counts(context, rule):
    return context.path_rows(rule).group_by("FOCUS").agg(_count(context, "PATH_VALUE"))


def _min_count(context, rule):
    plan = (context.focus_frame(rule)
            .join(_counts(context, rule), on="FOCUS", how="left")
            .filter(polars.col("len").fill_null(0) < rule.params))
    return _emit(plan, rule, f"{rule.path} occurs fewer than {rule.params} time(s)", value=False)


def _max_count(context, rule):
    plan = _counts(context, rule).filter(polars.col("len") > rule.params)
    return _emit(plan, rule, f"{rule.path} occurs more than {rule.params} time(s)", value=False)


def _datatype(context, rule):
    """Two-level lexical check in one plan; VIOLATION_TYPE/SEVERITY/MESSAGE are
    conditional columns (invalid form → sh:datatype, narrower form → Warning)."""
    spec = datatype_spec(rule, context.value_types, context.lexical)
    if spec is None:
        return None
    valid_pattern, warn_pattern = spec

    invalid = ~polars.col("PATH_VALUE").str.contains(f"^(?:{valid_pattern})$")
    warned = (polars.col("PATH_VALUE").str.contains(f"^(?:{warn_pattern})$") & ~invalid
              if warn_pattern else polars.lit(False))
    return (context.path_rows(rule)
            .with_columns(invalid.alias("_invalid"), warned.alias("_warned"))
            .filter(polars.col("_invalid") | polars.col("_warned"))
            .select(
                polars.col("FOCUS").alias("ID"),
                polars.lit(rule.path, dtype=polars.Utf8).alias("KEY"),
                polars.col("PATH_VALUE").alias("VALUE"),
                polars.when(polars.col("_invalid")).then(polars.lit("sh:datatype"))
                      .otherwise(polars.lit("triplets:lexicalForm")).alias("VIOLATION_TYPE"),
                polars.when(polars.col("_invalid"))
                      .then(polars.lit(rule.message or f"value is not a valid {rule.params}"))
                      .otherwise(polars.lit(f"lexical form is narrower than the declared {rule.params} "
                                            "(e.g. integer form for a float)")).alias("MESSAGE"),
                polars.when(polars.col("_invalid")).then(polars.lit(rule.severity))
                      .otherwise(polars.lit("Warning")).alias("SEVERITY"),
                polars.lit(rule.shape_id).alias("SOURCE_SHAPE"),
            ))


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
    return _emit(plan, rule, f"value does not match pattern '{rule.params}'")


def _min_length(context, rule):
    plan = context.path_rows(rule).filter(_text(context, rule).str.len_chars() < rule.params)
    return _emit(plan, rule, f"value is shorter than {rule.params} characters")


def _max_length(context, rule):
    plan = context.path_rows(rule).filter(_text(context, rule).str.len_chars() > rule.params)
    return _emit(plan, rule, f"value is longer than {rule.params} characters")


# value space → text expression → comparable expression, null where a value does not parse;
# an unzoned dateTime gets a Z (read as UTC: it only compares with an unzoned bound)
_PARSE = {
    "number": lambda text: text.str.strip_chars().cast(polars.Float64, strict=False),
    "date": lambda text: text.str.slice(0, 10).str.to_date("%Y-%m-%d", strict=False),
    "dateTime": lambda text: (text.str.replace(value_space.UNZONED_END, "${1}Z")
                              .str.to_datetime("%Y-%m-%dT%H:%M:%S%.f%#z", time_zone="UTC", strict=False)),
}


def _range(comparison, description):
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
        return _emit(plan, rule, f"value is {description} {bound}")
    return builder


def _in_form(column):
    """The form sh:in compares: an IRI's local id, any other value as it is."""
    return polars.when(iri_polars.is_iri(column)).then(iri_polars.local_value(column)).otherwise(polars.col(column))


def _members(context, rule, members):
    """(path kind, the members as the VALUE texts they are on the path) — ``shacl_ir.member_values``."""
    kind = path_kind(rule, context.value_types)
    return kind, member_values(members, kind, context.namespaces, context.undefined_namespace,
                               path_prefix(rule, context.value_prefixes))


def _in(context, rule):
    """Each value against the members as the VALUEs they stand for on the path; on a KEY
    the schema lacks, the value's local form (an IRI's local id); the datatype is ignored."""
    kind, allowed = _members(context, rule, rule.params)
    values = _in_form("PATH_VALUE") if kind is None else polars.col("PATH_VALUE")
    plan = context.path_rows(rule).filter(~values.is_in(allowed))
    return _emit(plan, rule, f"value is not one of {sorted(allowed)}")


def _has_value(context, rule):
    having = (context.path_rows(rule)
              .filter(polars.col("PATH_VALUE") == _members(context, rule, [rule.params])[1][0])
              .select("FOCUS"))
    plan = context.focus_frame(rule).join(having, on="FOCUS", how="anti")
    return _emit(plan, rule, has_value_message(rule), value=False)


def _class(context, rule):
    plan = context.path_rows(rule).filter(~polars.col("PATH_VALUE").is_in(context.class_ids_in(rule.params)))
    return _emit(plan, rule, f"referenced object is not of class {rule.params}")


def _node_kind(context, rule):
    kind = value_node_kind(rule, context.value_types)
    if kind is not None:                     # schema decides for the whole path
        if (kind == "iri") == (rule.params == "IRI"):
            return None                      # every value conforms — no plan at all
        plan = context.path_rows(rule)       # every value violates
    else:                                    # value-form heuristic
        is_iri = (polars.col("PATH_VALUE").str.contains(f"^(?:{REFERENCE_LIKE.pattern})$")
                  | polars.col("PATH_VALUE").is_in(context.all_ids))
        plan = context.path_rows(rule).filter(~is_iri if rule.params == "IRI" else is_iri)
    return _emit(plan, rule, f"value is not of node kind sh:{rule.params}")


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
    return _emit(plan, rule, f"{rule.path} does not equal {rule.params}")


def _disjoint(context, rule):
    left, right = _pair(context, rule, rule.params)
    plan = (left.join(right, on="FOCUS")
            .filter(polars.col("PATH_VALUE") == polars.col("OTHER")))
    return _emit(plan, rule, f"{rule.path} shares a value with {rule.params}")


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


def _pair_compare(operator, description):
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
        return _emit(plan, rule, f"{rule.path} is not {description} {other}")
    return builder


def _closed(context, rule):
    allowed = list(set(rule.params) | {TYPE_KEY})
    plan = (context.base
            .filter(polars.col("ID").is_in(context.focus_ids_in(rule))
                    & ~polars.col("KEY").is_in(allowed))
            .select(
                polars.col("ID"),
                polars.col("KEY"),
                polars.col("VALUE"),
                polars.lit(rule.component).alias("VIOLATION_TYPE"),
                polars.lit(rule.message or "property is not allowed on a closed shape").alias("MESSAGE"),
                polars.lit(rule.severity).alias("SEVERITY"),
                polars.lit(rule.shape_id).alias("SOURCE_SHAPE"),
            ))
    return plan


# component → lazy plan builder (FALLBACK_COMPONENTS run via shacl_pandas)
PLAN_BUILDERS = {
    "sh:minCount": _min_count,
    "sh:maxCount": _max_count,
    "sh:datatype": _datatype,
    "sh:pattern": _pattern,
    "sh:minLength": _min_length,
    "sh:maxLength": _max_length,
    "sh:minInclusive": _range(lambda v, limit: v < limit, "less than the minimum"),
    "sh:maxInclusive": _range(lambda v, limit: v > limit, "greater than the maximum"),
    "sh:minExclusive": _range(lambda v, limit: v <= limit, "not greater than the exclusive minimum"),
    "sh:maxExclusive": _range(lambda v, limit: v >= limit, "not less than the exclusive maximum"),
    "sh:in": _in,
    "sh:hasValue": _has_value,
    "sh:class": _class,
    "triplets:range": None,     # every reference rule runs batched (BATCH_BUILDERS)
    "triplets:missing": None,
    "sh:nodeKind": _node_kind,
    "sh:equals": _equals,
    "sh:disjoint": _disjoint,
    "sh:lessThan": _pair_compare(lambda a, b: a < b, "less than"),
    "sh:lessThanOrEquals": _pair_compare(lambda a, b: a <= b, "less than or equal to"),
    "sh:closed": _closed,
}


# ── batched builders: (context, rules) → [LazyFrame] ─────────────────────────
# One join-plan per component instead of one plan per rule: the rules become
# plan *data* (a frame joined on KEY + class membership) and the per-rule
# metadata rides along as columns, so the output rows are identical to the
# per-rule builders'. Rules not targeted by class and the tail components keep
# the per-rule path.

_RULE_COLUMNS = ["KEY", "CLASS", "INVERSE", "VIA_TYPE", "MESSAGE", "SEVERITY", "SOURCE_SHAPE"]


def _rules_frame(rules, message, **extra):
    """The rules of one component as plan data (message = default-text builder)."""
    columns = {
        "KEY": [rule.path for rule in rules],
        "CLASS": [rule.target_on for rule in rules],
        "INVERSE": [bool(rule.inverse) for rule in rules],
        "VIA_TYPE": [bool(getattr(rule, "via_type", False)) for rule in rules],
        "MESSAGE": [rule.message or message(rule) for rule in rules],
        "SEVERITY": [rule.severity for rule in rules],
        "SOURCE_SHAPE": [rule.shape_id for rule in rules],
    }
    columns |= {name: [fn(rule) for rule in rules] for name, fn in extra.items()}
    return polars.DataFrame(columns)


def _batch_path_rows(context, rules_frame):
    """Every rule's path rows in one plan: (focus ID, KEY, value node VALUE) ×
    matching rule, focus in class — the batched ``_Context.path_rows``.

    Class membership joins first: a KEY join first would pair each row with
    every rule on that KEY, whatever the class, before the class filter drops
    most of them. One branch per path form present (forward, INVERSE,
    VIA_TYPE), so the forward-only plan stays a pair of joins. A row without a
    VALUE is no value node."""
    parts = []
    for (inverse, via_type), rules in rules_frame.partition_by("INVERSE", "VIA_TYPE", as_dict=True).items():
        rows = context.base.filter(polars.col("VALUE").is_not_null())
        if inverse:   # the focus is the VALUE, the value node the ID
            rows = rows.select(polars.col("VALUE").alias("ID"), "KEY", polars.col("ID").alias("VALUE"), "INSTANCE_ID")
        plan = rows.join(context.membership, on="ID").join(rules.lazy(), on=["KEY", "CLASS"])
        if via_type:  # the referenced object's types (no Type row, no value node)
            types = context.types.select(polars.col("ID").alias("VALUE"), polars.col("CLASS").alias("_TYPE"))
            plan = plan.join(types, on="VALUE").with_columns(polars.col("_TYPE").alias("VALUE")).drop("_TYPE")
        parts.append(plan)
    return polars.concat(parts)


def _batch_emit(plan, violation_type, value=True):
    return plan.select(
        polars.col("ID"),
        polars.col("KEY"),
        (polars.col("VALUE") if value else polars.lit(None, dtype=polars.Utf8)).alias("VALUE"),
        polars.lit(violation_type, dtype=polars.Utf8).alias("VIOLATION_TYPE"),
        polars.col("MESSAGE"), polars.col("SEVERITY"), polars.col("SOURCE_SHAPE"))


def _batch_max_count(context, rules):
    rules_frame = _rules_frame(rules, lambda r: f"{r.path} occurs more than {r.params} time(s)",
                               PARAM=lambda r: float(r.params))
    plan = (_batch_path_rows(context, rules_frame)
            .group_by(["ID", *_RULE_COLUMNS, "PARAM"]).agg(_count(context, "VALUE"))
            .filter(polars.col("len") > polars.col("PARAM")))
    return [_batch_emit(plan, "sh:maxCount", value=False)]


def _batch_min_count(context, rules):
    rules_frame = _rules_frame(rules, lambda r: f"{r.path} occurs fewer than {r.params} time(s)",
                               PARAM=lambda r: float(r.params))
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
        spec = datatype_patterns(rule.params, context.lexical)
        if spec is not None:
            groups.setdefault(spec, []).append(rule)
    plans = []
    for (valid_pattern, warn_pattern), group in groups.items():
        rules_frame = _rules_frame(
            group, lambda r: f"value is not a valid {r.params}",
            MESSAGE_WARN=lambda r: (f"lexical form is narrower than the declared {r.params} "
                                    "(e.g. integer form for a float)"))
        invalid = ~polars.col("VALUE").str.contains(f"^(?:{valid_pattern})$")
        warned = (polars.col("VALUE").str.contains(f"^(?:{warn_pattern})$") & ~invalid
                  if warn_pattern else polars.lit(False))
        plans.append(
            _batch_path_rows(context, rules_frame)
            .with_columns(invalid.alias("_invalid"), warned.alias("_warned"))
            .filter(polars.col("_invalid") | polars.col("_warned"))
            .select(
                polars.col("ID"), polars.col("KEY"), polars.col("VALUE"),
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
    message = lambda r: f"value is not of node kind sh:{r.params}"   # noqa: E731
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
            _batch_path_rows(context, _rules_frame(always, message)), "sh:nodeKind"))
    for expected in ("IRI", "Literal"):
        group = [rule for rule in heuristic if rule.params == expected]
        if not group:
            continue
        is_iri = (polars.col("VALUE").str.contains(f"^(?:{REFERENCE_LIKE.pattern})$")
                  | polars.col("VALUE").is_in(context.all_ids))
        plan = (_batch_path_rows(context, _rules_frame(group, message))
                .filter(~is_iri if expected == "IRI" else is_iri))
        plans.append(_batch_emit(plan, "sh:nodeKind"))
    return plans


def _batch_in(context, rules):
    """Anti-join against the exploded allowed values: a path row with no
    (rule, allowed-value) match is a violation."""
    members = {id(rule): _members(context, rule, rule.params) for rule in rules}
    rules_frame = _rules_frame(rules, lambda r: f"value is not one of {sorted(members[id(r)][1])}",
                               LOCAL=lambda r: members[id(r)][0] is None)
    allowed = polars.LazyFrame({
        "KEY": [rule.path for rule in rules for _ in rule.params],
        "CLASS": [rule.target_on for rule in rules for _ in rule.params],
        "SOURCE_SHAPE": [rule.shape_id for rule in rules for _ in rule.params],
        "_FORM": [value for rule in rules for value in members[id(rule)][1]],
    }, schema=dict.fromkeys(("KEY", "CLASS", "SOURCE_SHAPE", "_FORM"), polars.Utf8))   # an empty sh:in types no column
    form = polars.when(polars.col("LOCAL")).then(_in_form("VALUE")).otherwise(polars.col("VALUE"))
    plan = (_batch_path_rows(context, rules_frame)
            .with_columns(form.alias("_FORM"))
            .join(allowed, on=["KEY", "CLASS", "SOURCE_SHAPE", "_FORM"], how="anti"))
    return [_batch_emit(plan, "sh:in")]


def _batch_range(context, rules):
    """triplets:range — ANY of the target's types in the allowed set conforms
    (issue #100); a target without a Type row is left to triplets:missing, one
    typed with no known class (``known_classes``) is not judged."""
    rule_key = ["KEY", "CLASS", "SOURCE_SHAPE"]
    rows = (_batch_path_rows(context, _rules_frame(rules, lambda r: f"reference target is not one of {r.params}"))
            .filter(polars.col("VALUE").is_in(context.known_ids)))
    allowed = polars.LazyFrame([(rule.path, rule.target_on, rule.shape_id, name) for rule in rules for name in rule.params],
                               schema=dict.fromkeys([*rule_key, "_TYPE"], polars.Utf8), orient="row")
    types = context.types.select(polars.col("ID").alias("VALUE"), polars.col("CLASS").alias("_TYPE"))
    conforming = rows.select("VALUE", *rule_key).unique().join(types, on="VALUE").join(allowed, on=[*rule_key, "_TYPE"], how="semi")
    return [_batch_emit(rows.join(conforming, on=["VALUE", *rule_key], how="anti"), "triplets:range")]


def _batch_missing(context, rules):
    """triplets:missing — the referenced object has no Type row in the validated data."""
    rows = _batch_path_rows(context, _rules_frame(rules, lambda r: "referenced object not found in the data"))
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


def validate(data, compiled, rdf_map=None, data_scope=None, components=None, max_workers=None,
             undefined_namespace=CIM_NS, ancestors=None, lexical=True, abort_on_first=False, **kwargs):
    """Validate triplet data against the compiled constraint table (lazy polars).

    Parameters mirror shacl_pandas.validate. Vectorized components run as one
    ``polars.collect_all`` over per-constraint LazyFrame plans; the nested and
    query components (FALLBACK_COMPONENTS) are delegated to the pandas engine
    so results are identical across both. With *abort_on_first*, a Violation
    from the vectorized pass skips the delegated components.
    """
    frame = _to_polars(data, table=kwargs.get("table"), schema=kwargs.get("schema"),
                       table_name=kwargs.get("table_name"))
    if data_scope is not None:
        frame = of_instances(frame, data_scope)
    frame = without_metadata(frame.drop_nulls("ID"))   # a row without an ID is no triple

    if "polars" not in compiled.plans:   # setdefault would re-split on every call
        compiled.plans["polars"] = split_rules(compiled.ir, PLAN_BUILDERS, FALLBACK_COMPONENTS, "polars", _own_regex_error)
    vectorized, fallback, _ = compiled.plans["polars"]
    if components is not None:
        vectorized = [rule for rule in vectorized if rule.component in components]
        fallback = [rule for rule in fallback if rule.component in components]

    # the pandas fallback resolves the targets of its own rules
    sparql_rules = [rule for rule in vectorized if rule.target_by == "SPARQL"]
    targets, notes = (shacl_pandas.sparql_targets(frame, sparql_rules, rdf_map=rdf_map,
                                                  undefined_namespace=undefined_namespace)
                      if sparql_rules else ({}, pandas.DataFrame(columns=VIOLATION_COLUMNS)))
    context = _Context(frame, rdf_map, ancestor_pairs(ancestors), targets, lexical, undefined_namespace,
                       compiled.count_elements, compiled.known_classes)
    batched, plans = {}, []
    for rule in vectorized:
        # batching joins on class membership and KEY — the other targets take the per-rule
        # path, as do a rule without a path (its value node is the focus) and an inverse
        # path over names (its focus is the IRI a VALUE stands for)
        if (rule.component in BATCH_BUILDERS and getattr(rule, "target_by", "Type") == "Type" and rule.path is not None
                and not (rule.inverse and holds_names(rule.path, context.value_types))):
            batched.setdefault(rule.component, []).append(rule)
        elif (plan := PLAN_BUILDERS[rule.component](context, rule)) is not None:
            plans.append(plan)
    for component, rules in batched.items():
        plans.extend(BATCH_BUILDERS[component](context, rules))
    results = polars.collect_all(plans)
    # polars leaves group_by / unique / join order open: each plan's rows (one rule, or a batch of
    # rules) sorted, the same on every run
    frames = [result.sort(result.columns, nulls_last=True) for result in results if result.height]

    if frames:
        violations = polars.concat(frames).to_pandas()
        # canonical schema convention: object columns, nulls as None (like the other engines)
        violations = violations.astype(object).where(violations.notna(), None)
    else:
        violations = pandas.DataFrame(columns=VIOLATION_COLUMNS)
    violations = pandas.concat([violations, notes], ignore_index=True)

    if fallback and not (abort_on_first and has_violation(violations)):
        # pass the already-converted-and-scoped frame — the pandas engine
        # would otherwise redo both from the original input
        rules = replace(compiled, ir=compiled.ir.loc[[rule.Index for rule in fallback]])
        supplement = shacl_pandas.validate(frame, rules, rdf_map=rdf_map,
                                           max_workers=max_workers, undefined_namespace=undefined_namespace,
                                           ancestors=ancestors, lexical=lexical, abort_on_first=abort_on_first,
                                           **kwargs)
        violations = pandas.concat([violations, supplement], ignore_index=True)
    return violations


def _to_polars(data, table=None, schema=None, table_name=None):
    """Any supported flavor → polars DataFrame with Utf8 columns (DuckDB: that relation)."""
    from .._engine_detect import to_polars
    frame = to_polars(data, table=table, schema=schema, table_name=table_name)
    if list(frame.columns) != list(_COLUMNS):
        frame = frame.select(list(_COLUMNS))
    return frame.with_columns([polars.col(column).cast(polars.Utf8) for column in _COLUMNS])
