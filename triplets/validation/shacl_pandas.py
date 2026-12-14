"""SHACL pandas engine — compiled-IR executor (debugging reference for the
vectorized engine family).

Operates directly on the triplet DataFrame's raw string VALUEs — no rdflib,
no rdf_map. That enables a deliberate deviation from pyshacl: the
datatype check judges the actual lexical form. rdflib reads ``"1"^^xsd:float``
as simply valid; here it is reported, on two levels:

- value outside the declared type's lexical space ("abc" for xsd:float)
  → VIOLATION_TYPE sh:datatype, the shape's declared severity
- value valid but written in a non-canonical / narrower form ("1" for
  xsd:float — integer form; "0" for xsd:boolean)
  → VIOLATION_TYPE triplets:lexicalForm, severity Warning (``lexical=False``
  skips this level)

Structure: one pure function per constraint component
``(context, rule) → violations DataFrame``, registered in
CONSTRAINT_VALIDATORS. Every validator sees the rule's path normalized to
(FOCUS, PATH_VALUE) pairs — inverse paths (sh:inversePath) swap the columns,
so direction is handled once in ``_Context.path_rows``.

sh:sparql constraints are delegated to triplets.sparql (auto engine — qlever
when built, else oxigraph, else rdflib): the engine loads the data once
(content-hash cached), each constraint runs as one SELECT with the focus
nodes bound via VALUES, and ``max_workers`` runs the constraint queries in
parallel: forked processes on rdflib (copy-on-write shares the dataset;
threads don't help GIL-bound rdflib), threads on the embedded engines (they
release the GIL while evaluating over one read-shared store). SPARQL targets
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
import multiprocessing

from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from types import SimpleNamespace

import numpy
import pandas

from .._header import without_metadata
from ..export import _iri_maps
from ..export.nquads_pandas import _id_prefixes
from ..export.nquads_utils import make_subject
from ..parser.nquads import is_node, term_text
from ..iri import (CIM_NS, LITERAL, REFERENCE, REFERENCE_LIKE, TYPE_KEY, UUID_PREFIX, class_id_prefixes, iri_pandas,
                   name_kind, namespaces, prefixes, rdf_map_entries, split_iri, value_prefixes, value_types)
from .schema_scope import ancestor_pairs
from .shacl_ir import MESSAGE_VARIABLE, datatype_spec, has_value_message, holds_names, rule_members, target_node, value_node_kind
from .shacl_report import VIOLATION_COLUMNS, has_violation
from . import value_space

logger = logging.getLogger(__name__)


_NO_IDS = numpy.array([], dtype=object)


def _isin(values, ids):
    """``values.isin(ids)`` for an ID list of any size, compared as objects: ``Series.isin``
    on the ``str`` dtype converts every member of *ids* one by one, at each call."""
    return values.astype(object).isin(ids)


class _Context:
    """Shared per-validation state: data and memoized lookups.

    Hundreds of IR rules hit the same per-class indices — build them once here
    instead of once per rule (the polars/duckdb compilers follow the same shape).
    """

    def __init__(self, data, rdf_map=None, undefined_namespace=CIM_NS, ancestors=(), lexical=True,
                 count_elements=False, iri_maps=None):
        self.data = data
        self.rdf_map = rdf_map
        self.lexical = lexical       # sh:datatype also reports triplets:lexicalForm
        self.count_elements = count_elements   # cardinality: every element (XSD), else distinct value nodes
        self.ancestors = ancestors   # (Type, ancestor) pairs — see schema_scope.ancestor_pairs
        self.undefined_namespace = undefined_namespace
        self.value_types = value_types(rdf_map)   # sh:nodeKind: schema-driven IRI/literal decision
        self.value_prefixes = value_prefixes(rdf_map)   # an enumeration's own value namespace
        self.entries = dict(rdf_map_entries(rdf_map))   # sh:lessThan*: the operands' schema types
        self.prefixes = prefixes(rdf_map)
        self.namespaces = namespaces(rdf_map)     # sh:targetNode on a class / enum value: its local name
        self.class_id_prefixes = class_id_prefixes(rdf_map)   # sh:sparql: the focus node IRIs the loaded graph holds
        self._iri_maps = iri_maps   # triplets.export._iri_maps of the data, built on first use
        self._id_prefixes = None
        self._by_key = None
        self._class_ids = None
        self._all_ids = None
        self._typed_ids = None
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

    def dataset(self):
        """rdflib dataset for the sh:sparql constraints — loaded once, reused per query."""
        with self._dataset_lock:
            if self._dataset is None:
                from .._rdflib_loader import load_dataset
                self._dataset = load_dataset(self.data, rdf_map=self.rdf_map, undefined_namespace=self.undefined_namespace)
        return self._dataset

    @property
    def iri_to_id(self):
        """IRI → the ID the export writes it for (``triplets.export._iri_maps``)."""
        return self.iri_maps()[0]

    @property
    def iri_to_value(self):
        """KEY → {IRI → the VALUE the export writes it for} (``triplets.export._iri_maps``)."""
        return self.iri_maps()[1]

    def iri_maps(self):
        if self._iri_maps is None:
            self._iri_maps = _iri_maps(self.data, self.rdf_map)
        return self._iri_maps

    def id_prefixes(self):
        """ID → its class's ID prefix (``nquads_pandas._id_prefixes``), as the N-Quads export
        writes the ID; empty without such a class."""
        if self._id_prefixes is None:
            self._id_prefixes = (_id_prefixes(self.key_rows(TYPE_KEY), self.class_id_prefixes).to_dict()
                                 if self.class_id_prefixes else {})
        return self._id_prefixes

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

    def nodes(self, key, values):
        """The VALUEs under *key* as focus nodes: a class or enumeration value is
        the IRI it stands for (``shacl_ir.holds_names``), any other VALUE its text."""
        values = values.astype(str)
        if not holds_names(key, self.value_types):
            return values
        if prefix := self.value_prefixes.get(key):   # iri.value_prefixes: namespace + value
            return iri_pandas.absolute_name(values, undefined_namespace=prefix)
        return iri_pandas.absolute_name(values, self.namespaces, self.undefined_namespace)

    def focus(self, rule):
        """The rule's focus nodes: an explicit ``focus_ids`` (set by sh:node — the
        referenced value nodes), else what ``target_by`` names: the IDs having
        the KEY, the VALUEs under the KEY, the one ID, the SPARQL target's
        result, or the Type's instances."""
        focus_ids = getattr(rule, "focus_ids", None)
        if focus_ids is not None:
            return focus_ids
        by = getattr(rule, "target_by", "Type")
        if by == "SPARQL":
            return self.targets[rule.target_on]
        if by == "KEY":
            return self.key_rows(rule.target_on)["ID"].unique()
        if by == "VALUE":
            return self.nodes(rule.target_on, self.key_rows(rule.target_on)["VALUE"].dropna()).unique()   # no VALUE, no node
        if by == "ID":
            return numpy.array([target_node(rule, self.iri_to_id)], dtype=object)
        return self.class_ids(rule.target_on)

    def path_rows(self, rule):
        """The rule's path as (FOCUS, PATH_VALUE) pairs, restricted to the rule's focus.

        Normal path:  FOCUS = row ID,   PATH_VALUE = row VALUE.
        Inverse path: FOCUS = row VALUE (the referenced focus object),
                      PATH_VALUE = row ID (the referencing object); a class
                      or enum VALUE is the IRI node it stands for (``nodes``).
        via_type:     PATH_VALUE = the referenced object's type (the
                      ( assoc rdf:type ) sequence path; SHACL path semantics:
                      a reference whose target has no Type row yields no
                      value node, hence the inner join).
        No path:      PATH_VALUE = FOCUS (the value node is the focus node).
        """
        ids = self.focus(rule)
        if rule.path is None:
            return pandas.DataFrame({"FOCUS": ids, "PATH_VALUE": ids}, dtype=object)
        rows = self.key_rows(rule.path)
        if rule.inverse:
            nodes = self.nodes(rule.path, rows["VALUE"])
            found = _isin(nodes, ids)
            frame = pandas.DataFrame({"FOCUS": nodes[found].to_numpy(),
                                      "PATH_VALUE": rows.loc[found, "ID"].to_numpy()})
        else:
            rows = rows[_isin(rows["ID"], ids)]
            frame = pandas.DataFrame({"FOCUS": rows["ID"].to_numpy(),
                                      "PATH_VALUE": rows["VALUE"].to_numpy()})
        if getattr(rule, "via_type", False):
            # a set: an object typed in several instances yields each type once
            types = self.key_rows(TYPE_KEY)[["ID", "VALUE"]].astype(str).drop_duplicates()
            frame = (frame.merge(types, left_on="PATH_VALUE", right_on="ID")
                     [["FOCUS", "VALUE"]].rename(columns={"VALUE": "PATH_VALUE"}))
        return frame

    def pair_rows(self, rule, other_path):
        """FOCUS + both paths' values, for the pair constraints (equals/disjoint/lessThan)."""
        left = self.path_rows(rule)
        other = SimpleNamespace(target_on=rule.target_on,
                                target_by=getattr(rule, "target_by", "Type"),
                                path=other_path, inverse=False,
                                focus_ids=getattr(rule, "focus_ids", None))
        right = self.path_rows(other).rename(columns={"PATH_VALUE": "OTHER_VALUE"})
        return left, right


