"""SHACL DuckDB engine — compiled-IR executor for larger-than-memory data.

Every constraint compiles to one SQL query against the connection's configured triplets table
(``[ID, KEY, VALUE, INSTANCE_ID]``); the rules of a class and one KEY of the ``_TABLE_COMPONENTS``
(cardinality, datatype, sh:in, the schema reference checks) compile together, to one query per
component over a table of their rules.
Validation streams through DuckDB's vectorized executor and spills to disk instead of
requiring the dataset in RAM. Input is a DuckDB connection holding the table (``con.read_rdf(...)``);
any other flavor (pandas/polars/arrow) is registered into an in-memory
connection, which makes the engine uniformly testable.

Semantics are identical to the pandas/polars engines (same IR, same canonical
violations schema, same lexical-form datatype deviation). The nested and
query components (sh:or, sh:and, sh:not, sh:node, sh:sparql) delegate to the
pandas implementations — they materialize the (scoped) table, which is fine:
those are a handful of rows even in the real profiles, and sh:sparql needs an
rdflib graph anyway. SPARQL targets materialize it the same way: their focus
IDs resolve through ``shacl_pandas.sparql_targets`` into the ``_shacl_targets``
table the SQL reads.

Explicitly selected (``engine="duckdb"``), not in the auto order: polars owns
the in-memory fast path; this engine is the deliberate choice when the data
does not fit.
"""
from dataclasses import replace

import pandas

from .._engine_detect import flavor
from .._header import instances_sql
from .shacl_ir import (datatype_spec, has_value_message, holds_names, member_values, name_key, path_kind, path_prefix,
                       regex_error, split_rules, value_node_kind, value_text, FALLBACK_COMPONENTS)
from .schema_scope import ancestor_pairs
from .shacl_report import VIOLATION_COLUMNS, has_violation
from ..iri import (CIM_NS, CLASS, DISTRIBUTION_KEYS, ENUM, METADATA_TYPES, REFERENCE, REFERENCE_LIKE, TYPE_KEY, UUID_RE,
                   iri_duckdb, iri_pandas, namespaces, prefixes, rdf_map_entries, value_prefixes, value_types)
from . import shacl_pandas, value_space

_BATCH_SIZE = 100  # constraints per UNION ALL statement


def _class_sql():
    """Instances of a class (bound with one class-name parameter): the ``_shacl_types``
    table ``validate`` builds — Type rows, plus each ancestor class with rdf_map."""
    return "SELECT ID FROM _shacl_types WHERE VALUE = ?"


def _focus_sql(rule, table, context):
    """The rule's focus nodes (bound with one target_on parameter), by ``target_by``:
    the IDs having the KEY, the VALUEs under the KEY (classes and enumeration values
    as the IRIs they stand for, ``_shacl_names``), the one ID, the SPARQL target's
    result (``_shacl_targets``), or the Type's instances."""
    by = getattr(rule, "target_by", "Type")
    if by == "SPARQL":
        return "SELECT ID FROM _shacl_targets WHERE QUERY = ?"
    if by == "KEY":
        return f"SELECT DISTINCT ID FROM {table} WHERE KEY = ?"
    if by == "VALUE" and holds_names(rule.target_on, context.value_types):
        return "SELECT IRI AS ID FROM _shacl_names WHERE KEY = ?"
    if by == "VALUE":
        return f"SELECT DISTINCT VALUE AS ID FROM {table} WHERE KEY = ? AND VALUE IS NOT NULL"
    if by == "ID":
        return "SELECT ? AS ID"
    return _class_sql()


def _rows_sql(rule, table, context):
    """The rule's path as (FOCUS, PV) rows — inverse- and via_type-aware, like
    the other engines (via_type: PV = the referenced object's type; a target
    without a Type row yields no value node, hence the inner join; under an inverse
    path a class or enumeration VALUE is the IRI it stands for, ``_shacl_names``); without
    a path the value node is the focus node."""
    if rule.path is None:
        return f"SELECT ID AS FOCUS, ID AS PV FROM ({_focus_sql(rule, table, context)})", [rule.target_on]
    if rule.inverse and holds_names(rule.path, context.value_types):
        sql = (f"SELECT n.IRI AS FOCUS, t.ID AS PV FROM {table} t JOIN _shacl_names n ON n.KEY = t.KEY AND n.VALUE = t.VALUE "
               f"WHERE t.KEY = ? AND n.IRI IN ({_focus_sql(rule, table, context)})")
    elif rule.inverse:
        sql = (f"SELECT VALUE AS FOCUS, ID AS PV FROM {table} "
               f"WHERE KEY = ? AND VALUE IN ({_focus_sql(rule, table, context)})")
    else:
        sql = (f"SELECT ID AS FOCUS, VALUE AS PV FROM {table} "
               f"WHERE KEY = ? AND VALUE IS NOT NULL AND ID IN ({_focus_sql(rule, table, context)})")
    if getattr(rule, "via_type", False):
        sql = (f"SELECT r.FOCUS AS FOCUS, t.VALUE AS PV FROM ({sql}) r "
               f"JOIN (SELECT DISTINCT ID, VALUE FROM {table} WHERE KEY = '{TYPE_KEY}') t ON t.ID = r.PV")
    return sql, [rule.path, rule.target_on]


