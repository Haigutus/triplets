"""SHACL pandas engine.

It works on the triplet DataFrame. Only sh:sparql and SPARQL targets can need rdflib. The datatype
check reads the text of the VALUE and has two levels:

- value outside the declared type's lexical space ("abc" for xsd:float)
  → VIOLATION_TYPE sh:datatype, the shape's declared severity
- value valid but written in a non-canonical / narrower form ("1" for
  xsd:float — integer form; "0" for xsd:boolean)
  → VIOLATION_TYPE triplets:lexicalForm, severity Warning (``lexical=False``
  skips this level)

Structure: one pure function per constraint component
``(context, rule) → violations DataFrame``, registered in
CONSTRAINT_VALIDATORS. Every validator sees the rule's path as (FOCUS, PATH_VALUE)
pairs: ``_Context.path_rows``. The values of a path with steps are found once, for all
its rules (``_Context._path``).

sh:sparql constraints are delegated to triplets.sparql (auto engine — qlever
when built, else oxigraph, else rdflib): the engine loads the data once
(content-hash cached), each constraint runs as one SELECT with the focus
nodes bound via VALUES, and ``max_workers`` runs the constraint queries on
threads on the embedded engines (they release the GIL while evaluating over
one read-shared store); GIL-bound rdflib runs them one by one. SPARQL targets
run the same way, each distinct target query once per validation
(``sparql_targets`` — the polars and duckdb engines call it too).

Known limits:

- sh:nodeKind — triplets store every value as a string, so term kind is decided
  like the N-Quads exporter decides it: by the schema when rdf_map names the
  path (a datatype key is Literal even when its values look like UUIDs), by
  value form otherwise (known ID / UUID / URI scheme / enum ``PhaseCode.ABC``)
"""
import re
import logging
import threading

from concurrent.futures import ThreadPoolExecutor
from functools import cached_property
from types import SimpleNamespace

import numpy
import pandas

from .._header import of_instances, without_metadata
from ..export.nquads_utils import make_subject
from ..parser.nquads import is_node, term_text
from ..iri import (CIM_NS, CLASS, ENUM, LITERAL, REFERENCE, REFERENCE_LIKE, TYPE_KEY, UUID_RE, iri_pandas, name_kind,
                   namespaces, prefixes, rdf_map_entries, split_iri, value_prefixes, value_types)
from .schema_scope import ancestor_pairs
from .shacl_ir import (MESSAGE_VARIABLE, NAME, datatype_spec, evaluable_rows, holds_names, judges_texts, message, number_members,
                       path_key, regex_error, rule_members, value_node_kind, value_text)
from .shacl_report import NOT_EVALUATED, VIOLATION_COLUMNS, has_violation
from . import value_space

logger = logging.getLogger(__name__)


_NO_IDS = numpy.array([], dtype=object)


def _isin(values, ids):
    """``values.isin(ids)`` for an ID list of any size, compared as objects: ``Series.isin``
    on the ``str`` dtype converts every member of *ids* one by one, at each call."""
    return values.astype(object).isin(ids)


def _is_node(values):
    """Whether the export writes each VALUE of a KEY that the schema lacks as a node: an IRI or a canonical UUID."""
    return iri_pandas.is_iri(values) | values.str.match(UUID_RE.pattern, na=False).astype(bool)