def _frame(rule, focus, values, message, violation_type=None, severity=None):
    """Violations DataFrame in the canonical schema."""
    return pandas.DataFrame({
        "ID": list(focus),
        "KEY": rule.path,
        "VALUE": list(values) if values is not None else None,
        "VIOLATION_TYPE": violation_type or rule.component,
        "MESSAGE": rule.message or message,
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
    return _frame(rule, violating.index, None,
                  f"{rule.path} occurs fewer than {rule.params} time(s)")


def _max_count(context, rule):
    counts = _counts(context, rule)
    violating = counts[counts > rule.params]
    return _frame(rule, violating.index, None,
                  f"{rule.path} occurs more than {rule.params} time(s)")


# ── value tests ──────────────────────────────────────────────────────────────

def _datatype(context, rule):
    """sh:datatype — lexical-form check on the raw VALUE strings.

    Deviates from pyshacl by design: reports invalid lexical forms as
    sh:datatype and valid-but-non-canonical forms as triplets:lexicalForm.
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
        _frame(rule, rows.loc[invalid, "FOCUS"], rows.loc[invalid, "PATH_VALUE"],
               f"value is not a valid {rule.params}"),
        _frame(rule, rows.loc[warned, "FOCUS"], rows.loc[warned, "PATH_VALUE"],
               f"lexical form is narrower than the declared {rule.params} (e.g. integer form for a float)",
               violation_type="triplets:lexicalForm", severity="Warning"),
    ], ignore_index=True)


def _pattern(context, rule):
    rows = context.path_rows(rule)
    # SHACL pattern is a partial match (fn:matches), like pyshacl — not anchored
    bad = ~rows["PATH_VALUE"].astype(str).str.contains(rule.params, regex=True)
    return _frame(rule, rows.loc[bad, "FOCUS"], rows.loc[bad, "PATH_VALUE"],
                  f"value does not match pattern '{rule.params}'")


def _min_length(context, rule):
    rows = context.path_rows(rule)
    bad = rows["PATH_VALUE"].astype(str).str.len() < rule.params
    return _frame(rule, rows.loc[bad, "FOCUS"], rows.loc[bad, "PATH_VALUE"],
                  f"value is shorter than {rule.params} characters")


def _max_length(context, rule):
    rows = context.path_rows(rule)
    bad = rows["PATH_VALUE"].astype(str).str.len() > rule.params
    return _frame(rule, rows.loc[bad, "FOCUS"], rows.loc[bad, "PATH_VALUE"],
                  f"value is longer than {rule.params} characters")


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


def _range(comparison, description):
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
        return _frame(rule, rows.loc[bad, "FOCUS"], rows.loc[bad, "PATH_VALUE"],
                      f"value is {description} {bound}")
    return validator


def _in(context, rule):
    """Each value against the members as the VALUEs they stand for on the path; on a KEY
    the schema lacks, the value's local form (an IRI's local id); the datatype is ignored."""
    rows = context.path_rows(rule)
    kind, allowed = rule_members(rule, rule.params, context)
    values = rows["PATH_VALUE"].astype(str)
    if kind is None:
        values = values.mask(iri_pandas.is_iri(values), iri_pandas.local_value(values))
    bad = ~values.isin(set(allowed))
    return _frame(rule, rows.loc[bad, "FOCUS"], rows.loc[bad, "PATH_VALUE"],
                  f"value is not one of {sorted(allowed)}")


def _has_value(context, rule):
    rows = context.path_rows(rule)
    value = rule_members(rule, [rule.params], context)[1][0]
    having = rows.loc[rows["PATH_VALUE"].astype(str) == value, "FOCUS"]
    missing = pandas.Index(context.focus(rule)).difference(having)
    return _frame(rule, missing, None, has_value_message(rule))


def _class(context, rule):
    rows = context.path_rows(rule)
    of_class = context.class_ids(rule.params)
    bad = ~_isin(rows["PATH_VALUE"], of_class)
    return _frame(rule, rows.loc[bad, "FOCUS"], rows.loc[bad, "PATH_VALUE"],
                  f"referenced object is not of class {rule.params}")


def _schema_range(context, rule):
    """triplets:range — the referenced object conforms when ANY of its types
    is in the allowed set (RDF types are cumulative, issue #100); a target
    without a Type row is left to triplets:missing."""
    rows = context.path_rows(rule)
    allowed = numpy.concatenate([_NO_IDS, *(context.class_ids(cls) for cls in rule.params)])
    bad = _isin(rows["PATH_VALUE"], context.typed_ids) & ~_isin(rows["PATH_VALUE"], allowed)
    return _frame(rule, rows.loc[bad, "FOCUS"], rows.loc[bad, "PATH_VALUE"],
                  f"reference target is not one of {rule.params}")


def _schema_missing(context, rule):
    """triplets:missing — the referenced object has no Type row in the validated data."""
    rows = context.path_rows(rule)
    bad = ~_isin(rows["PATH_VALUE"], context.typed_ids)
    return _frame(rule, rows.loc[bad, "FOCUS"], rows.loc[bad, "PATH_VALUE"],
                  "referenced object not found in the data")


def _node_kind(context, rule):
    """sh:nodeKind — triplets store term kinds nowhere, so kind is decided like the
    N-Quads exporter decides it: by the schema when rdf_map names the path (a
    datatype key is Literal even when its values look like UUIDs — e.g.
    IdentifiedObject.mRID; an enum key is IRI), by value form otherwise. sh:IRI and
    sh:Literal only: the compile skips the blank-node kinds."""
    rows = context.path_rows(rule)
    kind = value_node_kind(rule, context.value_types)
    if kind is not None:
        is_iri = pandas.Series(kind == "iri", index=rows.index)
    else:
        values = rows["PATH_VALUE"].astype(str)
        is_iri = values.str.fullmatch(REFERENCE_LIKE) | _isin(values, context.all_ids)
    bad = ~is_iri if rule.params == "IRI" else is_iri
    return _frame(rule, rows.loc[bad, "FOCUS"], rows.loc[bad, "PATH_VALUE"],
                  f"value is not of node kind sh:{rule.params}")


# ── property pair constraints ────────────────────────────────────────────────

def _equals(context, rule):
    """sh:equals is set equality per focus node: a value present at only one
    of the two properties is a violation; matching multi-valued sets conform."""
    left, right = context.pair_rows(rule, rule.params)
    merged = left.merge(right.rename(columns={"OTHER_VALUE": "PATH_VALUE"}),
                        on=["FOCUS", "PATH_VALUE"], how="outer", indicator=True)
    bad = merged[merged["_merge"] != "both"]
    return _frame(rule, bad["FOCUS"], bad["PATH_VALUE"],
                  f"{rule.path} does not equal {rule.params}")


def _disjoint(context, rule):
    left, right = context.pair_rows(rule, rule.params)
    merged = left.merge(right, on="FOCUS")
    bad = merged[merged["PATH_VALUE"] == merged["OTHER_VALUE"]]
    return _frame(rule, bad["FOCUS"], bad["PATH_VALUE"],
                  f"{rule.path} shares a value with {rule.params}")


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


def _pair_compare(operator, description):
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
        return _frame(rule, bad["FOCUS"], bad["PATH_VALUE"],
                      f"{rule.path} is not {description} {other}")
    return validator


# ── shape-level constraints ──────────────────────────────────────────────────

def _closed(context, rule):
    """sh:closed — params is the compile-time allowed list (this shape's property
    paths + ignoredProperties). 'Type' (rdf:type) is always allowed: every
    triplets object carries it by construction.
    """
    allowed = set(rule.params) | {TYPE_KEY}
    ids = context.focus(rule)
    rows = context.data[_isin(context.data["ID"], ids) & ~context.data["KEY"].isin(allowed)]
    frame = _frame(rule, rows["ID"], rows["VALUE"], "property is not allowed on a closed shape")
    frame["KEY"] = rows["KEY"].to_numpy()
    return frame


# ── sh:sparql: delegated to triplets.sparql ──────────────────────────────────

def _sparql_query_text(rule, focus_ids, id_prefixes=None):
    """Final executable query: prefixes + SELECT with $PATH substituted and the
    focus nodes bound via VALUES ($this is the SPARQL variable ?this).

    The VALUES block opens the WHERE group: the group joins left to right, so
    the authored pattern starts from the focus nodes (SHACL's pre-bound $this). A focus
    node is the ID IRI the loaded graph holds: *id_prefixes* (``_Context.id_prefixes``)
    maps an ID of a class with an ID prefix to that prefix."""
    select = rule.params["select"]
    if rule.params["path"]:
        select = select.replace("$PATH", f"<{rule.params['path']}>")
    id_prefixes = id_prefixes or {}
    values = " ".join(make_subject(focus, id_prefixes.get(focus, UUID_PREFIX)) for focus in focus_ids)
    where = re.search(r"\bWHERE\s*\{", select, re.IGNORECASE)
    opening = where.end() if where else select.find("{") + 1   # the WHERE keyword is optional
    return rule.params["prefixes"] + f"{select[:opening]} VALUES ?this {{ {values} }} {select[opening:]}"


def _sparql_violations(rule, result, iri_to_id=None):
    """Each SELECT result row (N-Triples terms, ``sparql.query(terms=True)``) is one
    violation: $this = focus node, ?value = value, the sh:message with the row's
    variables filled in (``_solution_messages``). VALUE_KIND keeps the term kind of
    ?value (``iri.TERM_KINDS``), which no schema entry gives: ``reference`` (a node IRI,
    its ``local_id``), ``class`` / ``enum`` (an IRI shortened to its local name,
    ``iri.name_kind``) or ``literal`` (its full text, whatever it looks like). A focus or value
    IRI in *iri_to_id* (``_Context.iri_to_id``: IRI → the ID the export wrote it for) is that ID:
    a solution term has no KEY, so it reads as an ID."""
    if result is None or len(result) == 0 or "this" not in result.columns:
        return _empty()
    result = result[result["this"].notna()]   # a row without a focus node is no violation
    if len(result) == 0:                      # (rdflib serializes a spurious empty binding
        return _empty()                       #  for some aggregate queries)
    terms, result = result, result.apply(term_text)
    iri_to_id = iri_to_id or {}
    as_reference = lambda texts: iri_pandas._mapped_local_id(texts, iri_to_id)   # noqa: E731
    focus = _shorten(result["this"], as_reference, is_node(terms["this"]))
    values = None
    if "value" in result.columns:
        node = is_node(terms["value"])
        values = _shorten(result["value"], lambda texts: _mapped_local_value(texts, iri_to_id), node)
    violations = _frame(rule, focus, values, "sparql constraint violated")
    if values is not None:
        names = values.map(name_kind, na_action="ignore")
        kinds = names.where(values != _shorten(result["value"], as_reference, node), REFERENCE)
        violations["VALUE_KIND"] = kinds.where(node, LITERAL).where(values.notna()).to_numpy()
    if rule.message and MESSAGE_VARIABLE.search(rule.message):
        violations["MESSAGE"] = _solution_messages(rule.message, result, node_level=rule.path is None)
    return violations


def _mapped_local_value(texts, iri_to_id):
    """``local_value`` of IRI texts, an IRI in *iri_to_id* (IRI → bare ID) read as that ID."""
    value = iri_pandas.local_value(texts)
    if not iri_to_id:
        return value
    mapped = iri_pandas._mapped(texts, iri_to_id)
    return value.mask(mapped.notna().to_numpy(), mapped)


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
        result = sparql.query(context.data, query_text, rdf_map=context.rdf_map, return_type="pandas",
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
    and a ``triplets:invalidSparql`` Warning row flags the defective shape —
    broken rules get reported and fixed upstream, not auto-patched here.
    """
    focus_ids = context.focus(rule)
    if not len(focus_ids):
        return _empty()
    try:
        result, rejection = _select(context, _sparql_query_text(rule, focus_ids, context.id_prefixes()), terms=True)
    except Exception as error:                            # noqa: BLE001 — defective authored query
        logger.error("sh:sparql constraint %s fails on every engine: %s", rule.shape_id, error)
        return _invalid_sparql(rule.shape_id, rule.path, _not_evaluated(rule, error), severity="Violation")
    violations = _sparql_violations(rule, result, context.iri_to_id)
    if rejection is None:
        return violations
    note = _rejected(context, [rule.shape_id], rule.path, "constraint", rejection)
    return pandas.concat([violations, note], ignore_index=True)


def _not_evaluated(rule, error):
    """The message for a constraint no engine could run: name the shape and
    its target/path (anonymous property shapes only have a blank-node id),
    say plainly that nothing was checked — a shapes bug, not a data finding."""
    target = rule.target_on if rule.target_by != "SPARQL" else "sh:target"
    where = f"{target}/{rule.path}" if rule.path else target
    return (f"sh:sparql constraint of shape {split_iri(str(rule.shape_id))[1]} ({where}) was "
            f"NOT evaluated — the query is defective on every engine "
            f"(rdflib: {str(error).splitlines()[0]}). "
            f"A shapes bug, not a data finding; this constraint went unchecked.")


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
            result, rejection = _select(context, query_text)
        except Exception as error:                        # noqa: BLE001 — defective authored query
            notes.append(_unchecked_target(
                shape_ids, f"the query is defective on every engine (rdflib: {str(error).splitlines()[0]})"))
            continue
        if "this" not in result.columns:
            notes.append(_unchecked_target(shape_ids, "the query projects no ?this"))
            continue
        this = result["this"].dropna().astype(str)   # lexical: a focus node is always a node
        targets[query_text] = _shorten(this, lambda texts: iri_pandas._mapped_local_id(texts, context.iri_to_id),
                                       iri_pandas.is_iri(this)).unique()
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


def sparql_targets(data, rules, rdf_map=None, undefined_namespace=CIM_NS, iri_maps=None):
    """Focus IDs of the SPARQL targets among *rules* over *data* (any flavor
    triplets.sparql accepts) and the note rows — see ``_sparql_targets``; *iri_maps* as
    :func:`run_rules`."""
    return _sparql_targets(_Context(data, rdf_map, undefined_namespace, iri_maps=iri_maps), rules)


# fork inherits this by copy-on-write — the dataset is never pickled per task
_FORK_DATASET = None


def _sparql_worker(query_text):
    from .. import sparql
    return sparql.query(_FORK_DATASET, query_text, return_type="pandas", terms=True)


def _sparql_parallel(context, rules, max_workers):
    """Run the sh:sparql constraint queries in parallel, one task per query.

    rdflib query evaluation is GIL-bound pure Python, so it runs in forked
    processes: fork gives copy-on-write sharing of the loaded dataset (Linux).
    The embedded engines release the GIL while evaluating (oxigraph: in
    ``Store.query`` and ``QuerySolutions.serialize``; qlever: ``nogil``) and
    read-share one loaded store, so they run on threads — qlever's C++ state
    must not be forked anyway. The first query runs alone: it settles
    ``context.data_hashed`` and a cold store cache before the pool starts
    (accepted or rejected), so the threads never hash the data or load the
    store concurrently. Queries a strict engine rejects fall back to rdflib,
    which holds the GIL — those fallbacks do not run in parallel.
    """
    from .. import sparql
    tasks = [rule for rule in rules if len(context.focus(rule))]
    if not tasks:
        return []
    if sparql.get_engine("auto")[0] != "rdflib":
        frames = [_sparql(context, tasks[0])]
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            frames += pool.map(lambda rule: _sparql(context, rule), tasks[1:])
        return frames

    global _FORK_DATASET
    _FORK_DATASET = context.dataset()
    try:
        with ProcessPoolExecutor(max_workers=max_workers,
                                 mp_context=multiprocessing.get_context("fork")) as pool:
            results = list(pool.map(_sparql_worker, [_sparql_query_text(rule, context.focus(rule), context.id_prefixes())
                                                     for rule in tasks]))
    except (BrokenProcessPool, OSError) as error:
        # fork from a thread-heavy process (polars/duckdb pools, pytest) can kill
        # workers — degrade to sequential instead of failing the validation
        logger.warning("sh:sparql process pool failed (%s) — running sequentially", error)
        return [_sparql(context, rule) for rule in rules]
    finally:
        _FORK_DATASET = None
    return [_sparql_violations(rule, result, context.iri_to_id) for rule, result in zip(tasks, results)]


# ── logical operators (params: nested IR row-dict lists) ────────────────────

def _run_nested(context, row_dicts, focus_ids=None, lexical=False):
    """Validate nested IR rows (inheriting the parent's focus override, so shapes
    nested under sh:node keep judging the referenced value nodes).

    The operators and sh:node judge conformance on the lexical space: the
    triplets:lexicalForm Warnings are left out unless *lexical* (sh:property,
    which reports the nested findings as its own)."""
    rules = [SimpleNamespace(focus_ids=focus_ids, **row) for row in row_dicts]
    frames = [CONSTRAINT_VALIDATORS[rule.component](context, rule)
              for rule in rules if rule.component in CONSTRAINT_VALIDATORS]
    nested = pandas.concat(frames, ignore_index=True) if frames else _empty()
    return nested if lexical else nested[nested["VIOLATION_TYPE"] != "triplets:lexicalForm"]


def _value_pairs(rows):
    """(focus, value) string pairs of a path_rows frame — the value nodes a
    property-level operator judges."""
    return set(zip(rows["FOCUS"].astype(str), rows["PATH_VALUE"].astype(str)))


def _failed_values(pairs, result):
    """The *pairs* that *result* violates: a nested finding on a pair fails that
    pair; one with no VALUE or a value not under the path (a cardinality member,
    sh:equals) fails every value of that focus."""
    by_focus = {}
    for focus, value in pairs:
        by_focus.setdefault(focus, set()).add((focus, value))
    failed = set()
    for focus, value in zip(result["ID"].astype(str), result["VALUE"]):
        pair = (focus, str(value))
        failed |= {pair} if not pandas.isna(value) and pair in pairs else by_focus.get(focus, set())
    return failed


def _value_frame(rule, pairs, message):
    pairs = sorted(pairs)
    return _frame(rule, [focus for focus, _ in pairs], [value for _, value in pairs], message)


def _or(context, rule):
    """sh:or — violates only when EVERY alternative is violated: per focus node
    in a node shape, per value node in a property shape."""
    focus_ids = getattr(rule, "focus_ids", None)
    results = [_run_nested(context, alternative, focus_ids) for alternative in rule.params]
    if rule.path is None:
        violating_sets = [set(result["ID"]) for result in results]
        focus = sorted(set.intersection(*violating_sets)) if violating_sets else []
        return _frame(rule, focus, None, "no sh:or alternative is satisfied")
    pairs = _value_pairs(context.path_rows(rule))
    failing = set.intersection(pairs, *(_failed_values(pairs, result) for result in results))
    return _value_frame(rule, failing, "no sh:or alternative is satisfied")


def _and(context, rule):
    """sh:and — violates when ANY member is violated: per focus node in a node
    shape, per value node in a property shape."""
    focus_ids = getattr(rule, "focus_ids", None)
    results = [_run_nested(context, member, focus_ids) for member in rule.params]
    message = "not every sh:and member is satisfied"
    if rule.path is None:
        return _frame(rule, sorted(set().union(*(set(result["ID"]) for result in results))), None, message)
    pairs = _value_pairs(context.path_rows(rule))
    return _value_frame(rule, set().union(*(_failed_values(pairs, result) for result in results)), message)


def _xone(context, rule):
    """sh:xone — violates unless EXACTLY one alternative is satisfied: per focus
    node in a node shape, per value node in a property shape. An empty
    alternative (a switched-off member) is satisfied."""
    focus_ids = getattr(rule, "focus_ids", None)
    results = [_run_nested(context, alternative, focus_ids) for alternative in rule.params]
    message = "not exactly one sh:xone alternative is satisfied"
    if rule.path is None:
        violating = [set(result["ID"]) for result in results]
        focus = [node for node in context.focus(rule) if sum(node not in ids for ids in violating) != 1]
        return _frame(rule, focus, None, message)
    pairs = _value_pairs(context.path_rows(rule))
    failed = [_failed_values(pairs, result) for result in results]
    return _value_frame(rule, {pair for pair in pairs if sum(pair not in fails for fails in failed) != 1}, message)


def _node(context, rule):
    """sh:node — every value at the path must conform to the referenced shape;
    in a node shape, the focus node itself must.

    The referenced shape was expanded into nested IR rows at compile time; here
    they run with the referenced value nodes as focus. A value node that
    produces any nested violation makes the referring focus node violate sh:node.
    """
    if rule.path is None:
        nested = _run_nested(context, rule.params["rows"], getattr(rule, "focus_ids", None))
        return _frame(rule, sorted(set(nested["ID"])), None,
                      f"node does not conform to shape {rule.params['shape']}")
    rows = context.path_rows(rule)
    referenced = rows["PATH_VALUE"].unique()
    if not len(referenced):
        return _empty()
    non_conforming = set(_run_nested(context, rule.params["rows"], referenced)["ID"])
    bad = rows[_isin(rows["PATH_VALUE"], non_conforming)]
    return _frame(rule, bad["FOCUS"], bad["PATH_VALUE"],
                  f"value does not conform to shape {rule.params['shape']}")


def _property(context, rule):
    """sh:property on a property shape — the nested property shapes judge the value
    nodes and report their own findings (SHACL §4.7.2), unlike sh:node."""
    referenced = context.path_rows(rule)["PATH_VALUE"].unique()
    return _run_nested(context, rule.params["rows"], referenced, lexical=True)


def _not(context, rule):
    """sh:not — violates when it SATISFIES the negated shape: per focus node in
    a node shape, per value node in a property shape."""
    nested = _run_nested(context, rule.params, getattr(rule, "focus_ids", None))
    if rule.path is None:
        violating = set(nested["ID"])
        conforming = [focus for focus in context.focus(rule) if focus not in violating]
        return _frame(rule, conforming, None, "node conforms to the negated shape")
    pairs = _value_pairs(context.path_rows(rule))
    return _value_frame(rule, pairs - _failed_values(pairs, nested), "value conforms to the negated shape")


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
    "sh:minInclusive": _range(lambda v, limit: v < limit, "less than the minimum"),
    "sh:maxInclusive": _range(lambda v, limit: v > limit, "greater than the maximum"),
    "sh:minExclusive": _range(lambda v, limit: v <= limit, "not greater than the exclusive minimum"),
    "sh:maxExclusive": _range(lambda v, limit: v >= limit, "not less than the exclusive maximum"),
    "sh:in": _in,
    "sh:hasValue": _has_value,
    "sh:class": _class,
    "triplets:range": _schema_range,
    "triplets:missing": _schema_missing,
    "sh:nodeKind": _node_kind,
    "sh:equals": _equals,
    "sh:disjoint": _disjoint,
    "sh:lessThan": _pair_compare(lambda a, b: ~(a < b), "less than"),
    "sh:lessThanOrEquals": _pair_compare(lambda a, b: ~(a <= b), "less than or equal to"),
    "sh:closed": _closed,
    "sh:and": _and,
    "sh:or": _or,
    "sh:xone": _xone,
    "sh:not": _not,
}


def validate(data, compiled, rdf_map=None, data_scope=None, components=None, max_workers=None,
             undefined_namespace=CIM_NS, ancestors=None, lexical=True, abort_on_first=False, **kwargs):
    """Validate triplet data against the compiled constraint table.

    Parameters
    ----------
    data : triplet DataFrame (pandas/polars), arrow, or DuckDB connection
    compiled : CompiledShapes
        From ``triplets.validation.shacl.compile`` — this engine executes the IR.
    rdf_map : dict, optional
        Scoped export schema (``schema_scope.scoped_rdf_map``): typed literals for
        the sh:sparql graph and the IRI/literal decision for sh:nodeKind. Every
        other component reads the raw lexical forms.
    data_scope : iterable of INSTANCE_ID, optional
        Validate only rows of these instances. The objects the parsers add to
        every file (``iri.METADATA_TYPES``) are never validated.
    components : iterable of component names, optional
        Restrict to a subset (e.g. ``("sh:datatype",)`` for the lexical
        supplement run next to pyshacl). None = everything implemented.
    max_workers : int, optional
        Run the sh:sparql constraint queries on that many workers: forked
        processes on the rdflib engine, threads on oxigraph / qlever.
        None = sequential.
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
        data = data[data["INSTANCE_ID"].isin(list(data_scope))]
    return run_rules(without_metadata(data), compiled, rdf_map, components, max_workers, undefined_namespace,
                     ancestors, lexical, abort_on_first)


def run_rules(data, compiled, rdf_map=None, components=None, max_workers=None, undefined_namespace=CIM_NS,
              ancestors=None, lexical=True, abort_on_first=False, iri_maps=None):
    """:func:`validate` of a pandas frame already scoped and without the metadata objects — the
    fallback of the polars and duckdb engines. *iri_maps*: ``triplets.export._iri_maps`` of
    *data* when the caller has them; else built on the first rule that reads one."""
    rules = compiled.ir
    if components is not None:
        rules = rules[rules["component"].isin(components)]
    skipped = set(rules["component"]) - set(CONSTRAINT_VALIDATORS)
    if skipped:
        logger.debug("pandas engine skips components: %s (pyshacl covers them)", ", ".join(sorted(skipped)))

    context = _Context(data, rdf_map, undefined_namespace, ancestor_pairs(ancestors), lexical, compiled.count_elements,
                       iri_maps)
    selected = [rule for rule in rules.itertuples() if rule.component in CONSTRAINT_VALIDATORS]
    sparql_rules = [rule for rule in selected if rule.component == "sh:sparql"]
    context.targets, notes = _sparql_targets(context, [rule for rule in selected if rule.target_by == "SPARQL"])

    frames = [notes]
    for rule in selected:
        if rule.component != "sh:sparql":
            frames.append(CONSTRAINT_VALIDATORS[rule.component](context, rule))
            if abort_on_first and has_violation(frames[-1]):
                break
    else:   # the sh:sparql phase runs only when no rule stopped the run
        if sparql_rules and max_workers:
            frames += _sparql_parallel(context, sparql_rules, max_workers)
        else:
            frames += [_sparql(context, rule) for rule in sparql_rules]

    violations = pandas.concat(frames, ignore_index=True)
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