def _wrap(rule, message, from_sql, from_params, where_sql, where_params, value_expr="PV"):
    """Canonical violation SELECT around a (FOCUS, PV) source and a violation condition.

    Parameter order follows placeholder order in the SQL text:
    constants (select list) → source subquery → WHERE condition.
    """
    sql = (f"SELECT FOCUS AS ID, ? AS KEY, {value_expr} AS VALUE, ? AS VIOLATION_TYPE, "
           f"? AS MESSAGE, ? AS SEVERITY, ? AS SOURCE_SHAPE FROM ({from_sql}) WHERE {where_sql}")
    constants = [rule.path, rule.component, rule.message or message, rule.severity, rule.shape_id]
    return sql, constants + list(from_params) + list(where_params)


_NULL_VALUE = "CAST(NULL AS VARCHAR)"


# ── SQL builders: (rule, table, context) → (sql, params) ─────────────────────

def _min_count(rule, table, context):
    rows, rows_params = _rows_sql(rule, table, context)
    from_sql = (f"SELECT f.ID AS FOCUS FROM ({_focus_sql(rule, table, context)}) f "
                f"LEFT JOIN (SELECT FOCUS, {context.count} AS n FROM ({rows}) GROUP BY FOCUS) c "
                f"ON f.ID = c.FOCUS WHERE COALESCE(c.n, 0) < ?")
    return _wrap(rule, f"{rule.path} occurs fewer than {rule.params} time(s)",
                 from_sql, [rule.target_on, *rows_params, rule.params], "TRUE", [],
                 value_expr=_NULL_VALUE)


def _max_count(rule, table, context):
    rows, rows_params = _rows_sql(rule, table, context)
    from_sql = f"SELECT FOCUS FROM ({rows}) GROUP BY FOCUS HAVING {context.count} > ?"
    return _wrap(rule, f"{rule.path} occurs more than {rule.params} time(s)",
                 from_sql, [*rows_params, rule.params], "TRUE", [], value_expr=_NULL_VALUE)


def _datatype(rule, table, context):
    """Two-level lexical check (same deviation as the other vectorized engines)."""
    spec = datatype_spec(rule, context.value_types, context.lexical)
    if spec is None:
        return None
    valid_pattern, warn_pattern = spec
    rows, rows_params = _rows_sql(rule, table, context)

    warn_sql = "regexp_full_match(PV, ?)" if warn_pattern else "FALSE"
    warn_params = [warn_pattern] if warn_pattern else []
    sql = (f"SELECT FOCUS AS ID, ? AS KEY, PV AS VALUE, "
           f"CASE WHEN inv THEN 'sh:datatype' ELSE 'triplets:lexicalForm' END AS VIOLATION_TYPE, "
           f"CASE WHEN inv THEN ? ELSE ? END AS MESSAGE, "
           f"CASE WHEN inv THEN ? ELSE 'Warning' END AS SEVERITY, "
           f"? AS SOURCE_SHAPE "
           f"FROM (SELECT FOCUS, PV, NOT regexp_full_match(PV, ?) AS inv, {warn_sql} AS wrn "
           f"      FROM ({rows})) WHERE inv OR wrn")
    params = [rule.path,
              rule.message or f"value is not a valid {rule.params}",
              f"lexical form is narrower than the declared {rule.params} (e.g. integer form for a float)",
              rule.severity, rule.shape_id,
              valid_pattern, *warn_params, *rows_params]
    return sql, params


def _text(rule, context):
    """PV as the text sh:pattern / sh:minLength / sh:maxLength read (``shacl_ir.value_text``);
    a class or enumeration name is its IRI from ``_shacl_names``."""
    kind, prefix = value_text(rule, context.value_types, context.value_prefixes)
    if prefix:
        return iri_duckdb.encode_iri(f"CASE WHEN {iri_duckdb.is_iri('PV')} THEN PV ELSE {_quote(prefix)} || PV END")
    if kind in (CLASS, ENUM):
        return f"(SELECT IRI FROM _shacl_names n WHERE n.KEY = {_quote(name_key(rule))} AND n.VALUE = PV)"
    if kind == REFERENCE:
        return iri_duckdb.absolute_id("PV")
    if kind is None:
        node = f"({iri_duckdb.is_iri('PV')} OR regexp_matches(PV, {_quote(UUID_RE.pattern)}))"
        return f"CASE WHEN {node} THEN {iri_duckdb.absolute_id('PV')} ELSE PV END"
    return "PV"


def _quote(text):
    return "'" + text.replace("'", "''") + "'"


def _pattern(rule, table, context):
    rows, rows_params = _rows_sql(rule, table, context)
    return _wrap(rule, f"value does not match pattern '{rule.params}'",
                 rows, rows_params, f"NOT regexp_matches({_text(rule, context)}, ?)", [rule.params])


def _min_length(rule, table, context):
    rows, rows_params = _rows_sql(rule, table, context)
    return _wrap(rule, f"value is shorter than {rule.params} characters",
                 rows, rows_params, f"length({_text(rule, context)}) < ?", [rule.params])


def _max_length(rule, table, context):
    rows, rows_params = _rows_sql(rule, table, context)
    return _wrap(rule, f"value is longer than {rule.params} characters",
                 rows, rows_params, f"length({_text(rule, context)}) > ?", [rule.params])


# value space → SQL text expression → comparable expression, NULL where a value does not
# parse; an unzoned dateTime gets a Z (TIMESTAMPTZ would read it in the session's time
# zone, TIMESTAMP drops an offset) — read as UTC, it only compares with an unzoned bound
_PARSE = {
    "number": lambda text: f"TRY_CAST(replace({text}, '_', ' _') AS DOUBLE)",   # the cast alone reads 1_0 as 10
    "date": lambda text: f"TRY_CAST(substr({text}, 1, 10) AS DATE)",
    "dateTime": lambda text: f"TRY_CAST(regexp_replace({text}, '{value_space.UNZONED_END}', '\\1Z') AS TIMESTAMPTZ)",
}