class _Context:
    """Shared per-validation state: data and memoized lookups.

    Hundreds of IR rules hit the same per-class indices — build them once here
    instead of once per rule (the polars/duckdb compilers follow the same shape).
    """

    def __init__(self, data, rdf_map=None, undefined_namespace=CIM_NS, ancestors=(), lexical=True,
                 count_elements=False, known_classes=frozenset(), queries_read=(None, True)):
        self.data = data
        self.queries_read = queries_read   # by the SPARQL queries: the names of the KEYs, whether graphs (CompiledShapes)
        self.rdf_map = rdf_map
        self.lexical = lexical       # sh:datatype also reports triplets:lexicalForm
        self.count_elements = count_elements   # cardinality: every element (XSD), else distinct value nodes
        self.ancestors = ancestors   # (Type, ancestor) pairs — see schema_scope.ancestor_pairs
        self.known_classes = known_classes   # triplets:range: the classes the run defines (CompiledShapes)
        self.undefined_namespace = undefined_namespace
        self.value_types = value_types(rdf_map)   # sh:nodeKind: schema-driven IRI/literal decision
        self.value_prefixes = value_prefixes(rdf_map)   # an enumeration's own value namespace
        self.entries = dict(rdf_map_entries(rdf_map))   # sh:lessThan*: the operands' schema types
        self.prefixes = prefixes(rdf_map)
        self.namespaces = namespaces(rdf_map)     # sh:targetNode on a class / enum value: its local name
        self._by_key = None
        self._paths = {}   # path_key → the rows of a path with steps
        self._class_ids = None
        self._all_ids = None
        self._typed_ids = None
        self._known_ids = None
        self._dataset = None
        self._dataset_lock = threading.Lock()   # sh:sparql threads share one rdflib fallback load
        # The data and rdf_map cannot change between the constraint queries
        # of one validation run: after the first sh:sparql query has hashed
        # them, the rest assert data_unchanged and skip the per-query
        # content_hash and schema serialization.
        self.data_hashed = False
        # Last engine exception — a cached ingest failure re-raises the same
        # object per rule; _sparql reports it once instead of once per rule.
        self.sparql_engine_error = None
        self.targets = {}   # SPARQL target query → focus IDs (_sparql_targets)
        self.text_targets = set()   # the SPARQL target queries that give a text
        self.text_keys = {}   # KEY → whether one of its VALUEs is a text (gives_texts)
        self.nested_notes = []   # triplets:invalidSparql rows of nested sh:sparql (_run_nested)

    @cached_property
    def queried(self):
        """What the SPARQL engine loads: the rows whose KEY a query can read, and their INSTANCE_ID only when a query
        names a graph (without it the engine loads one graph, else it also makes the union of all graphs)."""
        (names, graphs), data = self.queries_read, self.data
        if names is not None:
            KEYs = [KEY for KEY in data["KEY"].dropna().unique() if KEY in names or not NAME.fullmatch(KEY)]
            data = data[data["KEY"].isin(KEYs)]
        return data if graphs else data.assign(INSTANCE_ID=None)

    def dataset(self):
        """rdflib dataset for the sh:sparql constraints — loaded once, reused per query."""
        with self._dataset_lock:
            if self._dataset is None:
                from .._rdflib_loader import load_dataset
                self._dataset = load_dataset(self.queried, rdf_map=self.rdf_map, undefined_namespace=self.undefined_namespace)
        return self._dataset

    def key_rows(self, key):
        """All rows at *key* — the data is grouped by KEY once, not per rule."""
        if self._by_key is None:
            self._by_key = {group: frame for group, frame
                            in self.data.groupby("KEY", observed=True, sort=False)}
        return self._by_key.get(key, self.data.iloc[0:0])

    def class_ids(self, class_name):
        """IDs of all instances of *class_name*, subclasses included (``ancestors``)."""
        if self._class_ids is None:
            types = self.key_rows(TYPE_KEY)[["ID", "VALUE"]].astype(object)
            if self.ancestors:
                pairs = pandas.DataFrame(self.ancestors, columns=["VALUE", "ANCESTOR"], dtype=object)
                wider = types.merge(pairs, on="VALUE")[["ID", "ANCESTOR"]].rename(columns={"ANCESTOR": "VALUE"})
                types = pandas.concat([types, wider], ignore_index=True)
            self._class_ids = {value: frame["ID"].unique() for value, frame
                               in types.groupby("VALUE", sort=False)}
        return self._class_ids.get(class_name, _NO_IDS)

    @property
    def all_ids(self):
        """Every subject ID in the data (for reference-likeness checks)."""
        if self._all_ids is None:
            self._all_ids = set(self.data["ID"].unique())
        return self._all_ids

    @property
    def typed_ids(self):
        """Every ID with a Type row — the objects a reference can resolve to."""
        if self._typed_ids is None:
            self._typed_ids = self.key_rows(TYPE_KEY)["ID"].astype(object).unique()
        return self._typed_ids

    @property
    def known_ids(self):
        """Every ID with a Type row of a ``known_classes`` class — the references triplets:range judges."""
        if self._known_ids is None:
            types = self.key_rows(TYPE_KEY)
            self._known_ids = types.loc[types["VALUE"].isin(self.known_classes), "ID"].astype(object).unique()
        return self._known_ids

    def nodes(self, key, values):
        """The VALUEs under *key* as focus nodes: a class or enumeration value is
        the IRI it stands for (``shacl_ir.holds_names``), any other VALUE its text."""
        values = values.astype(str)
        if not holds_names(key, self.value_types):
            return values
        if prefix := self.value_prefixes.get(key):   # iri.value_prefixes: namespace + value
            return iri_pandas.absolute_name(values, undefined_namespace=prefix)
        return iri_pandas.absolute_name(values, self.namespaces, self.undefined_namespace)

    def objects(self, values):
        """Whether each VALUE is an object where the schema does not tell: a node, or an ID of the data."""
        return _is_node(values) | _isin(values, self.all_ids)

    def gives_texts(self, target_by, target_on):
        """Whether a SPARQL target or a KEY that the schema lacks gives a text (``shacl_ir.evaluable_rows``)."""
        if target_by == "SPARQL":
            return target_on in self.text_targets
        if target_on not in self.text_keys:
            self.text_keys[target_on] = not self.objects(self.key_rows(target_on)["VALUE"].dropna().astype(str)).all()
        return self.text_keys[target_on]

    def focus(self, rule):
        """The rule's focus nodes: an explicit ``focus_ids`` (set by sh:node — the
        referenced value nodes), else what ``target_by`` names: the IDs having
        the KEY, the VALUEs under the KEY, the one ID, the SPARQL target's
        result, or the Type's instances."""
        focus_ids = getattr(rule, "focus_ids", None)
        if focus_ids is not None:
            return focus_ids
        by = rule.target_by
        if by == "SPARQL":
            return self.targets[rule.target_on]
        if by == "KEY":
            return self.key_rows(rule.target_on)["ID"].unique()
        if by == "VALUE":
            return self.nodes(rule.target_on, self.key_rows(rule.target_on)["VALUE"].dropna()).unique()   # no VALUE, no node
        if by == "ID":
            return numpy.array([rule.target_on], dtype=object)
        return self.class_ids(rule.target_on)

    def path_rows(self, rule):
        """The rule's path as (FOCUS, PATH_VALUE) pairs, restricted to the rule's focus: the ID and VALUE of
        the KEY's rows; without a path the focus node twice (it is the value node). A row without a VALUE
        is no value node."""
        ids = self.focus(rule)
        if rule.path is None:
            return pandas.DataFrame({"FOCUS": ids, "PATH_VALUE": ids}, dtype=object)
        rows = self._path(rule) if rule.steps else self._step(rule.path, False)
        rows = rows[_isin(rows["ID"], ids)]
        return pandas.DataFrame({"FOCUS": rows["ID"].to_numpy(), "PATH_VALUE": rows["VALUE"].to_numpy()})

    def _path(self, rule):
        """The (ID, VALUE) rows of a path with steps: each step goes on from the VALUEs of the one before,
        a VALUE without a row for it ends there. The values of the alternatives together, each once."""
        path = path_key(rule)
        if path not in self._paths:
            ways = []
            for first, *others in rule.steps:
                # both sides object: merge raises on one side with pandas 3's arrow-backed str dtype
                rows = self._step(*first).astype(object).drop_duplicates()   # stated in several instances: once
                for step in others:
                    onward = self._step(*step).astype(object).drop_duplicates().set_axis(["VALUE", "NEXT"], axis=1)
                    rows = rows.merge(onward, on="VALUE")[["ID", "NEXT"]].set_axis(["ID", "VALUE"], axis=1)
                ways.append(rows)
            self._paths[path] = pandas.concat(ways, ignore_index=True).drop_duplicates()
        return self._paths[path]

    def _step(self, key, inverse):
        """The (ID, VALUE) rows of the KEY; swapped for an inverse step, which goes from the VALUE — a class
        or enumeration name as the IRI it stands for (``nodes``) — to the ID."""
        rows = self.key_rows(key)
        rows = rows.loc[rows["VALUE"].notna(), ["ID", "VALUE"]]
        return pandas.DataFrame({"ID": self.nodes(key, rows["VALUE"]), "VALUE": rows["ID"]}) if inverse else rows

    def pair_rows(self, rule, other_path):
        """FOCUS + both paths' values, for the pair constraints (equals/disjoint/lessThan)."""
        left = self.path_rows(rule)
        other = SimpleNamespace(target_on=rule.target_on,
                                target_by=rule.target_by,
                                path=other_path, steps=(),
                                focus_ids=getattr(rule, "focus_ids", None))
        right = self.path_rows(other).rename(columns={"PATH_VALUE": "OTHER_VALUE"})
        return left, right