def _range(operator, description):
    """Range builder factory: the values parse in the bound's value space; a value
    that does not (no cast, NaN, another form) fails every range component (SHACL:
    the comparison is not true). A number bound is a float already; any other is
    parsed like the values, after the comparable-form gate the three engines share."""
    def builder(rule, table, context):
        rows, rows_params = _rows_sql(rule, table, context)
        space, bound = value_space.range_bound(rule.params)
        parsed = _PARSE[space]("PV")
        if space == "number":
            condition, params = f"{parsed} {operator} ? OR {parsed} IS NULL OR isnan({parsed})", [bound]
        else:
            condition = (f"NOT regexp_full_match(PV, ?) OR {parsed} IS NULL "
                         f"OR {parsed} {operator} {_PARSE[space]('?')}")
            params = [value_space.comparable(space, bound), bound]
        return _wrap(rule, f"value is {description} {bound}", rows, rows_params,
                     f"PV IS NOT NULL AND ({condition})", params)
    return builder


def _members(rule, context, members):
    """(path kind, the members as the VALUE texts they are on the path) — ``shacl_ir.member_values``."""
    kind = path_kind(rule, context.value_types)
    return kind, member_values(members, kind, context.namespaces, context.undefined_namespace,
                               path_prefix(rule, context.value_prefixes))


def _in(rule, table, context):
    """Each value against the members as the VALUEs they stand for on the path; on a KEY
    the schema lacks, the value's local form (an IRI's local id); the datatype is ignored."""
    rows, rows_params = _rows_sql(rule, table, context)
    kind, allowed = _members(rule, context, rule.params)
    value = (f"CASE WHEN {iri_duckdb.is_iri('PV')} THEN {iri_duckdb.local_value('PV')} ELSE PV END"
             if kind is None else "PV")
    return _wrap(rule, f"value is not one of {sorted(allowed)}",
                 rows, rows_params, f"NOT list_contains(?, {value})", [allowed])


def _has_value(rule, table, context):
    rows, rows_params = _rows_sql(rule, table, context)
    from_sql = (f"SELECT f.ID AS FOCUS FROM ({_focus_sql(rule, table, context)}) f "
                f"WHERE f.ID NOT IN (SELECT FOCUS FROM ({rows}) WHERE PV = ?)")
    return _wrap(rule, has_value_message(rule),
                 from_sql, [rule.target_on, *rows_params, _members(rule, context, [rule.params])[1][0]], "TRUE", [],
                 value_expr=_NULL_VALUE)


def _class(rule, table, context):
    rows, rows_params = _rows_sql(rule, table, context)
    return _wrap(rule, f"referenced object is not of class {rule.params}",
                 rows, rows_params, f"PV NOT IN ({_class_sql()})", [rule.params])


# ── rule-table components: the rules go into _shacl_rules, one query finds the findings of all ──
#
# A rule of these components with a class target and a one-KEY path (``_by_table``) is a row of
# ``_shacl_rules``; one query per component (per datatype for sh:datatype) joins every row of
# the KEYs to its object's types and rules once, instead of one subquery per rule.

_FINDING = "r.KEY, {value} AS VALUE, r.VIOLATION_TYPE, r.MESSAGE, r.SEVERITY, r.SOURCE_SHAPE"


def _by_table(rule):
    """A rule ``_TABLE_COMPONENTS`` runs from ``_shacl_rules``: a class target and one KEY as path.
    The reference components always have that form (``schema_ir.compile_associations``)."""
    return (rule.component in _TABLE_COMPONENTS and rule.target_by == "Type" and rule.path is not None
            and not rule.inverse and not getattr(rule, "via_type", False))


def _rules_rows(table, component):
    """The rows under a ``_shacl_rules`` KEY of *component*, each joined to the rules of its object's classes."""
    return (f"{table} t JOIN _shacl_types f ON f.ID = t.ID "
            f"JOIN _shacl_rules r ON r.KEY = t.KEY AND r.TARGET_ON = f.VALUE AND r.VIOLATION_TYPE = '{component}'")


def _counts(table, context):
    """Each object's count of each ``_shacl_rules`` KEY (``context.count``)."""
    return (f"SELECT ID, KEY, {context.count} AS n FROM (SELECT ID, KEY, VALUE AS PV FROM {table} "
            f"WHERE KEY IN (SELECT KEY FROM _shacl_rules)) GROUP BY ID, KEY")


def _min_count_table(rules, table, context):
    """sh:minCount — an object of the class with fewer rows of the KEY (none counts 0)."""
    return [(f"SELECT f.ID, {_FINDING.format(value=_NULL_VALUE)} FROM _shacl_types f "
             f"JOIN _shacl_rules r ON r.TARGET_ON = f.VALUE AND r.VIOLATION_TYPE = 'sh:minCount' "
             f"LEFT JOIN ({_counts(table, context)}) c ON c.ID = f.ID AND c.KEY = r.KEY "
             f"WHERE COALESCE(c.n, 0) < CAST(r.PARAM AS BIGINT)", [])]


def _max_count_table(rules, table, context):
    """sh:maxCount — an object of the class with more rows of the KEY."""
    return [(f"SELECT c.ID, {_FINDING.format(value=_NULL_VALUE)} FROM ({_counts(table, context)}) c "
             f"JOIN _shacl_types f ON f.ID = c.ID "
             f"JOIN _shacl_rules r ON r.KEY = c.KEY AND r.TARGET_ON = f.VALUE AND r.VIOLATION_TYPE = 'sh:maxCount' "
             f"WHERE c.n > CAST(r.PARAM AS BIGINT)", [])]


def _datatype_table(rules, table, context):
    """sh:datatype — one query per datatype (PARAM), its patterns as parameters; the
    two-level lexical check of ``_datatype``."""
    statements = []
    for datatype in sorted({rule.params for rule in rules}):
        valid_pattern, warn_pattern = value_space.datatype_patterns(datatype, context.lexical)
        warn_sql = "regexp_full_match(t.VALUE, ?)" if warn_pattern else "FALSE"
        statements.append((
            f"SELECT ID, KEY, VALUE, "
            f"CASE WHEN inv THEN 'sh:datatype' ELSE 'triplets:lexicalForm' END AS VIOLATION_TYPE, "
            f"CASE WHEN inv THEN MESSAGE ELSE ? END AS MESSAGE, "
            f"CASE WHEN inv THEN SEVERITY ELSE 'Warning' END AS SEVERITY, SOURCE_SHAPE "
            f"FROM (SELECT t.ID, {_FINDING.format(value='t.VALUE')}, NOT regexp_full_match(t.VALUE, ?) AS inv, "
            f"{warn_sql} AS wrn FROM {_rules_rows(table, 'sh:datatype')} WHERE r.PARAM = ?) WHERE inv OR wrn",
            [f"lexical form is narrower than the declared {datatype} (e.g. integer form for a float)",
             valid_pattern, *([warn_pattern] if warn_pattern else []), datatype]))
    return statements


def _in_table(rules, table, context):
    """sh:in — a value not among the rule's ``_shacl_rule_values``; on a KEY the schema lacks
    (PARAM ``local``) an IRI value is compared as its local form, as ``_in``."""
    value = (f"CASE WHEN r.PARAM = 'local' AND {iri_duckdb.is_iri('t.VALUE')} "
             f"THEN {iri_duckdb.local_value('t.VALUE')} ELSE t.VALUE END")
    return [(f"SELECT t.ID, {_FINDING.format(value='t.VALUE')} FROM {_rules_rows(table, 'sh:in')} "
             f"WHERE t.VALUE IS NOT NULL AND NOT EXISTS "
             f"(SELECT 1 FROM _shacl_rule_values m WHERE m.RULE = r.RULE AND m.VALUE = {value})", [])]


def _node_kind_table(rules, table, context):
    """sh:nodeKind — every value of a KEY whose schema kind violates (PARAM ``always``), else the
    values whose form is not the kind PARAM names, as ``_node_kind``."""
    is_iri = f"(regexp_full_match(t.VALUE, ?) OR t.VALUE IN (SELECT ID FROM {table}))"
    return [(f"SELECT t.ID, {_FINDING.format(value='t.VALUE')} FROM {_rules_rows(table, 'sh:nodeKind')} "
             f"WHERE t.VALUE IS NOT NULL AND (r.PARAM = 'always' OR {is_iri} = (r.PARAM = 'Literal'))",
             [REFERENCE_LIKE.pattern])]


def _references_table(rules, table, context):
    """triplets:range and triplets:missing in one query:

    - triplets:missing — the referenced object has no Type row in the validated data;
    - triplets:range — ANY of the referenced object's types among the classes the rule accepts
      (``_shacl_rule_values``) conforms (issue #100); an object with no Type row is left to
      triplets:missing, one typed with no known class (``_shacl_known_classes``) is not judged."""
    types = f"SELECT ID, VALUE FROM {table} WHERE KEY = '{TYPE_KEY}'"
    return [(f"SELECT t.ID, {_FINDING.format(value='t.VALUE')} FROM {table} t "
             f"JOIN _shacl_rules r ON t.KEY = r.KEY AND r.VIOLATION_TYPE IN ('triplets:missing', 'triplets:range') "
             f"JOIN _shacl_types f ON f.ID = t.ID AND f.VALUE = r.TARGET_ON "
             f"WHERE CASE r.VIOLATION_TYPE "
             f"WHEN 'triplets:missing' THEN NOT EXISTS (SELECT 1 FROM ({types}) x WHERE x.ID = t.VALUE) "
             f"ELSE t.VALUE IN (SELECT x.ID FROM ({types}) x JOIN _shacl_known_classes k ON x.VALUE = k.CLASS) "
             f"AND NOT EXISTS (SELECT 1 FROM ({types}) x JOIN _shacl_rule_values c ON x.VALUE = c.VALUE "
             f"WHERE x.ID = t.VALUE AND c.RULE = r.RULE) END", [])]


def _in_fields(rule, context):
    kind, allowed = _members(rule, context, rule.params)
    return "local" if kind is None else None, f"value is not one of {sorted(allowed)}", allowed