def _frame(rule, focus, values, violation_type=None, severity=None, **words):
    """Violations DataFrame in the canonical schema (*words*: as in ``shacl_ir.message``)."""
    return pandas.DataFrame({
        "ID": list(focus),
        "KEY": rule.path,
        "VALUE": list(values) if values is not None else None,
        "VIOLATION_TYPE": violation_type or rule.component,
        "MESSAGE": message(rule, violation_type, **words),
        "SEVERITY": severity or rule.severity,
        "SOURCE_SHAPE": rule.shape_id,
    }, columns=VIOLATION_COLUMNS)


def _empty():
    return pandas.DataFrame(columns=VIOLATION_COLUMNS)


# ── cardinality ──────────────────────────────────────────────────────────────

def _counts(context, rule):
    """Values per focus node: SHACL value nodes are a set (the same triple stated in two
    instances is one), XSD counts every element (``count_elements``); a null VALUE is none."""
    values = context.path_rows(rule).groupby("FOCUS")["PATH_VALUE"]
    return ((values.count() if context.count_elements else values.nunique())
            .reindex(context.focus(rule), fill_value=0))


def _min_count(context, rule):
    counts = _counts(context, rule)
    violating = counts[counts < rule.params]
    return _frame(rule, violating.index, None)


def _max_count(context, rule):
    counts = _counts(context, rule)
    violating = counts[counts > rule.params]
    return _frame(rule, violating.index, None)


# ── value tests ──────────────────────────────────────────────────────────────

def _datatype(context, rule):
    """sh:datatype — lexical-form check on the raw VALUE strings.

    A text that is no value of the datatype is reported as sh:datatype, a valid but
    narrower text (``1`` for xsd:float) as triplets:lexicalForm.
    """
    spec = datatype_spec(rule, context.value_types, context.lexical)
    if spec is None:
        return _empty()
    valid_pattern, warn_pattern = spec

    rows = context.path_rows(rule)
    values = rows["PATH_VALUE"].astype(str)
    invalid = ~values.str.fullmatch(valid_pattern, flags=re.ASCII)
    warned = values.str.fullmatch(warn_pattern, flags=re.ASCII) & ~invalid if warn_pattern else invalid & False

    return pandas.concat([
        _frame(rule, rows.loc[invalid, "FOCUS"], rows.loc[invalid, "PATH_VALUE"]),
        _frame(rule, rows.loc[warned, "FOCUS"], rows.loc[warned, "PATH_VALUE"],
               violation_type="triplets:lexicalForm", severity="Warning"),
    ], ignore_index=True)


def _text(context, rule, values):
    """*values* as the text sh:pattern / sh:minLength / sh:maxLength read (``shacl_ir.value_text``)."""
    values = values.astype(str)
    kind, prefix = value_text(rule, context.value_types, context.value_prefixes)
    if prefix:
        encoded = iri_pandas.encode_iri(values)
        return encoded.where(iri_pandas.is_iri(values), prefix + encoded)
    if kind in (CLASS, ENUM):
        return iri_pandas.absolute_name(values, context.namespaces, context.undefined_namespace)
    if kind == REFERENCE:
        return iri_pandas.absolute_id(values)
    if kind is None:
        return iri_pandas.absolute_id(values).where(_is_node(values), values)
    return values


# an unescaped $ outside a character class
_TEXT_END = re.compile(r"(\\.|\[\^?\]?(?:\\.|[^\]\\])*\])|\$", re.DOTALL)


def _matches(texts, regex):
    """Whether *regex* matches a part of each text (fn:matches; count, not contains, which warns
    on a group): by Python's re, or — for what only RE2 knows, ``\\p{L}`` — by an arrow string
    column. ``$`` without the m flag is the end of the text, not also a last newline's start."""
    if not re.search(r"\(\?[a-zA-Z]*m", regex):
        regex = _TEXT_END.sub(lambda part: part[1] or r"\Z", regex)
    return texts.astype(str if regex_error(re.compile, regex) else object).str.count(regex) > 0


def pattern_error(regex, nested=False, flags=""):
    """Why this engine cannot run the sh:pattern text *regex*, or None."""
    return regex_error(_matches, pandas.Series([""]), regex)


def _pattern(context, rule):
    rows = context.path_rows(rule)
    bad = ~_matches(_text(context, rule, rows["PATH_VALUE"]), rule.params)
    return _frame(rule, rows.loc[bad, "FOCUS"], rows.loc[bad, "PATH_VALUE"])


def _min_length(context, rule):
    rows = context.path_rows(rule)
    bad = _text(context, rule, rows["PATH_VALUE"]).str.len() < rule.params
    return _frame(rule, rows.loc[bad, "FOCUS"], rows.loc[bad, "PATH_VALUE"])


def _max_length(context, rule):
    rows = context.path_rows(rule)
    bad = _text(context, rule, rows["PATH_VALUE"]).str.len() > rule.params
    return _frame(rule, rows.loc[bad, "FOCUS"], rows.loc[bad, "PATH_VALUE"])


def _keys(space):
    """The values in the comparable *form* as integer keys (``value_space.key``, Python's
    reading — pandas' own datetime parse loses years outside 1677–2262), <NA> for the rest."""
    def parse(values, form):
        form = re.compile(form)
        return pandas.Series([value_space.key(space, text) if isinstance(text, str) and form.fullmatch(text) else None
                              for text in values], index=values.index, dtype="Int64")
    return parse


# value space → (values, comparable form) → comparable values, NaN / <NA> where a value does not compare
_PARSE = {"number": lambda values, form: pandas.to_numeric(values, errors="coerce"),
          "date": _keys("date"),
          "dateTime": _keys("dateTime")}


def _range(comparison):
    """Range validator factory: the values parse in the bound's value space; a value
    that does not (no cast, NaN, another form) fails every range component (SHACL:
    the comparison is not true). A number bound is a float already; any other is
    keyed like the values (``value_space.key``)."""
    def validator(context, rule):
        rows = context.path_rows(rule)
        space, bound = value_space.range_bound(rule.params)
        form = None if space == "number" else value_space.comparable(space, bound)
        parsed = _PARSE[space](rows["PATH_VALUE"], form)
        limit = bound if space == "number" else value_space.key(space, bound)
        bad = (comparison(parsed, limit) | parsed.isna()) & rows["PATH_VALUE"].notna()
        return _frame(rule, rows.loc[bad, "FOCUS"], rows.loc[bad, "PATH_VALUE"])
    return validator


def _is_number(context, rule, members, values):
    """Whether each of the *values* is a number among the *members* (``shacl_ir.number_members``)."""
    numbers = number_members(rule, context, members)
    return _PARSE["number"](values, None).astype(float).isin(numbers) if numbers else False


def _in(context, rule):
    """Each value against the members as the VALUEs they stand for on the path; on a KEY
    the schema lacks, the value's local form (an IRI's local id); the datatype is ignored.
    A number on a KEY of a number type is compared as a number."""
    rows = context.path_rows(rule)
    kind, allowed = rule_members(rule, context, rule.params)
    values = rows["PATH_VALUE"].astype(str)
    if kind is None:
        values = values.mask(iri_pandas.is_iri(values), iri_pandas.local_value(values))
    bad = ~(values.isin(set(allowed)) | _is_number(context, rule, rule.params, values))
    return _frame(rule, rows.loc[bad, "FOCUS"], rows.loc[bad, "PATH_VALUE"],
                  params=sorted(allowed))


def _has_value(context, rule):
    rows = context.path_rows(rule)
    value = rule_members(rule, context, [rule.params])[1][0]
    values = rows["PATH_VALUE"].astype(str)
    having = rows.loc[(values == value) | _is_number(context, rule, [rule.params], values), "FOCUS"]
    missing = pandas.Index(context.focus(rule)).difference(having)
    return _frame(rule, missing, None)


def _class(context, rule):
    rows = context.path_rows(rule)
    of_class = context.class_ids(rule.params)
    bad = ~_isin(rows["PATH_VALUE"], of_class)
    return _frame(rule, rows.loc[bad, "FOCUS"], rows.loc[bad, "PATH_VALUE"])


def _schema_range(context, rule):
    """triplets:range — the referenced object conforms when ANY of its types
    is in the allowed set; a target
    without a Type row is left to triplets:missing, one typed with no known
    class (``known_classes``) is not judged."""
    rows = context.path_rows(rule)
    allowed = numpy.concatenate([_NO_IDS, *(context.class_ids(cls) for cls in rule.params)])
    bad = _isin(rows["PATH_VALUE"], context.known_ids) & ~_isin(rows["PATH_VALUE"], allowed)
    return _frame(rule, rows.loc[bad, "FOCUS"], rows.loc[bad, "PATH_VALUE"])


def _schema_missing(context, rule):
    """triplets:missing — the referenced object has no Type row in the validated data."""
    rows = context.path_rows(rule)
    bad = ~_isin(rows["PATH_VALUE"], context.typed_ids)
    return _frame(rule, rows.loc[bad, "FOCUS"], rows.loc[bad, "PATH_VALUE"])


def _node_kind(context, rule):
    """sh:nodeKind — triplets store term kinds nowhere, so kind is decided like the
    N-Quads exporter decides it: by the schema when rdf_map names the path (a
    datatype key is Literal even when its values look like UUIDs — e.g.
    IdentifiedObject.mRID; an enum key is IRI), by value form otherwise. sh:IRI or
    sh:Literal: the compile gives no other kind (``shacl_ir._NODE_KINDS``)."""
    rows = context.path_rows(rule)
    kind = value_node_kind(rule, context.value_types)
    if kind is not None:
        is_iri = pandas.Series(kind == "iri", index=rows.index)
    else:
        values = rows["PATH_VALUE"].astype(str)
        is_iri = values.str.fullmatch(REFERENCE_LIKE) | _isin(values, context.all_ids)
    bad = ~is_iri if rule.params == "IRI" else is_iri
    return _frame(rule, rows.loc[bad, "FOCUS"], rows.loc[bad, "PATH_VALUE"])


# ── property pair constraints ────────────────────────────────────────────────

def _equals(context, rule):
    """sh:equals is set equality per focus node: a value present at only one
    of the two properties is a violation; matching multi-valued sets conform."""
    left, right = context.pair_rows(rule, rule.params)
    merged = left.merge(right.rename(columns={"OTHER_VALUE": "PATH_VALUE"}),
                        on=["FOCUS", "PATH_VALUE"], how="outer", indicator=True)
    bad = merged[merged["_merge"] != "both"]
    return _frame(rule, bad["FOCUS"], bad["PATH_VALUE"])


def _disjoint(context, rule):
    left, right = context.pair_rows(rule, rule.params)
    merged = left.merge(right, on="FOCUS")
    bad = merged[merged["PATH_VALUE"] == merged["OTHER_VALUE"]]
    return _frame(rule, bad["FOCUS"], bad["PATH_VALUE"])


def _typed_pair_fails(merged, space, operator):
    """Per pair of a date or dateTime *space*: the comparison fails — a value outside the
    comparable forms or the calendar, a dateTime zoned unlike the other; every pair when
    the operands are in different spaces (*space* None)."""
    if space is None:
        return pandas.Series(True, index=merged.index)
    form, zone = value_space.pair_forms(space)
    a, b = _PARSE[space](merged["PATH_VALUE"], form), _PARSE[space](merged["OTHER_VALUE"], form)
    fails = operator(a, b) | a.isna() | b.isna()
    if zone:
        fails |= (merged["PATH_VALUE"].astype(str).str.contains(zone)
                  != merged["OTHER_VALUE"].astype(str).str.contains(zone))
    return fails