# component → (the rule's (PARAM, default message, values), the queries of its rules); the messages
# and the parameters are those of the per-rule builders
_TABLE_COMPONENTS = {
    "sh:minCount": (lambda rule, context: (str(rule.params), f"{rule.path} occurs fewer than {rule.params} time(s)",
                                           ()), _min_count_table),
    "sh:maxCount": (lambda rule, context: (str(rule.params), f"{rule.path} occurs more than {rule.params} time(s)",
                                           ()), _max_count_table),
    "sh:datatype": (lambda rule, context: (rule.params, f"value is not a valid {rule.params}", ()), _datatype_table),
    "sh:in": (_in_fields, _in_table),
    "sh:nodeKind": (lambda rule, context: (rule.params if value_node_kind(rule, context.value_types) is None else "always",
                                           f"value is not of node kind sh:{rule.params}", ()), _node_kind_table),
    "triplets:range": (lambda rule, context: (None, f"reference target is not one of {rule.params}", rule.params),
                       _references_table),
    "triplets:missing": (lambda rule, context: (None, "referenced object not found in the data", ()),
                         _references_table),
}


def _conforms(rule, context):
    """Whether every value conforms: a datatype that is not checked, the node kind the schema gives the KEY."""
    if rule.component == "sh:nodeKind":
        kind = value_node_kind(rule, context.value_types)
        return kind is not None and (kind == "iri") == (rule.params == "IRI")
    return rule.component == "sh:datatype" and datatype_spec(rule, context.value_types, context.lexical) is None


def _table_statements(connection, rules, table, context):
    """Temp ``_shacl_rules`` (RULE, KEY, TARGET_ON, VIOLATION_TYPE: the component, PARAM, and the
    finding columns), ``_shacl_rule_values`` (RULE, VALUE: the classes a triplets:range rule
    accepts, the members of a sh:in) and ``_shacl_known_classes`` (CLASS: ``known_classes``)
    of *rules*, and the statements that find their findings."""
    rules = [rule for rule in rules if not _conforms(rule, context)]
    rows, values = [], []
    for number, rule in enumerate(rules):
        param, message, members = _TABLE_COMPONENTS[rule.component][0](rule, context)
        rows.append((number, rule.path, rule.target_on, rule.component, param, rule.message or message,
                     rule.severity, rule.shape_id))
        values.extend((number, value) for value in members)
    tables = {   # name → (columns, rows); the schema is explicit because an empty frame types no column
        "_shacl_rules": (("RULE", "KEY", "TARGET_ON", "VIOLATION_TYPE", "PARAM", "MESSAGE", "SEVERITY",
                          "SOURCE_SHAPE"), rows),
        "_shacl_rule_values": (("RULE", "VALUE"), values),
        "_shacl_known_classes": (("CLASS",), [(name,) for name in context.known_classes]),
    }
    for name, (columns, rows) in tables.items():
        types = ", ".join(f"{column} {'INTEGER' if column == 'RULE' else 'VARCHAR'}" for column in columns)
        connection.execute(f"CREATE OR REPLACE TEMP TABLE {name} ({types})")
        if rows:
            connection.register("_shacl_rows", pandas.DataFrame(rows, columns=list(columns), dtype=object))
            connection.execute(f"INSERT INTO {name} SELECT * FROM _shacl_rows")
            connection.unregister("_shacl_rows")
    queries = {}   # one entry per query function: the two reference components share theirs
    for rule in rules:
        queries.setdefault(_TABLE_COMPONENTS[rule.component][1], []).append(rule)
    return [statement for query, its_rules in queries.items() for statement in query(its_rules, table, context)]


def _node_kind(rule, table, context):
    rows, rows_params = _rows_sql(rule, table, context)
    if _conforms(rule, context):
        return None
    if value_node_kind(rule, context.value_types) is not None:   # schema decides for the whole path
        condition, condition_params = "TRUE", []         # every value violates
    else:                                                # value-form heuristic
        is_iri = f"(regexp_full_match(PV, ?) OR PV IN (SELECT DISTINCT ID FROM {table}))"
        condition = f"NOT {is_iri}" if rule.params == "IRI" else is_iri
        condition_params = [REFERENCE_LIKE.pattern]
    return _wrap(rule, f"value is not of node kind sh:{rule.params}",
                 rows, rows_params, condition, condition_params)


def _pair_sql(rule, table, context, other_path):
    """Both paths' values per focus node, for the pair constraints."""
    left, left_params = _rows_sql(rule, table, context)
    right = (f"SELECT ID AS FOCUS, VALUE AS OTHER FROM {table} "
             f"WHERE KEY = ? AND VALUE IS NOT NULL AND ID IN ({_focus_sql(rule, table, context)})")
    return left, left_params, right, [other_path, rule.target_on]


def _equals(rule, table, context):
    """sh:equals is set equality per focus node: a value present at only one
    of the two properties is a violation; matching multi-valued sets conform."""
    left, left_params, right, right_params = _pair_sql(rule, table, context, rule.params)
    from_sql = (f"SELECT a.FOCUS AS FOCUS, a.PV AS PV FROM ({left}) a "
                f"ANTI JOIN ({right}) b ON a.FOCUS = b.FOCUS AND a.PV = b.OTHER "
                f"UNION ALL "
                f"SELECT b.FOCUS AS FOCUS, b.OTHER AS PV FROM ({right}) b "
                f"ANTI JOIN ({left}) a ON a.FOCUS = b.FOCUS AND a.PV = b.OTHER")
    return _wrap(rule, f"{rule.path} does not equal {rule.params}",
                 from_sql, [*left_params, *right_params, *right_params, *left_params], "TRUE", [])


def _disjoint(rule, table, context):
    left, left_params, right, right_params = _pair_sql(rule, table, context, rule.params)
    from_sql = (f"SELECT a.FOCUS AS FOCUS, a.PV AS PV FROM ({left}) a "
                f"JOIN ({right}) b ON a.FOCUS = b.FOCUS WHERE a.PV = b.OTHER")
    return _wrap(rule, f"{rule.path} shares a value with {rule.params}",
                 from_sql, [*left_params, *right_params], "TRUE", [])