def _pair_compare(operator):
    """sh:lessThan / sh:lessThanOrEquals: every path value must compare against
    every value of the other property, in the pair's value space
    (``value_space.pair_space``) — violation when the comparison fails."""
    def validator(context, rule):
        other, space = value_space.pair_space(rule, context.entries, context.prefixes)
        left, right = context.pair_rows(rule, other)
        merged = left.merge(right, on="FOCUS")
        if space == "number":
            a = pandas.to_numeric(merged["PATH_VALUE"], errors="coerce")
            b = pandas.to_numeric(merged["OTHER_VALUE"], errors="coerce")
            bad = merged[operator(a, b)]
        else:
            bad = merged[_typed_pair_fails(merged, space, operator)]
        return _frame(rule, bad["FOCUS"], bad["PATH_VALUE"])
    return validator


# ── shape-level constraints ──────────────────────────────────────────────────

def _closed(context, rule):
    """sh:closed — params is the compile-time allowed list (this shape's property
    paths + ignoredProperties). 'Type' (rdf:type) is always allowed: every
    object has it. On a property shape the rows of its value nodes are judged, each
    reported on the focus node; a text has no rows (``shacl_ir.judges_texts``).
    """
    if judges_texts(rule, context.value_types):
        return _empty()
    allowed = set(rule.params) | {TYPE_KEY}
    nodes = context.path_rows(rule)
    rows = context.data[_isin(context.data["ID"], nodes["PATH_VALUE"]) & ~context.data["KEY"].isin(allowed)]
    focus = rows["ID"]
    if rule.path is not None:   # a row for each focus node of the value node
        rows = rows.astype(object).merge(nodes.astype(object), left_on="ID", right_on="PATH_VALUE")
        focus = rows["FOCUS"]
    frame = _frame(rule, focus, rows["VALUE"])
    frame["KEY"] = rows["KEY"].to_numpy()
    return frame


# ── sh:sparql: delegated to triplets.sparql ──────────────────────────────────

def _sparql_query_text(rule, focus_ids):
    """Final executable query: prefixes + SELECT with the focus nodes bound via
    VALUES ($this is the SPARQL variable ?this).

    The VALUES block opens the WHERE group: the group joins left to right, so
    the authored pattern starts from the focus nodes (SHACL's pre-bound $this)."""
    select = rule.params["select"]
    values = " ".join(make_subject(focus) for focus in focus_ids if pandas.notna(focus))   # a null ID is no node
    where = re.search(r"\bWHERE\s*\{", select, re.IGNORECASE)
    opening = where.end() if where else select.find("{") + 1   # the WHERE keyword is optional
    return rule.params["prefixes"] + f"{select[:opening]} VALUES ?this {{ {values} }} {select[opening:]}"


def _sparql_violations(rule, result):
    """Each SELECT result row (N-Triples terms, ``sparql.query(terms=True)``) is one
    violation: $this = focus node, ?value = value, the sh:message with the row's
    variables filled in (``_solution_messages``). VALUE_KIND keeps the term kind of
    ?value (``iri.TERM_KINDS``), which no schema entry gives: ``reference`` (a node IRI,
    its ``local_id``), ``class`` / ``enum`` (an IRI shortened to its local name,
    ``iri.name_kind``) or ``literal`` (its full text, whatever it looks like)."""
    result = result[result["this"].notna()]   # a row without a focus node is no violation
    if len(result) == 0:                      # (rdflib serializes a spurious empty binding
        return _empty()                       #  for some aggregate queries)
    terms, result = result, result.apply(term_text)
    focus = _shorten(result["this"], iri_pandas.local_id, is_node(terms["this"]))
    values = None
    if "value" in result.columns:
        node = is_node(terms["value"])
        values = _shorten(result["value"], iri_pandas.local_value, node)
    violations = _frame(rule, focus, values)
    if values is not None:
        names = values.map(name_kind, na_action="ignore")
        kinds = names.where(values != _shorten(result["value"], iri_pandas.local_id, node), REFERENCE)
        violations["VALUE_KIND"] = kinds.where(node, LITERAL).where(values.notna()).to_numpy()
    if rule.message and MESSAGE_VARIABLE.search(rule.message):
        violations["MESSAGE"] = _solution_messages(rule.message, result, node_level=rule.path is None)
    return violations


def _solution_messages(message, result, node_level=False):
    """*message* once per solution, each ``{?name}`` / ``{$name}`` replaced by the
    solution's term for that variable as the query returned it (an IRI whole, a
    literal's lexical form — what pyshacl writes); a variable the solution does not
    bind stays as written. On a node shape (*node_level*) the value of a solution
    without ``?value`` is the focus node, as in its result."""
    if node_level:
        value = result["value"] if "value" in result.columns else pandas.Series(None, index=result.index, dtype=object)
        result = result.assign(value=value.astype(object).where(value.notna(), result["this"]))
    names = [name for name in dict.fromkeys(MESSAGE_VARIABLE.findall(message)) if name in result.columns]
    bound = result[names].astype(object).where(result[names].notna(), None)
    return [MESSAGE_VARIABLE.sub(lambda variable: variable[0] if solution.get(variable[1]) is None
                                 else str(solution[variable[1]]), message)
            for solution in bound.to_dict("records")]


def _shorten(texts, rule, node):
    """SPARQL result texts → triplet form: the IRIs (*node*) decoded, then the column *rule*
    (``local_id`` for the focus, ``local_value`` for the value); literals verbatim (a literal
    ``urn:uuid:…`` or ``_name`` keeps its text) and blank nodes as written (``_:b0``)."""
    return rule(iri_pandas.decode_iri(texts.where(node))).where(node, texts)


def _select(context, query_text, terms=False):
    """One SELECT over the run's data on the auto SPARQL engine, its values lexical
    strings, or with *terms* N-Triples terms (``sparql.query(terms=True)``: the term
    kinds of a constraint's ?value kept) → (result,
    rejection): a strict engine's rejection is re-run on rdflib and returned as
    *rejection* (None when the auto engine ran it). Raises when rdflib fails
    too — the query is defective on every engine."""
    from .. import sparql
    # rdflib queries the shared pre-loaded dataset; other engines (qlever,
    # oxigraph) take the raw frame and manage their own engine-state cache
    # (one build, content-hashed)
    if sparql.get_engine("auto")[0] == "rdflib":
        return sparql.query(context.dataset(), query_text, return_type="pandas", terms=terms), None
    try:
        result = sparql.query(context.queried, query_text, rdf_map=context.rdf_map, return_type="pandas",
                              data_unchanged=context.data_hashed, undefined_namespace=context.undefined_namespace,
                              terms=terms)
        context.data_hashed = True
        return result, None
    except Exception as error:                            # noqa: BLE001 — engine strictness
        # the engine hashes the data before loading or querying, and
        # data_unchanged only reuses a digest stored for this very object
        context.data_hashed = True
        return sparql.query(context.dataset(), query_text, engine="rdflib", return_type="pandas", terms=terms), error