def _typed_pair_holds(space, operator):
    """(SQL, params) of the comparison of a date or dateTime pair: both values in a comparable
    form and, for a dateTime, zoned alike (NULL where a value does not parse); never for
    operands in different spaces (*space* None)."""
    if space is None:
        return "FALSE", []
    form, zone = value_space.pair_forms(space)
    holds = (f"regexp_full_match(a.PV, ?) AND regexp_full_match(b.OTHER, ?) "
             f"AND {_PARSE[space]('a.PV')} {operator} {_PARSE[space]('b.OTHER')}")
    if zone:
        return f"{holds} AND regexp_matches(a.PV, ?) = regexp_matches(b.OTHER, ?)", [form, form, zone, zone]
    return holds, [form, form]


def _pair_compare(operator, description):
    """sh:lessThan(-OrEquals): violation when the comparison does not hold in the pair's
    value space (``value_space.pair_space``; null comparisons count as failed, like pandas)."""
    def builder(rule, table, context):
        other, space = value_space.pair_space(rule, context.entries, context.prefixes)
        left, left_params, right, right_params = _pair_sql(rule, table, context, other)
        one, two = _PARSE["number"]("a.PV"), _PARSE["number"]("b.OTHER")   # NaN sorts above every number in duckdb
        holds, holds_params = ((f"{one} {operator} {two} AND NOT isnan({one}) AND NOT isnan({two})", [])
                               if space == "number" else _typed_pair_holds(space, operator))
        from_sql = (f"SELECT a.FOCUS AS FOCUS, a.PV AS PV FROM ({left}) a "
                    f"JOIN ({right}) b ON a.FOCUS = b.FOCUS "
                    f"WHERE NOT COALESCE({holds}, FALSE)")
        return _wrap(rule, f"{rule.path} is not {description} {other}",
                     from_sql, [*left_params, *right_params, *holds_params], "TRUE", [])
    return builder


def _closed(rule, table, context):
    allowed = list(set(rule.params) | {TYPE_KEY})
    sql = (f"SELECT ID, KEY, VALUE, ? AS VIOLATION_TYPE, ? AS MESSAGE, ? AS SEVERITY, ? AS SOURCE_SHAPE "
           f"FROM {table} WHERE ID IN ({_focus_sql(rule, table, context)}) AND NOT list_contains(?, KEY)")
    params = [rule.component, rule.message or "property is not allowed on a closed shape",
              rule.severity, rule.shape_id, rule.target_on, allowed]
    return sql, params


# component → SQL builder (FALLBACK_COMPONENTS run via shacl_pandas)
SQL_BUILDERS = {
    "sh:minCount": _min_count,
    "sh:maxCount": _max_count,
    "sh:datatype": _datatype,
    "sh:pattern": _pattern,
    "sh:minLength": _min_length,
    "sh:maxLength": _max_length,
    "sh:minInclusive": _range("<", "less than the minimum"),
    "sh:maxInclusive": _range(">", "greater than the maximum"),
    "sh:minExclusive": _range("<=", "not greater than the exclusive minimum"),
    "sh:maxExclusive": _range(">=", "not less than the exclusive maximum"),
    "sh:in": _in,
    "sh:hasValue": _has_value,
    "sh:class": _class,
    "triplets:range": None,     # every reference rule runs from _shacl_rules (_TABLE_COMPONENTS)
    "triplets:missing": None,
    "sh:nodeKind": _node_kind,
    "sh:equals": _equals,
    "sh:disjoint": _disjoint,
    "sh:lessThan": _pair_compare("<", "less than"),
    "sh:lessThanOrEquals": _pair_compare("<=", "less than or equal to"),
    "sh:closed": _closed,
}


class _Context:
    """Schema-driven term-kind decisions, the schema entries and prefixes the pair
    operands' types resolve from, and the lexical flag (shared with the other
    vectorized engines)."""

    def __init__(self, rdf_map, lexical=True, undefined_namespace=CIM_NS, count_elements=False,
                 known_classes=frozenset()):
        self.rdf_map = rdf_map
        self.known_classes = sorted(known_classes)   # triplets:range: the classes the run defines
        self.lexical = lexical       # sh:datatype also reports triplets:lexicalForm
        # cardinality: every element (XSD), else distinct value nodes; a null VALUE is none
        self.count = "COUNT(PV)" if count_elements else "COUNT(DISTINCT PV)"
        self.value_types = value_types(rdf_map)   # sh:nodeKind: schema-driven IRI/literal decision
        self.value_prefixes = value_prefixes(rdf_map)   # an enumeration's own value namespace
        self.entries = dict(rdf_map_entries(rdf_map))   # sh:lessThan*: the operands' schema types
        self.prefixes = prefixes(rdf_map)
        self.namespaces = namespaces(rdf_map)     # sh:targetNode on a class / enum value: its local name
        self.undefined_namespace = undefined_namespace