def _rejected(context, shape_ids, path, what, error):
    """The Warning notes, one per shape in *shape_ids*, for a query a strict
    engine rejected and rdflib still ran. A cached ingest failure (data vs
    schema) re-raises the same exception object for every query — reported
    once, not once per query; per-query rejections are fresh exceptions and
    keep their own notes."""
    from .. import sparql
    repeated = error is context.sparql_engine_error
    context.sparql_engine_error = error
    if repeated:
        return _empty()
    logger.warning("%s of %s rejected by %s — evaluated with rdflib and the shape flagged "
                   "(fix the rule upstream):\n%s", what, ", ".join(shape_ids), sparql.get_engine("auto")[0], error)
    message = (f"{str(error).splitlines()[0]} — the {what} WAS still evaluated "
               f"via the rdflib fallback; fix the shape/data upstream")
    return pandas.concat([_invalid_sparql(shape_id, path, message) for shape_id in shape_ids], ignore_index=True)


def _sparql(context, rule):
    """Run one sh:sparql constraint. Queries run exactly as authored — no fixing.

    When a strict engine (qlever, oxigraph) rejects a query, the constraint is
    still evaluated on the lenient rdflib engine so the report stays complete,
    and a ``triplets:invalidSparql`` Warning row names the defective shape.
    """
    focus_ids = context.focus(rule)
    if not len(focus_ids):
        return _empty()
    try:
        result, rejection = _select(context, _sparql_query_text(rule, focus_ids), terms=True)
    except Exception as error:                            # noqa: BLE001 — defective authored query
        logger.error("sh:sparql constraint %s fails on every engine: %s", rule.shape_id, error)
        return _invalid_sparql(rule.shape_id, rule.path, _not_evaluated(rule, _defective(error)), severity="Violation")
    if not _has_focus(result):
        return _invalid_sparql(rule.shape_id, rule.path, _not_evaluated(rule, NO_FOCUS), severity="Violation")
    violations = _sparql_violations(rule, result)
    if rejection is None:
        return violations
    note = _rejected(context, [rule.shape_id], rule.path, "constraint", rejection)
    return pandas.concat([violations, note], ignore_index=True)


def _not_evaluated(rule, reason):
    """The message for a constraint no engine could run for *reason*: name the shape and
    its target/path (anonymous property shapes only have a blank-node id),
    say plainly that nothing was checked — a shapes bug, not a data finding."""
    target = rule.target_on if rule.target_by != "SPARQL" else "sh:target"
    where = f"{target}/{path_key(rule)}" if rule.path else target
    return (f"sh:sparql constraint of shape {split_iri(str(rule.shape_id))[1]} ({where}) was "
            f"NOT evaluated — {reason}. "
            f"A shapes bug, not a data finding; this constraint went unchecked.")


NO_FOCUS = "the query projects no ?this"   # why a sh:sparql constraint or a SPARQL target went unchecked


def _has_focus(result):
    """Whether a query *result* has the ``?this`` column; an ASK query gives True or False, no table."""
    return "this" in getattr(result, "columns", ())


def _defective(error):
    """Why a query no engine can run went unchecked: rdflib's error, its first line."""
    return f"the query is defective on every engine (rdflib: {str(error).splitlines()[0]})"


def _invalid_sparql(shape_id, path, message, severity="Warning"):
    """One report row flagging a query an engine rejected — the caller words
    the message (rejected-but-evaluated vs not evaluated at all)."""
    return pandas.DataFrame({
        "ID": [None],
        "KEY": path,
        "VALUE": None,
        "VIOLATION_TYPE": "triplets:invalidSparql",
        "MESSAGE": message,
        "SEVERITY": severity,
        "SOURCE_SHAPE": shape_id,
    }, columns=VIOLATION_COLUMNS)


def _sparql_targets(context, rules):
    """The focus IDs of the SPARQL-targeted *rules* as {query: IDs} — each
    distinct target query runs once — plus the note rows, one per NodeShape
    (``rule.shapes[0]``) the query targets. A target query no engine can run,
    or one that projects no ``?this``, gives those shapes no focus and a
    ``triplets:invalidSparql`` Violation each; a strict engine's rejection is
    evaluated on rdflib and flagged with a Warning, like sh:sparql."""
    shapes = {}
    for rule in rules:
        shapes.setdefault(rule.target_on, set()).add(rule.shapes[0])
    targets, notes = {}, [_empty()]
    for query_text, shape_ids in shapes.items():
        shape_ids = sorted(shape_ids)
        targets[query_text] = _NO_IDS
        try:
            result, rejection = _select(context, query_text, terms=True)
        except Exception as error:                        # noqa: BLE001 — defective authored query
            notes.append(_unchecked_target(shape_ids, _defective(error)))
            continue
        if not _has_focus(result):
            notes.append(_unchecked_target(shape_ids, NO_FOCUS))
            continue
        terms = result["this"].dropna()
        nodes = is_node(terms)
        this = _shorten(term_text(terms), iri_pandas.local_id, nodes)
        targets[query_text] = this.unique()
        if not nodes.all() and not context.objects(this[~nodes]).all():
            context.text_targets.add(query_text)
        if rejection is not None:
            notes.append(_rejected(context, shape_ids, None, "SPARQL target", rejection))
    return targets, pandas.concat(notes, ignore_index=True)


def _unchecked_target(shape_ids, reason):
    """One Violation per NodeShape whose SPARQL target gave no focus for *reason*."""
    logger.error("SPARQL target of %s not evaluated: %s", ", ".join(shape_ids), reason)
    return pandas.concat([_invalid_sparql(shape_id, None, (
        f"SPARQL target of shape {split_iri(shape_id)[1]} was NOT evaluated — {reason}. "
        f"A shapes bug, not a data finding; the shape went unchecked."), severity="Violation")
        for shape_id in shape_ids], ignore_index=True)