def _metadata_sql(table, scoped):
    """The IDs of the objects the parsers added, among the *scoped* rows — the rule of
    ``_header.parser_metadata_ids``: a METADATA_TYPES object no row references, a
    ``Distribution`` only with a ``label`` and no KEY outside DISTRIBUTION_KEYS."""
    quoted = lambda names: ", ".join(f"'{name}'" for name in names)   # noqa: E731
    rows = f"(SELECT * FROM {table} WHERE {scoped})"
    return (f"SELECT DISTINCT t.ID FROM {rows} t WHERE t.KEY = '{TYPE_KEY}' AND t.VALUE IN ({quoted(METADATA_TYPES)}) "
            f"AND NOT EXISTS (SELECT 1 FROM {rows} r WHERE r.VALUE = t.ID) "
            f"AND (t.VALUE <> 'Distribution' OR (EXISTS (SELECT 1 FROM {rows} l WHERE l.ID = t.ID AND l.KEY = 'label') "
            f"AND NOT EXISTS (SELECT 1 FROM {rows} k WHERE k.ID = t.ID AND k.KEY NOT IN ({quoted(DISTRIBUTION_KEYS)}))))")


def _create_types_table(connection, table, ancestors):
    """Temp ``_shacl_types`` (ID, VALUE): each object's Type rows, and its ancestor
    classes from *ancestors* ``(Type, ancestor)`` pairs. A native table: a registered
    pandas frame scanned by thousands of subqueries is several times slower."""
    types = f"SELECT ID, VALUE FROM {table} WHERE KEY = '{TYPE_KEY}'"
    if ancestors:
        connection.register("_shacl_type_ancestors", pandas.DataFrame(ancestors, columns=["VALUE", "ANCESTOR"]))
        types = (f"WITH types AS ({types}) SELECT ID, VALUE FROM types UNION ALL "
                 f"SELECT types.ID, pairs.ANCESTOR FROM types JOIN _shacl_type_ancestors pairs USING (VALUE)")
    connection.execute(f"CREATE OR REPLACE TEMP TABLE _shacl_types AS SELECT DISTINCT ID, VALUE FROM ({types})")
    if ancestors:
        connection.unregister("_shacl_type_ancestors")


_TEXT_COMPONENTS = {"sh:pattern", "sh:minLength", "sh:maxLength"}


def _create_names_table(connection, table, rules, context):
    """Temp ``_shacl_names`` (KEY, VALUE, IRI): the class and enumeration VALUEs the
    *rules* meet as focus nodes — a ``sh:targetObjectsOf`` KEY, an inverse path —
    with the IRI each stands for (``iri.absolute_name``)."""
    keys = sorted({key for rule in rules for key in ((rule.target_on,) if rule.target_by == "VALUE" else ())
                   + ((rule.path,) if rule.inverse else ()) if holds_names(key, context.value_types)}
                  | {name_key(rule) for rule in rules if rule.component in _TEXT_COMPONENTS
                     and value_text(rule, context.value_types, context.value_prefixes) in ((CLASS, None), (ENUM, None))})
    connection.execute("CREATE OR REPLACE TEMP TABLE _shacl_names (KEY VARCHAR, VALUE VARCHAR, IRI VARCHAR)")
    if not keys:
        return
    names = connection.execute(f"SELECT DISTINCT KEY, VALUE FROM {table} WHERE VALUE IS NOT NULL "
                               f"AND KEY IN ({', '.join('?' for _ in keys)})", keys).df().astype(object)
    values = names["VALUE"].astype(str)
    names["IRI"] = iri_pandas.absolute_name(values, context.namespaces, context.undefined_namespace)
    for key in {key for key in keys if context.value_prefixes.get(key)}:   # iri.value_prefixes: namespace + value
        own = names["KEY"] == key
        names.loc[own, "IRI"] = iri_pandas.absolute_name(values[own], undefined_namespace=context.value_prefixes[key])
    connection.register("_shacl_name_rows", names)
    connection.execute("INSERT INTO _shacl_names SELECT KEY, VALUE, IRI FROM _shacl_name_rows")
    connection.unregister("_shacl_name_rows")


def _create_targets_table(connection, targets):
    """Temp ``_shacl_targets`` (QUERY, ID): the focus IDs per SPARQL target query.
    A native table, like ``_shacl_types``; the schema is explicit because an
    empty frame types no column."""
    pairs = pandas.DataFrame([(query, focus) for query, ids in targets.items() for focus in ids],
                             columns=["QUERY", "ID"], dtype=object)
    connection.execute("CREATE OR REPLACE TEMP TABLE _shacl_targets (QUERY VARCHAR, ID VARCHAR)")
    connection.register("_shacl_target_pairs", pairs)
    connection.execute("INSERT INTO _shacl_targets SELECT QUERY, ID FROM _shacl_target_pairs")
    connection.unregister("_shacl_target_pairs")


def _own_regex_error(regex):
    import duckdb
    with duckdb.connect() as connection:
        return regex_error(connection.execute, "SELECT regexp_matches('', ?)", [regex])


def pattern_error(regex, nested=False, flags=""):
    """Why neither duckdb nor the pandas fallback, which runs every *nested* pattern, can run
    the sh:pattern text *regex*, or None."""
    return shacl_pandas.pattern_error(regex) if nested or _own_regex_error(regex) else None