def sparql_targets(data, rules, rdf_map=None, undefined_namespace=CIM_NS, queries_read=(None, True)):
    """Focus IDs of the SPARQL targets among *rules* over *data* (any flavor
    triplets.sparql accepts) and the note rows — see ``_sparql_targets``."""
    return _sparql_targets(_Context(data, rdf_map, undefined_namespace, queries_read=queries_read), rules)


def _sparql_rules(context, rules, max_workers):
    """Run the sh:sparql constraint queries on *max_workers* threads, one task per query.

    The embedded engines release the GIL while evaluating (oxigraph: in
    ``Store.query`` and ``QuerySolutions.serialize``; qlever: ``nogil``) and
    read-share one loaded store. The first query runs alone: it settles
    ``context.data_hashed`` and a cold store cache before the pool starts
    (accepted or rejected), so the threads never hash the data or load the
    store concurrently, unless the caller clears the caches meanwhile. With any
    other engine (rdflib holds the GIL) the queries run one by one, in the
    caller's thread.
    """
    from .. import sparql
    rules = [rule for rule in rules if len(context.focus(rule))]
    if len(rules) < 2 or not max_workers or max_workers == 1 or sparql.get_engine("auto")[0] not in ("qlever", "oxigraph"):
        return [_sparql(context, rule) for rule in rules]
    with ThreadPoolExecutor(max_workers) as pool:
        return [_sparql(context, rules[0]), *pool.map(lambda rule: _sparql(context, rule), rules[1:])]


# ── logical operators (params: nested IR row-dict lists) ────────────────────

def _run_nested(context, row_dicts, focus_ids=None, lexical=False):
    """Validate nested IR rows (inheriting the parent's focus override, so shapes
    nested under sh:node keep judging the referenced value nodes).

    The operators and sh:node judge conformance on the lexical space: the
    triplets:lexicalForm Warnings are left out unless *lexical* (sh:property,
    which reports the nested findings as its own). A nested sh:sparql's
    ``triplets:invalidSparql`` row is no finding on a node: it goes to the run's
    report (``context.nested_notes``), and a query no engine runs judges nothing."""
    rules = [SimpleNamespace(focus_ids=focus_ids, **row) for row in row_dicts]
    frames = [CONSTRAINT_VALIDATORS[rule.component](context, rule)
              for rule in rules if rule.component in CONSTRAINT_VALIDATORS]
    nested = pandas.concat(frames, ignore_index=True) if frames else _empty()
    notes = nested["VIOLATION_TYPE"] == "triplets:invalidSparql"
    context.nested_notes.append(nested[notes])
    nested = nested[~notes]
    return nested if lexical else nested[nested["VIOLATION_TYPE"] != "triplets:lexicalForm"]


def _value_pairs(rows):
    """(focus, value) string pairs of a path_rows frame — the value nodes a
    property-level operator judges."""
    return set(zip(rows["FOCUS"].astype(str), rows["PATH_VALUE"].astype(str)))


def _value_failures(context, rule, members):
    """A property shape's operator judges each value node against each member:
    the members run with the value nodes as their focus nodes.
    Returns the (focus, value) pairs and, per member, the pairs whose value
    node does not conform to it."""
    rows = context.path_rows(rule)
    pairs = _value_pairs(rows)
    referenced = rows["PATH_VALUE"].unique()
    failed = []
    for member in members:
        ids = set(_run_nested(context, member, referenced)["ID"].astype(str)) if len(referenced) else set()
        failed.append({pair for pair in pairs if pair[1] in ids})
    return pairs, failed


def _value_frame(rule, pairs):
    pairs = sorted(pairs)
    return _frame(rule, [focus for focus, _ in pairs], [value for _, value in pairs])


def _focus_failures(context, rule, members):
    """Per member, the focus nodes of a node shape that do not conform to it."""
    focus_ids = getattr(rule, "focus_ids", None)
    return [set(_run_nested(context, member, focus_ids)["ID"]) for member in members]


def _or(context, rule):
    """sh:or — violates only when EVERY alternative is violated: per focus node
    in a node shape, per value node in a property shape."""
    if rule.path is None:
        failed = _focus_failures(context, rule, rule.params)
        return _frame(rule, sorted(set.intersection(*failed)) if failed else [], None)
    pairs, failed = _value_failures(context, rule, rule.params)
    return _value_frame(rule, set.intersection(pairs, *failed))


def _and(context, rule):
    """sh:and — violates when ANY member is violated: per focus node in a node
    shape, per value node in a property shape."""
    if rule.path is None:
        return _frame(rule, sorted(set().union(*_focus_failures(context, rule, rule.params))), None)
    _, failed = _value_failures(context, rule, rule.params)
    return _value_frame(rule, set().union(*failed))


def _xone(context, rule):
    """sh:xone — violates unless EXACTLY one alternative is satisfied: per focus
    node in a node shape, per value node in a property shape. An empty
    alternative (a switched-off member) is satisfied."""
    if rule.path is None:
        failed = _focus_failures(context, rule, rule.params)
        return _frame(rule, [node for node in context.focus(rule) if sum(node not in ids for ids in failed) != 1], None)
    pairs, failed = _value_failures(context, rule, rule.params)
    return _value_frame(rule, {pair for pair in pairs if sum(pair not in fails for fails in failed) != 1})


def _node(context, rule):
    """sh:node — every value at the path must conform to the referenced shape;
    in a node shape, the focus node itself must.

    The referenced shape was expanded into nested IR rows at compile time; here
    they run with the referenced value nodes as focus. A value node that
    produces any nested violation makes the referring focus node violate sh:node.
    """
    if rule.path is None:
        nested = _run_nested(context, rule.params["rows"], getattr(rule, "focus_ids", None))
        return _frame(rule, sorted(set(nested["ID"])), None)
    rows = context.path_rows(rule)
    referenced = rows["PATH_VALUE"].unique()
    if not len(referenced):
        return _empty()
    non_conforming = set(_run_nested(context, rule.params["rows"], referenced)["ID"])
    bad = rows[_isin(rows["PATH_VALUE"], non_conforming)]
    return _frame(rule, bad["FOCUS"], bad["PATH_VALUE"])