def validate(data, compiled, rdf_map=None, data_scope=None, components=None, max_workers=None,
             table=None, schema=None, table_name=None, undefined_namespace=CIM_NS, ancestors=None, lexical=True,
             abort_on_first=False, **kwargs):
    """Validate triplet data against the compiled constraint table (DuckDB SQL).

    Parameters mirror shacl_pandas.validate (*abort_on_first*: a Violation from
    the SQL pass skips the pandas-delegated components), plus:

    table / schema / table_name
        Triplets relation when *data* is a DuckDB connection (defaults from
        the connection, else ``triplets``).
    """
    connection, table = _connection(data, table=table, schema=schema, table_name=table_name)
    try:
        return _validate(connection, table, compiled, rdf_map, data_scope, components, max_workers,
                         undefined_namespace, ancestors, lexical, abort_on_first, **kwargs)
    finally:   # nothing of the run stays on the caller's connection, also when a statement raised
        connection.execute("DROP VIEW IF EXISTS _shacl_scoped")
        for name in ("_shacl_types", "_shacl_targets", "_shacl_names", "_shacl_metadata", "_shacl_rules",
                     "_shacl_rule_values", "_shacl_known_classes"):
            connection.execute(f"DROP TABLE IF EXISTS {name}")


def _validate(connection, table, compiled, rdf_map, data_scope, components, max_workers, undefined_namespace,
              ancestors, lexical, abort_on_first, **kwargs):
    """The run of ``validate`` on *connection*; its temp objects are dropped by the caller."""
    # the validated rows: the scoped instances, without the objects the parsers add to every file and
    # rows without an ID (no triple): the null in _shacl_metadata. A separate ID IS NOT NULL makes the queries slower
    scoped = "TRUE" if data_scope is None else instances_sql(data_scope)
    connection.execute(f"CREATE OR REPLACE TEMP TABLE _shacl_metadata AS {_metadata_sql(table, scoped)} UNION ALL SELECT NULL")
    connection.execute(f"CREATE OR REPLACE TEMP VIEW _shacl_scoped AS SELECT * FROM {table} t WHERE {scoped} "
                       f"AND NOT EXISTS (SELECT 1 FROM _shacl_metadata m WHERE m.ID IS NOT DISTINCT FROM t.ID)")
    table = '"_shacl_scoped"'

    if "duckdb" not in compiled.plans:   # setdefault would re-split on every call
        compiled.plans["duckdb"] = split_rules(compiled.ir, SQL_BUILDERS, FALLBACK_COMPONENTS, "duckdb", _own_regex_error)
    vectorized, fallback, _ = compiled.plans["duckdb"]
    if components is not None:
        vectorized = [rule for rule in vectorized if rule.component in components]
        fallback = [rule for rule in fallback if rule.component in components]

    _create_types_table(connection, table, ancestor_pairs(ancestors))
    # SPARQL targets and the pandas fallback both read the (scoped) table as a frame
    sparql_rules = [rule for rule in vectorized if rule.target_by == "SPARQL"]   # fallback resolves its own
    frame = connection.execute(f"SELECT * FROM {table}").df() if sparql_rules or fallback else None
    notes = pandas.DataFrame(columns=VIOLATION_COLUMNS)
    if sparql_rules:
        targets, notes = shacl_pandas.sparql_targets(frame, sparql_rules, rdf_map=rdf_map,
                                                     undefined_namespace=undefined_namespace)
        _create_targets_table(connection, targets)
    context = _Context(rdf_map, lexical, undefined_namespace, compiled.count_elements, compiled.known_classes)
    _create_names_table(connection, table, vectorized, context)
    # the rules of a class and one KEY run from _shacl_rules, a few queries for all; every other rule
    # as its own SELECT
    built = [statement for rule in vectorized if not _by_table(rule)
             if (statement := SQL_BUILDERS[rule.component](rule, table, context)) is not None]
    if by_table := [rule for rule in vectorized if _by_table(rule)]:
        built.extend(_table_statements(connection, by_table, table, context))

    # every builder emits the same 7-column shape, so constraints batch into
    # UNION ALL statements — round-trip/planner overhead per rule was the
    # dominant in-memory cost (~4,700 statements on the real profiles)
    frames = []
    for start in range(0, len(built), _BATCH_SIZE):
        batch = built[start:start + _BATCH_SIZE]
        sql = " UNION ALL ".join(f"({statement})" for statement, _ in batch)
        params = [parameter for _, parameters in batch for parameter in parameters]
        result = connection.execute(sql, params).df()
        if len(result):
            frames.append(result)

    violations = (pandas.concat(frames, ignore_index=True) if frames
                  else pandas.DataFrame(columns=VIOLATION_COLUMNS))
    violations = violations.astype(object).where(violations.notna(), None)
    violations = pandas.concat([violations, notes], ignore_index=True)

    if fallback and not (abort_on_first and has_violation(violations)):
        # nested/query components run on the materialized (already scoped) table —
        # a handful of rows even in real profiles, and sh:sparql needs rdflib anyway
        rules = replace(compiled, ir=compiled.ir.loc[[rule.Index for rule in fallback]])
        supplement = shacl_pandas.validate(frame, rules, rdf_map=rdf_map,
                                           max_workers=max_workers, undefined_namespace=undefined_namespace,
                                           ancestors=ancestors, lexical=lexical, abort_on_first=abort_on_first,
                                           **kwargs)
        violations = pandas.concat([violations, supplement], ignore_index=True)
    return violations


def _connection(data, table=None, schema=None, table_name=None):
    """DuckDB connection holding the triplets table; other flavors are registered."""
    import duckdb
    from ..tools.duckdb_engine import _resolve_table

    if flavor(data) == "duckdb":
        return data, _resolve_table(data, table=table, schema=schema, table_name=table_name)
    connection = duckdb.connect()
    bare = table if table is not None else (table_name if table_name is not None else "triplets")
    connection.register(bare, data)  # pandas / polars / arrow — zero-copy via Arrow
    return connection, _resolve_table(connection, table=bare)