def _property(context, rule):
    """sh:property on a property shape — the nested property shapes judge the value
    nodes and report their own findings, unlike sh:node."""
    referenced = context.path_rows(rule)["PATH_VALUE"].unique()
    return _run_nested(context, rule.params["rows"], referenced, lexical=True)


def _not(context, rule):
    """sh:not — violates when it SATISFIES the negated shape: per focus node in
    a node shape, per value node in a property shape."""
    if rule.path is None:
        (failed,) = _focus_failures(context, rule, [rule.params])
        return _frame(rule, [focus for focus in context.focus(rule) if focus not in failed], None)
    pairs, (failed,) = _value_failures(context, rule, [rule.params])
    return _value_frame(rule, pairs - failed)


# component → validator. The polars and duckdb compilers implement this same
# registry against CompiledShapes.plans.
CONSTRAINT_VALIDATORS = {
    "sh:sparql": _sparql,
    "sh:node": _node,
    "sh:property": _property,
    "sh:minCount": _min_count,
    "sh:maxCount": _max_count,
    "sh:datatype": _datatype,
    "sh:pattern": _pattern,
    "sh:minLength": _min_length,
    "sh:maxLength": _max_length,
    "sh:minInclusive": _range(lambda v, limit: v < limit),
    "sh:maxInclusive": _range(lambda v, limit: v > limit),
    "sh:minExclusive": _range(lambda v, limit: v <= limit),
    "sh:maxExclusive": _range(lambda v, limit: v >= limit),
    "sh:in": _in,
    "sh:hasValue": _has_value,
    "sh:class": _class,
    "triplets:range": _schema_range,
    "triplets:missing": _schema_missing,
    "sh:nodeKind": _node_kind,
    "sh:equals": _equals,
    "sh:disjoint": _disjoint,
    "sh:lessThan": _pair_compare(lambda a, b: ~(a < b)),
    "sh:lessThanOrEquals": _pair_compare(lambda a, b: ~(a <= b)),
    "sh:closed": _closed,
    "sh:and": _and,
    "sh:or": _or,
    "sh:xone": _xone,
    "sh:not": _not,
}


def validate(data, compiled, rdf_map=None, data_scope=None, components=None, max_workers=4,
             undefined_namespace=CIM_NS, ancestors=None, lexical=True, abort_on_first=False, **kwargs):
    """Validate triplet data against the compiled constraint table.

    Parameters
    ----------
    data : triplet DataFrame (pandas/polars), arrow, or DuckDB connection
    compiled : CompiledShapes
        From ``triplets.validation.shacl.compile`` — this engine executes the IR.
    rdf_map : dict, optional
        Scoped export schema (``schema_scope.scoped_rdf_map``): typed literals for
        the sh:sparql graph, and how the components read the VALUE of a KEY: IRI or
        literal, datatype, namespace.
    data_scope : iterable of INSTANCE_ID, optional
        Validate only rows of these instances. The objects the parsers add to
        every file (``iri.METADATA_TYPES``) are never validated.
    components : iterable of component names, optional
        Run only these (``shacl.validate`` also takes a single name). None = everything implemented.
    max_workers : int, default 4
        Threads for the sh:sparql constraint queries (oxigraph / qlever; other engines
        run them one by one). 1 or None = one by one.
    ancestors : dict, optional
        ``schema_scope.class_ancestors`` map: class targets and sh:class also
        match subclass instances. None = exact rdf:type only.
    lexical : bool, default True
        sh:datatype also reports valid-but-narrower forms as triplets:lexicalForm
        Warnings; False checks the lexical space only.
    abort_on_first : bool, default False
        Stop after the first rule that finds a Violation (``has_violation``);
        the sh:sparql phase then does not run.
    """
    data = _to_pandas(data, table=kwargs.get("table"), schema=kwargs.get("schema"),
                      table_name=kwargs.get("table_name"))
    if data_scope is not None:
        data = of_instances(data, data_scope)
    data = without_metadata(data.dropna(subset=["ID"]))   # a row without an ID is no triple

    rules = compiled.ir
    if components is not None:
        rules = rules[rules["component"].isin(components)]
    skipped = set(rules["component"]) - set(CONSTRAINT_VALIDATORS)
    if skipped:
        logger.debug("pandas engine skips components: %s (pyshacl covers them)", ", ".join(sorted(skipped)))

    context = _Context(data, rdf_map, undefined_namespace, ancestor_pairs(ancestors), lexical, compiled.count_elements,
                       compiled.known_classes, compiled.queries_read)
    targeted = rules[(rules["target_by"] == "SPARQL") & rules["component"].isin(CONSTRAINT_VALIDATORS)]
    context.targets, notes = _sparql_targets(context, targeted.itertuples())
    rules, skipped = evaluable_rows(rules, context.value_types, context.value_prefixes, context.gives_texts)
    selected = [rule for rule in rules.itertuples() if rule.component in CONSTRAINT_VALIDATORS]
    sparql_rules = [rule for rule in selected if rule.component == "sh:sparql"]

    left_out = pandas.DataFrame([(None, None, None, NOT_EVALUATED, reason, "Info", shapes[-1]) for shapes, reason, _ in skipped],
                                columns=VIOLATION_COLUMNS)
    frames = [notes, left_out]
    for rule in selected:
        if rule.component != "sh:sparql" and len(context.focus(rule)):   # no focus node, no finding
            frames.append(CONSTRAINT_VALIDATORS[rule.component](context, rule))
            if abort_on_first and has_violation(frames[-1]):
                break
    else:   # the sh:sparql phase runs only when no rule stopped the run
        frames += _sparql_rules(context, sparql_rules, max_workers)

    violations = pandas.concat([*frames, *context.nested_notes], ignore_index=True)
    # a defective shape fans out to one rule per sh:targetClass — flag it once
    invalid = violations["VIOLATION_TYPE"] == "triplets:invalidSparql"
    if invalid.any():
        violations = pandas.concat([violations[~invalid], violations[invalid].drop_duplicates()],
                                   ignore_index=True)
    return violations


def _to_pandas(data, table=None, schema=None, table_name=None):
    """Any supported flavor → pandas triplet DataFrame (DuckDB: that relation)."""
    from .._engine_detect import to_pandas
    return to_pandas(data, table=table, schema=schema, table_name=table_name)
