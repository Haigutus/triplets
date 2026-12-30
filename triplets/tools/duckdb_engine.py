"""DuckDB SQL-based implementation of triplet tools.

Functions are monkey-patched onto duckdb.DuckDBPyConnection.
The ``*_tableview`` helpers create a named SQL view and return a relation over it
(named/re-queryable, still lazy); other query/reference helpers return a
DuckDBPyRelation; types_dict and get_namespace_map return python values;
triplets_to_tableviews returns a dict.

The connection holds the dataset in one table (default ``triplets``; per-
connection ``table``/``schema`` from ``duckdb.connect`` / ``set_triplets_table``).
Mutating helpers run in-place DML (UPDATE/DELETE/INSERT — no full-table
rewrites, extra user columns survive) and return the connection for chaining.

Per-connection defaults live in a WeakKeyDictionary (DuckDBPyConnection has no
``__dict__``) and, once explicitly configured, in a tiny ``main."_triplets_config"``
key/value table inside the database itself — so a persisted file remembers its
table/schema across reopen, and cursors/duplicates resolve the same config.
A bare ``duckdb.connect()`` never writes anything (keeps :memory: clean);
read-only connections update the in-process config only. Resolution order:
call kwargs → in-process config → DB-stored config → package defaults; SQL
always uses double-quoted identifiers. ATTACHed extra catalogs are out of
scope — the config lives in the default catalog.
"""
import logging

from weakref import WeakKeyDictionary

from ._diff_report import print_diff
from ._shared import any_pattern, as_list, types_containing, warn_not_in_data

logger = logging.getLogger(__name__)

_DEFAULT_TABLE = "triplets"
_DEFAULT_SCHEMA = None
_UNSET = object()              # "caller passed nothing" (None is a real schema value)
_config = WeakKeyDictionary()  # connection → (schema, table)

_CONFIG_TABLE = 'main."_triplets_config"'


def _quote(name):
    """Quote a DuckDB identifier (double quotes; escape by doubling)."""
    return '"' + str(name).replace('"', '""') + '"'


def _sql_name(schema, table):
    if schema is None:
        return _quote(table)
    return f"{_quote(schema)}.{_quote(table)}"


def _is_read_only(connection):
    rows = connection.execute(
        "SELECT value FROM duckdb_settings() WHERE name = 'access_mode'").fetchall()
    return bool(rows) and str(rows[0][0]).lower() == "read_only"


def _load_config(connection):
    """(schema, table) stored in the database, or None when never configured."""
    exists = connection.execute(
        "SELECT 1 FROM duckdb_tables() "
        "WHERE schema_name = 'main' AND table_name = '_triplets_config'").fetchall()
    if not exists:
        return None
    stored = dict(connection.execute(f"SELECT key, value FROM {_CONFIG_TABLE}").fetchall())
    return stored.get("schema"), stored.get("table", _DEFAULT_TABLE)


def _store_config(connection, schema, table):
    connection.execute(f'CREATE TABLE IF NOT EXISTS {_CONFIG_TABLE} '
                       f'("key" VARCHAR PRIMARY KEY, "value" VARCHAR)')
    connection.execute(f"INSERT OR REPLACE INTO {_CONFIG_TABLE} "
                       f"VALUES ('table', ?), ('schema', ?)", [table, schema])


def _get_table(connection):
    """``(schema, table)`` for *connection*: in-process config → DB-stored →
    package defaults. The DB probe runs once per connection (cached)."""
    if connection in _config:
        return _config[connection]
    resolved = _load_config(connection) or (_DEFAULT_SCHEMA, _DEFAULT_TABLE)
    _config[connection] = resolved
    return resolved


def _set_table(connection, table=_DEFAULT_TABLE, schema=_DEFAULT_SCHEMA, persist=False):
    _config[connection] = (schema, table)
    if persist and not _is_read_only(connection):
        _store_config(connection, schema, table)


def _table_parts(connection, table=None, schema=None, table_name=None):
    """``(schema, table)`` for one call: call kwargs → connection → package
    defaults. ``table_name`` is the same as ``table``."""
    cfg_schema, cfg_table = _get_table(connection)
    if table is None:
        table = table_name if table_name is not None else cfg_table
    if schema is None:
        schema = cfg_schema
    return schema, table


def _resolve_table(connection, table=None, schema=None, table_name=None):
    """Quoted SQL table ref: call kwargs → connection → package defaults."""
    return _sql_name(*_table_parts(connection, table=table, schema=schema, table_name=table_name))


def _ord_expr(connection, schema, table):
    """Load-order expression for first-value picks: ``rowid`` on base tables,
    ``row_number() OVER ()`` when the target has none (a VIEW or a registered
    frame) — order then follows scan order, so only tie-breaks among duplicate
    (ID, KEY) rows are affected."""
    rows = connection.execute(
        "SELECT 1 FROM duckdb_tables() "
        "WHERE table_name = ? AND schema_name = COALESCE(?, current_schema())",
        [table, schema]).fetchall()
    if rows:
        return "rowid"
    logger.debug("%s has no rowid (view/registered frame) — using row_number()", table)
    return "row_number() OVER ()"


def _set_triplets_table(connection, table=_DEFAULT_TABLE, schema=_DEFAULT_SCHEMA):
    """Set this connection's default triplets table/schema (persisted in the
    database for file-backed connections). Returns the connection."""
    _set_table(connection, table=table, schema=schema, persist=True)
    return connection


def _install_connect(duckdb_module):
    """Wrap ``duckdb.connect`` so it accepts ``table=`` / ``schema=``."""
    original = duckdb_module.connect

    def connect(*args, table=_UNSET, schema=_UNSET, **kwargs):
        connection = original(*args, **kwargs)
        if table is not _UNSET or schema is not _UNSET:
            _set_table(connection,
                       table=table if table is not _UNSET else _DEFAULT_TABLE,
                       schema=schema if schema is not _UNSET else _DEFAULT_SCHEMA,
                       persist=True)
        return connection

    duckdb_module.connect = connect
    return connect


def _lit(value):
    """SQL literal: NULL for None, single-quoted with quotes escaped otherwise."""
    if value is None:
        return "NULL"
    return "'" + str(value).replace("'", "''") + "'"


def _in_list(values):
    """Comma-separated SQL literal list from an iterable of values; NULL when
    empty, so ``IN (...)`` matches nothing instead of failing."""
    return ", ".join(_lit(v) for v in values) or "NULL"


def _materialize(self, data, name):
    """Copy an external triplet dataset (pandas DataFrame / relation) into a temp
    table so later SQL is independent of the python object's lifetime."""
    self.register(f"_reg_{name}", data)
    self.execute(f"CREATE OR REPLACE TEMP TABLE {name} AS SELECT * FROM _reg_{name}")
    self.unregister(f"_reg_{name}")


def _create_view(self, view_name, query, schema=None):
    """Create (or replace) a named SQL view and return a relation over it.

    The view is named and re-queryable (SELECT * FROM "<view_name>") and stays
    lazy — it reflects later changes to the underlying triplets table. It is
    created next to the data: in *schema* when given, else the default schema.
    Default view names come from the data (type/key names), so they can collide
    with user objects — pass ``view_name=`` to control the name.
    """
    ref = _sql_name(schema, view_name)
    self.execute(f"CREATE OR REPLACE VIEW {ref} AS {query}")
    return self.sql(f"SELECT * FROM {ref}")


def _check_string_to_number(string_to_number):
    if string_to_number:
        raise ValueError("string_to_number=True is not implemented for the duckdb engine "
                         "(tableview columns are VARCHAR); pass string_to_number=False")


def _pivot_view(self, view_name, id_predicate, table_name, ord_expr, schema=None,
                multivalue=False, sort=True):
    """Create a named view pivoting the triplets of the IDs selected by
    id_predicate (a subquery or literal list usable inside ``ID IN (...)``).

    PIVOT inside a view needs explicit columns, so the distinct KEYs are resolved
    up front: the column set is fixed at creation time, while the values stay lazy.
    With ``multivalue=True`` a key holding several values renders the literal
    ``['a', 'b']`` text (single values stay bare) — the same string encoding the
    pandas/polars engines produce. With *sort* the rows are ordered by ID.
    """
    order = " ORDER BY ID" if sort else ""
    keys = [row[0] for row in self.execute(
        f"SELECT KEY FROM (SELECT KEY, {ord_expr} AS _view_ord FROM {table_name} WHERE ID IN ({id_predicate})) "
        "GROUP BY KEY ORDER BY min(_view_ord)").fetchall()]
    if not keys:
        return _create_view(self, view_name,
                            f"SELECT ID FROM {table_name} WHERE ID IN ({id_predicate}){order}", schema)
    in_list = ", ".join(_lit(k) for k in keys)
    if multivalue:
        # element order = load order (matches pandas/polars maintain_order)
        value = ("CASE WHEN count(*) = 1 THEN any_value(VALUE) "
                 "ELSE '[''' || string_agg(VALUE, ''', ''' ORDER BY _view_ord) || ''']' END")
    else:
        # Multi-valued keys take the load-order-first value so the single-value
        # pick matches pandas/polars and the view is deterministic.
        value = "arg_min(VALUE, _view_ord)"
    # ord_expr is computed in a subquery: a window (row_number fallback) can't
    # sit inside the aggregate directly.
    return _create_view(self, view_name, f"""
        WITH s AS (SELECT ID, KEY, VALUE, {ord_expr} AS _view_ord FROM {table_name}),
             d AS (SELECT ID, KEY, {value} AS VALUE FROM s
                   WHERE ID IN ({id_predicate}) GROUP BY ID, KEY)
        SELECT * FROM (PIVOT d ON KEY IN ({in_list}) USING FIRST(VALUE) GROUP BY ID){order}
    """, schema)


def types_dict(self, contains=None, case_insensitive=True, table=None, schema=None, table_name=None):
    """Return dict of {type_name: count}.

    With ``contains``, keep only types whose name contains that substring
    (case-insensitive unless ``case_insensitive=False``).
    """
    table_name = _resolve_table(self, table=table, schema=schema, table_name=table_name)
    rows = self.execute(f"""
        SELECT VALUE, COUNT(DISTINCT ID) as count
        FROM {table_name}
        WHERE KEY = 'Type'
        GROUP BY VALUE
        ORDER BY count DESC, VALUE
    """).fetchall()
    types_dictionary = dict(rows)

    return types_containing(types_dictionary, contains, case_insensitive)


def type_tableview(self, type_name, table=None, schema=None, table_name=None, view_name=None,
                   string_to_number=False, multivalue=False, *, sort=True):
    """Create a named SQL view pivoting all objects of a type; return a relation
    over it. *type_name* is a string or a sequence of strings (a plain string is
    a one-item list). The view defaults to the type name, or ``FullModel/Dataset``
    style join for several types (override with view_name). multivalue=True renders
    multi-valued keys as the literal ['a', 'b'] text (pandas/polars encoding);
    string_to_number is accepted for signature parity but not implemented.
    ``sort=False`` leaves the view's rows in no fixed order (no ORDER BY ID)."""
    _check_string_to_number(string_to_number)
    types = as_list(type_name)
    sch, tbl = _table_parts(self, table=table, schema=schema, table_name=table_name)
    ref = _sql_name(sch, tbl)
    ids = f"SELECT DISTINCT ID FROM {ref} WHERE KEY = 'Type' AND VALUE IN ({_in_list(types)})"
    return _pivot_view(self, view_name or "/".join(types), ids, ref, _ord_expr(self, sch, tbl), sch,
                       multivalue=multivalue, sort=sort)


def _matches(column, value, regex):
    """SQL condition: *column* has (regex: matches) one of the value(s)."""
    values = as_list(value)
    return f"regexp_matches({column}, {_lit(any_pattern(values))})" if regex and values else f"{column} IN ({_in_list(values)})"


def filter_triplets(self, ID=None, KEY=None, VALUE=None, INSTANCE_ID=None,
                    regex=False, table=None, schema=None, table_name=None):
    """Filter triplets by any combination of columns. Returns DuckDBPyRelation (lazy).

    A list value keeps rows matching any of its values; with regex=True the
    value(s) are regex patterns matched anywhere in the value, like pandas
    str.contains.
    """
    table_name = _resolve_table(self, table=table, schema=schema, table_name=table_name)
    conditions = []
    for col, val in [("ID", ID), ("KEY", KEY), ("VALUE", VALUE), ("INSTANCE_ID", INSTANCE_ID)]:
        if val is None:
            continue
        conditions.append(_matches(col, val, regex))
    where = " AND ".join(conditions) if conditions else "TRUE"
    return self.sql(f"SELECT * FROM {table_name} WHERE {where}")


def filter_triplets_by_type(self, type_name, type_key="Type", table=None, schema=None, table_name=None):
    """Filter to only objects of a specific type (str or list-like of str). Returns DuckDBPyRelation (lazy)."""
    table_name = _resolve_table(self, table=table, schema=schema, table_name=table_name)
    type_names = as_list(type_name)
    return self.sql(f"""
        SELECT d.* FROM {table_name} d
        WHERE d.ID IN (
            SELECT ID FROM {table_name}
            WHERE KEY = {_lit(type_key)} AND VALUE IN ({_in_list(type_names)})
        )
    """)


def filter_triplets_by_value(self, VALUE, detailed=False, type_key="Type",
                             regex=False, table=None, schema=None, table_name=None):
    """Filter to objects that have any triplet matching VALUE. Returns DuckDBPyRelation.

    Selects every object (ID) with at least one triplet whose VALUE matches
    `VALUE` (with regex=True, a regex pattern matched anywhere in the value,
    like pandas str.contains). With detailed=True, returns all their triplets;
    otherwise the matching rows plus each matched object's `type_key` row, type
    row first within each ID.
    """
    table_name = _resolve_table(self, table=table, schema=schema, table_name=table_name)
    match = _matches("VALUE", VALUE, regex)
    probe_ids = f"SELECT DISTINCT ID FROM {table_name} WHERE {match}"
    if detailed:
        return self.sql(f"SELECT * FROM {table_name} WHERE ID IN ({probe_ids})")
    return self.sql(f"""
        SELECT * FROM (
            SELECT * FROM {table_name} WHERE {match}
            UNION
            SELECT * FROM {table_name} WHERE ID IN ({probe_ids}) AND KEY = {_lit(type_key)}
        )
        ORDER BY ID, (KEY = {_lit(type_key)}) DESC
    """)


def _refs_to_sql(reference, levels, table_name, ord_expr="rowid"):
    """SQL for references_to: object (level 0) + multi-level referrers, with
    level/ID_TO/ID_FROM once per reference — matches the pandas engine. `nodes`
    keeps each object once, at the lowest level it is reached (USING KEY, anti-joined
    on the recurring table), so a cycle ends the recursion; `refs` then takes every
    reference of a node below `levels` once."""
    return f"""
        WITH RECURSIVE nodes(node, lvl) USING KEY (node) AS (
            SELECT {_lit(reference)}, 0
            UNION
            SELECT DISTINCT t.ID, n.lvl + 1
            FROM {table_name} t JOIN nodes n ON t.VALUE = n.node
            WHERE n.lvl < {int(levels)} AND t.ID NOT IN (SELECT node FROM recurring.nodes)
        ),
        refs(node, lvl, id_to, id_from) AS (
            SELECT {_lit(reference)}, 0, CAST(NULL AS VARCHAR), CAST(NULL AS VARCHAR)
            UNION ALL
            SELECT DISTINCT t.ID, n.lvl + 1, t.VALUE, t.ID
            FROM {table_name} t JOIN nodes n ON t.VALUE = n.node
            WHERE n.lvl < {int(levels)}
        )
        SELECT t.ID, t.KEY, t.VALUE, t.INSTANCE_ID, r.lvl AS level,
               r.id_to AS ID_TO, r.id_from AS ID_FROM, t._ord
        FROM refs r
        JOIN (SELECT ID, KEY, VALUE, INSTANCE_ID, {ord_expr} AS _ord FROM {table_name}) t
        ON t.ID = r.node
    """


def _refs_from_sql(reference, levels, table_name, ord_expr="rowid"):
    """SQL for references_from: object (level 0) + multi-level referenced objects,
    once per reference; `nodes` and `refs` as in _refs_to_sql."""
    return f"""
        WITH RECURSIVE nodes(node, lvl) USING KEY (node) AS (
            SELECT {_lit(reference)}, 0
            UNION
            SELECT DISTINCT t.VALUE, n.lvl + 1
            FROM {table_name} t JOIN nodes n ON t.ID = n.node
            WHERE n.lvl < {int(levels)} AND t.VALUE IN (SELECT ID FROM {table_name})
              AND t.VALUE NOT IN (SELECT node FROM recurring.nodes)
        ),
        refs(node, lvl, id_to, id_from) AS (
            SELECT {_lit(reference)}, 0, CAST(NULL AS VARCHAR), CAST(NULL AS VARCHAR)
            UNION ALL
            SELECT DISTINCT t.VALUE, n.lvl + 1, t.VALUE, t.ID
            FROM {table_name} t JOIN nodes n ON t.ID = n.node
            WHERE n.lvl < {int(levels)}
        )
        SELECT t.ID, t.KEY, t.VALUE, t.INSTANCE_ID, r.lvl AS level,
               r.id_to AS ID_TO, r.id_from AS ID_FROM, t._ord
        FROM refs r
        JOIN (SELECT ID, KEY, VALUE, INSTANCE_ID, {ord_expr} AS _ord FROM {table_name}) t
        ON t.ID = r.node
    """


def _references_sql(reference, levels, table_name, keep_ord=False, ord_expr="rowid"):
    """references_from + references_to, deduped on (ID,KEY,VALUE,INSTANCE_ID)
    keeping the FROM side, then the lowest level first — matches pandas
    concat+drop_duplicates (an object referencing itself, e.g. by mRID, is
    reached again one level down). _ord is
    the base-table load order (kept only when a downstream pivot needs it)."""
    drop = "_src, _rn" if keep_ord else "_src, _rn, _ord"
    return f"""
        SELECT * EXCLUDE ({drop}) FROM (
            SELECT *, row_number() OVER (PARTITION BY ID, KEY, VALUE, INSTANCE_ID ORDER BY _src, level, _ord) AS _rn
            FROM (
                SELECT *, 0 AS _src FROM ({_refs_from_sql(reference, levels, table_name, ord_expr)})
                UNION ALL
                SELECT *, 1 AS _src FROM ({_refs_to_sql(reference, levels, table_name, ord_expr)})
            )
        ) WHERE _rn = 1
    """


def references_to(self, reference, levels=1, table=None, schema=None, table_name=None):
    """Objects that reference the given ID, multi-level. Returns DuckDBPyRelation.

    Each reference is followed once, at the lowest level it is reached, and the walk
    stops when a level adds nothing new."""
    sch, tbl = _table_parts(self, table=table, schema=schema, table_name=table_name)
    refs = _refs_to_sql(reference, levels, _sql_name(sch, tbl), _ord_expr(self, sch, tbl))
    return self.sql(f"SELECT * EXCLUDE (_ord) FROM ({refs})")


def references_from(self, reference, levels=1, table=None, schema=None, table_name=None):
    """Objects referenced BY the given ID, multi-level. Returns DuckDBPyRelation.

    Each reference is followed once, at the lowest level it is reached, and the walk
    stops when a level adds nothing new."""
    sch, tbl = _table_parts(self, table=table, schema=schema, table_name=table_name)
    refs = _refs_from_sql(reference, levels, _sql_name(sch, tbl), _ord_expr(self, sch, tbl))
    return self.sql(f"SELECT * EXCLUDE (_ord) FROM ({refs})")


# ── Query / view ─────────────────────────────────────────────────────────────

def key_tableview(self, key, table=None, schema=None, table_name=None, view_name=None,
                  string_to_number=False, multivalue=False, *, sort=True):
    """Create a named SQL view pivoting objects carrying a given KEY; return a
    relation over it. The view defaults to the key name (override with view_name).
    ``sort=False`` leaves the view's rows in no fixed order (no ORDER BY ID)."""
    _check_string_to_number(string_to_number)
    sch, tbl = _table_parts(self, table=table, schema=schema, table_name=table_name)
    ref = _sql_name(sch, tbl)
    ids = f"SELECT DISTINCT ID FROM {ref} WHERE KEY = {_lit(key)}"
    return _pivot_view(self, view_name or key, ids, ref, _ord_expr(self, sch, tbl), sch,
                       multivalue=multivalue, sort=sort)


def id_tableview(self, id, table=None, schema=None, table_name=None, view_name=None,
                 string_to_number=False, multivalue=False, *, sort=True):
    """Create a named SQL view pivoting the given ID(s) — a single id or an
    iterable — and return a relation over it. The view defaults to the id when a
    single one is given, else 'id_tableview' (override with view_name).
    ``sort=False`` leaves the view's rows in no fixed order (no ORDER BY ID)."""
    _check_string_to_number(string_to_number)
    sch, tbl = _table_parts(self, table=table, schema=schema, table_name=table_name)
    ids = as_list(id, "ID")
    if view_name is None:
        view_name = ids[0] if len(ids) == 1 else "id_tableview"
    return _pivot_view(self, view_name, _in_list(ids), _sql_name(sch, tbl),
                       _ord_expr(self, sch, tbl), sch, multivalue=multivalue, sort=sort)


def get_object_data(self, object_UUID, table=None, schema=None, table_name=None):
    """All (KEY, VALUE) rows for one object. Returns DuckDBPyRelation (lazy)."""
    table_name = _resolve_table(self, table=table, schema=schema, table_name=table_name)
    return self.sql(f"SELECT KEY, VALUE FROM {table_name} WHERE ID = {_lit(object_UUID)}")


def get_namespace_map(self, table=None, schema=None, table_name=None):
    """Return (namespace_map dict, xml_base) from the NamespaceMap object."""
    table_name = _resolve_table(self, table=table, schema=schema, table_name=table_name)
    rows = self.execute(f"""
        SELECT KEY, VALUE FROM {table_name}
        WHERE KEY != 'Type' AND ID IN (
            SELECT ID FROM {table_name} WHERE KEY = 'Type' AND VALUE = 'NamespaceMap'
        )
    """).fetchall()
    namespace_map = dict(rows)
    xml_base = namespace_map.pop("xml_base", "")
    return namespace_map, xml_base


def triplets_to_tableviews(self, table=None, schema=None, table_name=None,
                           multivalue=False, *, string_to_number=False, sort=True):
    """Return {type_name: tableview relation} for every type in the dataset
    (*multivalue* / *string_to_number* / *sort* as in the pandas and polars engines;
    ``string_to_number=True`` is not implemented here, see ``type_tableview``)."""
    return {name: type_tableview(self, name, table=table, schema=schema, table_name=table_name,
                                 string_to_number=string_to_number, multivalue=multivalue, sort=sort)
            for name in types_dict(self, table=table, schema=schema, table_name=table_name)}


# ── References ───────────────────────────────────────────────────────────────

def references(self, ID, levels=1, table=None, schema=None, table_name=None):
    """All references to and from an object (both directions). Returns DuckDBPyRelation."""
    sch, tbl = _table_parts(self, table=table, schema=schema, table_name=table_name)
    return self.sql(_references_sql(ID, levels, _sql_name(sch, tbl),
                                    ord_expr=_ord_expr(self, sch, tbl)))


def _pivot_refs(self, refs_sql, index, columns):
    """Pivot a references query (carrying _ord) on KEY, indexed by `index`
    (ID_FROM/ID_TO/ID). Multi-valued keys take the load-order-first value
    (arg_min by _ord) so the pick matches pandas/polars; keep only `columns`."""
    pivoted = self.sql(f"""
        PIVOT (SELECT {index}, KEY, arg_min(VALUE, _ord) AS VALUE
               FROM ({refs_sql}) GROUP BY {index}, KEY)
        ON KEY USING FIRST(VALUE) GROUP BY {index}
    """)
    keep = [index] + [c for c in (columns or []) if c in pivoted.columns]
    return pivoted.select(", ".join(f'"{c}"' for c in keep))


def references_to_simple(self, reference, columns=["Type"], table=None, schema=None, table_name=None):
    """Pivot of objects referencing `reference` (index ID_FROM), limited to `columns`."""
    sch, tbl = _table_parts(self, table=table, schema=schema, table_name=table_name)
    refs = _refs_to_sql(reference, 1, _sql_name(sch, tbl), _ord_expr(self, sch, tbl))
    return _pivot_refs(self, refs, "ID_FROM", columns)


def references_from_simple(self, reference, columns=["Type"], table=None, schema=None, table_name=None):
    """Pivot of objects referenced BY `reference` (index ID_TO), limited to `columns`."""
    sch, tbl = _table_parts(self, table=table, schema=schema, table_name=table_name)
    refs = _refs_from_sql(reference, 1, _sql_name(sch, tbl), _ord_expr(self, sch, tbl))
    return _pivot_refs(self, refs, "ID_TO", columns)


def references_simple(self, reference, columns=None, levels=1, table=None, schema=None, table_name=None):
    """Pivot of the object and everything linked to/from it (index ID), with the
    level/ID_FROM/ID_TO metadata merged back, matching pandas."""
    sch, tbl = _table_parts(self, table=table, schema=schema, table_name=table_name)
    refs_sql = _references_sql(reference, levels, _sql_name(sch, tbl), keep_ord=True,
                               ord_expr=_ord_expr(self, sch, tbl))
    pivoted = self.sql(f"""PIVOT (SELECT ID, KEY, arg_min(VALUE, _ord) AS VALUE
                                  FROM ({refs_sql}) GROUP BY ID, KEY)
                           ON KEY USING FIRST(VALUE) GROUP BY ID""")
    if columns is None:
        columns = [c for c in ("Type", "IdentifiedObject.name") if c in pivoted.columns]
    keep = [c for c in columns if c in pivoted.columns]
    sel = "".join(f', p."{c}"' for c in keep)
    return self.sql(f"""
        WITH refs AS ({refs_sql}),
        p AS (PIVOT (SELECT ID, KEY, arg_min(VALUE, _ord) AS VALUE FROM ({refs_sql}) GROUP BY ID, KEY)
              ON KEY USING FIRST(VALUE) GROUP BY ID),
        m AS (SELECT ID, ANY_VALUE(level) AS level, ANY_VALUE(ID_FROM) AS ID_FROM,
                     ANY_VALUE(ID_TO) AS ID_TO FROM refs GROUP BY ID)
        SELECT p.ID{sel}, m.level, m.ID_FROM, m.ID_TO
        FROM p LEFT JOIN m ON p.ID = m.ID
        ORDER BY m.level
    """)


def references_all(self, table=None, schema=None, table_name=None):
    """All reference links as (ID_FROM, KEY, ID_TO). Returns DuckDBPyRelation."""
    table_name = _resolve_table(self, table=table, schema=schema, table_name=table_name)
    return self.sql(f"""
        SELECT DISTINCT a.ID AS ID_FROM, a.KEY, a.VALUE AS ID_TO
        FROM {table_name} a
        JOIN (SELECT DISTINCT ID FROM {table_name}) b ON a.VALUE = b.ID
    """)


# ── Filter ───────────────────────────────────────────────────────────────────

def filter_triplets_by_triplets(self, filter_triplet, table=None, schema=None, table_name=None):
    """Keep triplets whose ID appears in `filter_triplet`. Returns DuckDBPyRelation."""
    table_name = _resolve_table(self, table=table, schema=schema, table_name=table_name)
    _materialize(self, filter_triplet, "_filter_triplet")
    return self.sql(f"""
        SELECT * FROM {table_name}
        WHERE ID IN (SELECT DISTINCT ID FROM _filter_triplet)
    """)


# ── Mutate (in-place DML on the triplets table, return self for chaining) ──────
# Plain UPDATE/DELETE/INSERT rather than full-table CREATE OR REPLACE: works on
# arbitrarily large tables, preserves extra user columns (INSERTed rows get NULL
# extras), and keeps rowids/load order stable across mutations.

def set_value_at_key(self, key, value, table=None, schema=None, table_name=None):
    """Set VALUE for every row with the given KEY. Mutates the table; returns self."""
    table_name = _resolve_table(self, table=table, schema=schema, table_name=table_name)
    self.execute(f"UPDATE {table_name} SET VALUE = {_lit(value)} WHERE KEY = {_lit(key)}")
    return self


def set_value_at_key_and_id(self, key, value, id, table=None, schema=None, table_name=None):
    """Set VALUE for the row with the given KEY and ID. Mutates the table; returns self."""
    table_name = _resolve_table(self, table=table, schema=schema, table_name=table_name)
    self.execute(f"UPDATE {table_name} SET VALUE = {_lit(value)} "
                 f"WHERE KEY = {_lit(key)} AND ID = {_lit(id)}")
    return self


def _apply_update(self, has_instance, update, add, table_name):
    """Merge the normalized TEMP TABLE _update_data (ID, KEY, VALUE, INSTANCE_ID)
    into table_name, as the pandas engine does: the n-th value of a KEY replaces the
    object's n-th value of that KEY, and add appends the rows with no value to replace.
    Unless has_instance the object changes in every instance, and a repeated value
    counts once. UPDATE runs before INSERT, so an updated row is not inserted too.
    """
    keys = ["ID", "KEY"] + (["INSTANCE_ID"] if has_instance else [])
    once = "" if has_instance else "QUALIFY row_number() OVER (PARTITION BY ID, KEY, VALUE ORDER BY rowid) = 1"
    columns = self.sql(f"SELECT * FROM {table_name}").columns
    place = [column for column in ("ID", "KEY", "INSTANCE_ID") if column in columns]
    old = (f"(SELECT rowid AS _row, {', '.join(place)}, "
           f"row_number() OVER (PARTITION BY {', '.join(place)} ORDER BY rowid) AS _n "
           f"FROM {table_name} WHERE ID IN (SELECT ID FROM _update_data))")
    new = (f"(SELECT *, row_number() OVER (PARTITION BY {', '.join(keys)} ORDER BY _row) AS _n "
           f"FROM (SELECT *, rowid AS _row FROM _update_data {once}))")
    on = " AND ".join(f"u.{key} IS NOT DISTINCT FROM o.{key}" for key in [*keys, "_n"])
    if update:
        self.execute(f"UPDATE {table_name} t SET VALUE = u.VALUE FROM {old} o JOIN {new} u ON {on} WHERE t.rowid = o._row")
    if add:
        self.execute(f"INSERT INTO {table_name} BY NAME SELECT {', '.join(f'u.{column}' for column in [*place, 'VALUE'])} "
                     f"FROM {new} u ANTI JOIN {old} o ON {on} ORDER BY u._row")
    return self


def update_triplets_from_triplets(self, update_data, update=True, add=True, table=None, schema=None, table_name=None):
    """Update values and/or add new rows from another triplet dataset. Merges on
    ID+KEY (plus INSTANCE_ID when update_data has it) and the position of the value
    among the object's values of that KEY. Mutates the table; returns self."""
    table_name = _resolve_table(self, table=table, schema=schema, table_name=table_name)
    self.register("_reg_update", update_data)
    has_instance = "INSTANCE_ID" in self.sql("SELECT * FROM _reg_update").columns
    instance_expr = "INSTANCE_ID" if has_instance else "NULL"
    self.execute(f"""
        CREATE OR REPLACE TEMP TABLE _update_data AS
        SELECT ID, KEY, VALUE, {instance_expr} AS INSTANCE_ID FROM _reg_update
    """)
    self.unregister("_reg_update")
    return _apply_update(self, has_instance, update, add, table_name)


def update_triplets_from_tableview(self, tableview, update=True, add=True, instance_id=None,
                                   table=None, schema=None, table_name=None):
    """Unpivot a tableview to triplets, then update/add them. When instance_id is
    None the merge is on ID+KEY only (mirrors the pandas engine). Mutates; returns self."""
    table_name = _resolve_table(self, table=table, schema=schema, table_name=table_name)
    self.register("_reg_tv", tableview)
    has_instance = instance_id is not None
    instance_expr = _lit(instance_id) if has_instance else "NULL"
    self.execute(f"""
        CREATE OR REPLACE TEMP TABLE _update_data AS
        SELECT ID, KEY, VALUE, {instance_expr} AS INSTANCE_ID
        FROM (UNPIVOT _reg_tv ON COLUMNS(* EXCLUDE (ID)) INTO NAME KEY VALUE VALUE)
        WHERE VALUE IS NOT NULL
    """)
    self.unregister("_reg_tv")
    return _apply_update(self, has_instance, update, add, table_name)


def remove_triplets_from_triplets(self, what_triplet, columns=["ID", "KEY", "VALUE"],
                                  table=None, schema=None, table_name=None):
    """Remove rows matching `what_triplet` on `columns`. Mutates the table; returns self."""
    table_name = _resolve_table(self, table=table, schema=schema, table_name=table_name)
    _materialize(self, what_triplet, "_what_triplet")
    on = " AND ".join(f"t.{c} IS NOT DISTINCT FROM w.{c}" for c in columns)
    self.execute(f"DELETE FROM {table_name} t "
                 f"WHERE EXISTS (SELECT 1 FROM _what_triplet w WHERE {on})")
    return self


# ── Diff ─────────────────────────────────────────────────────────────────────

def diff_triplets(self, new_data, table=None, schema=None, table_name=None):
    """Rows unique to the table (left_only) or to new_data (right_only), with a
    _merge column. Returns DuckDBPyRelation."""
    table_name = _resolve_table(self, table=table, schema=schema, table_name=table_name)
    _materialize(self, new_data, "_new_data")
    # a missing VALUE is "" on both sides, as in every engine
    anti = "ANTI JOIN {} o ON o.ID = d.ID AND o.KEY = d.KEY AND COALESCE(o.VALUE, '') = COALESCE(d.VALUE, '')"
    return self.sql(f"""
        SELECT ID, KEY, COALESCE(VALUE, '') AS VALUE, INSTANCE_ID AS INSTANCE_ID_OLD, NULL AS INSTANCE_ID_NEW,
               'left_only' AS _merge
        FROM {table_name} d {anti.format("_new_data")}
        UNION ALL BY NAME
        SELECT ID, KEY, COALESCE(VALUE, '') AS VALUE, NULL AS INSTANCE_ID_OLD, INSTANCE_ID AS INSTANCE_ID_NEW,
               'right_only' AS _merge
        FROM _new_data d {anti.format(table_name)}
    """)


def apply_triplets_diff(self, diff, instance_id=None, table=None, schema=None, table_name=None):
    """Remove the ``left_only`` triplets of a diff and add the ``right_only`` ones, as on the pandas engine. Mutates
    the table; returns self.

    The relation of :func:`diff_triplets` reads the table again each time. To use a diff after the table has changed,
    get its rows first: ``diff = con.diff_triplets(new_data).df()`` (or ``.pl()``)."""
    return _replace_triplets(self, diff, "left_only", "right_only", "INSTANCE_ID_NEW", instance_id,
                             _resolve_table(self, table=table, schema=schema, table_name=table_name))


def rollback_triplets_diff(self, diff, instance_id=None, table=None, schema=None, table_name=None):
    """The opposite of :func:`apply_triplets_diff`, for the rows of a diff. Mutates the table; returns self."""
    return _replace_triplets(self, diff, "right_only", "left_only", "INSTANCE_ID_OLD", instance_id,
                             _resolve_table(self, table=table, schema=schema, table_name=table_name))


def _replace_triplets(self, diff, removed, added, added_instance, instance_id, table_name):
    """Delete the triplets *removed* of a diff and insert the triplets *added*. A missing VALUE is "", as in the diff."""
    if instance_id is None:
        instances = self.execute(f"SELECT DISTINCT INSTANCE_ID FROM {table_name} LIMIT 2").fetchall()
        instance_id = instances[0][0] if len(instances) == 1 else None
    scope, instance = (("TRUE", added_instance) if instance_id is None
                       else (f"t.INSTANCE_ID = {_lit(instance_id)}", _lit(instance_id)))
    _materialize(self, diff, "_diff")
    for name, side in (("_removed", removed), ("_added", added)):       # before the table changes
        self.execute(f"""CREATE OR REPLACE TEMP TABLE {name} AS
            SELECT ID, KEY, VALUE, {instance if side == added else 'NULL'} AS INSTANCE_ID FROM _diff WHERE _merge = '{side}'""")

    same = f"""t.ID IS NOT DISTINCT FROM d.ID AND t.KEY IS NOT DISTINCT FROM d.KEY
               AND COALESCE(t.VALUE, '') = COALESCE(d.VALUE, '') AND {scope}"""
    count, missing = self.execute(f"""
        SELECT COUNT(*), COUNT(*) FILTER (NOT EXISTS (SELECT 1 FROM {table_name} t WHERE {same}))
        FROM (SELECT DISTINCT ID, KEY, COALESCE(VALUE, '') AS VALUE FROM _removed) d
    """).fetchone()
    warn_not_in_data(missing, count)
    self.execute(f"DELETE FROM {table_name} t WHERE EXISTS (SELECT 1 FROM _removed d WHERE {same})")
    self.execute(f"""
        INSERT INTO {table_name} (ID, KEY, VALUE, INSTANCE_ID)
        SELECT * FROM _added d WHERE NOT EXISTS (SELECT 1 FROM {table_name} t WHERE {same})
    """)
    return self


def diff_triplets_by_instance(self, INSTANCE_ID_1, INSTANCE_ID_2, table=None, schema=None, table_name=None):
    """Triplets that differ between two instances in the table. Returns DuckDBPyRelation."""
    table_name = _resolve_table(self, table=table, schema=schema, table_name=table_name)
    scope = f"INSTANCE_ID IN ({_lit(INSTANCE_ID_1)}, {_lit(INSTANCE_ID_2)})"
    return self.sql(f"""
        SELECT t.* FROM {table_name} t SEMI JOIN (
            SELECT ID, KEY, VALUE FROM {table_name}
            WHERE {scope} GROUP BY ID, KEY, VALUE HAVING COUNT(*) = 1
        ) one ON t.ID = one.ID AND t.KEY = one.KEY AND t.VALUE IS NOT DISTINCT FROM one.VALUE
        WHERE t.{scope}
    """)


def print_triplets_diff(self, new_data, file_id_object="Distribution", file_id_key="label", exclude_objects=None,
                        include_objects=None, context_keys=None, stat=False, table=None, schema=None, table_name=None):
    """Print a unified diff of the table against new_data; returns the number of
    differing triplets. Same output and options as the pandas engine."""
    table_name = _resolve_table(self, table=table, schema=schema, table_name=table_name)
    _materialize(self, new_data, "_diff_new_data")
    labels = [[label for label, in self.sql(f"SELECT VALUE FROM {source} WHERE KEY = {_lit(file_id_key)}").fetchall()]
              for source in (table_name, "_diff_new_data")]
    excluded = [*(exclude_objects or []), *([file_id_object] if file_id_object else [])]
    for view, source in (("_diff_old", table_name), ("_diff_new", "_diff_new_data")):
        typed = f"SELECT ID FROM {source} WHERE KEY = 'Type' AND VALUE IN "
        included = f"ID IN ({typed}({_in_list(include_objects)})) AND " if include_objects else ""
        self.execute(f"CREATE OR REPLACE TEMP VIEW {view} AS SELECT * FROM {source} "
                     f"WHERE {included}ID NOT IN ({typed}({_in_list(excluded)}))")
    diff = diff_triplets(self, self.table("_diff_new"), table="_diff_old", schema="temp")
    self.execute(f"CREATE OR REPLACE TEMP TABLE _diff AS SELECT ID, KEY, VALUE, _merge FROM ({diff.sql_query()})")
    keys = _in_list(["Type", *(context_keys or [])])
    related = self.sql(" UNION ALL ".join(
        f"SELECT ID, KEY, COALESCE(VALUE, ''), '{side}' FROM {source} WHERE KEY IN ({keys}) AND ID IN (SELECT ID FROM _diff)"
        for side, source in (("old", "_diff_old"), ("new", "_diff_new")))).fetchall()
    return print_diff(self.sql("SELECT * FROM _diff").fetchall(), related, *labels, context_keys, stat)


# ── Transform ────────────────────────────────────────────────────────────────

def tableview_to_triplets(self, table=None, schema=None, table_name=None, multivalue=False, instance_id=None):
    """Unpivot a *wide tableview* table back to triplets (ID, KEY, VALUE).

    Point ``table_name`` at a tableview table (the default ``triplets`` table is
    already long-form). Empty cells (NULL VALUE) are dropped — not real triplets.
    Pass ``instance_id`` to stamp an ``INSTANCE_ID`` column, the same way
    ``update_triplets_from_tableview`` does. Returns DuckDBPyRelation.
    """
    table_name = _resolve_table(self, table=table, schema=schema, table_name=table_name)
    instance_col = f", {_lit(instance_id)} AS INSTANCE_ID" if instance_id is not None else ""
    if not multivalue:
        return self.sql(f"""
            SELECT ID, KEY, VALUE{instance_col} FROM (
                UNPIVOT {table_name} ON COLUMNS(* EXCLUDE (ID)) INTO NAME KEY VALUE VALUE
            ) WHERE VALUE IS NOT NULL
        """)
    # decode the pandas/polars list encoding: "['a', 'b']" cells explode into one
    # triplet per element (strip whitespace + quotes per element); bare cells pass
    # through. Same embedded-comma/quote limitation as the polars decoder.
    return self.sql(f"""
        SELECT ID, KEY, unnest(vals) AS VALUE{instance_col} FROM (
            SELECT ID, KEY,
                   CASE WHEN trim(VALUE) LIKE '[%' AND trim(VALUE) LIKE '%]'
                        THEN list_transform(string_split(trim(trim(VALUE), ' []'), ','),
                                            lambda x: trim(x, ' ''"'))
                        ELSE [VALUE] END AS vals
            FROM (UNPIVOT {table_name} ON COLUMNS(* EXCLUDE (ID)) INTO NAME KEY VALUE VALUE)
            WHERE VALUE IS NOT NULL)
    """)


def content_hash(self, ignore_types=("Distribution", "NamespaceMap", "FullModel", "DifferenceModel", "DifferenceSet", "Statements", "Graph"),
                 columns=("ID", "KEY", "VALUE"), order_sensitive=False,
                 table=None, schema=None, table_name=None):
    """Deterministic identity hash of the triplet content (blake2b hex) —
    row-order-invariant by default via in-database hash() combined with
    streaming count/sum/xor aggregates (no sort, no materialization — works
    larger-than-memory). With ``order_sensitive=True`` each row's position
    (insertion order via rowid) is mixed into its hash, so the same rows
    inserted in a different order produce a different digest. Engine-specific:
    not comparable across engines (see pandas_engine)."""
    import hashlib

    sch, tbl = _table_parts(self, table=table, schema=schema, table_name=table_name)
    table_name = _sql_name(sch, tbl)
    # no coalesce: hash() distinguishes NULL from '' natively — coalescing
    # to '' would collide a missing VALUE with an empty one
    hashed = ", ".join(f"CAST({column} AS VARCHAR)" for column in columns)
    if order_sensitive:
        if _ord_expr(self, sch, tbl) != "rowid":
            raise ValueError(f"order_sensitive content_hash requires a base table (rowid); "
                             f"{table_name} is a view or registered frame with no stable row order")
        hashed = f"row_number() OVER (ORDER BY rowid), {hashed}"
    source = f"SELECT hash({hashed}) AS h FROM {table_name}"
    if ignore_types:
        source += (f" WHERE ID NOT IN (SELECT ID FROM {table_name}"
                   f" WHERE KEY = 'Type' AND VALUE IN ({_in_list(ignore_types)}))")
    row = self.execute(f"SELECT count(*), sum(h)::VARCHAR, bit_xor(h)::VARCHAR"
                       f" FROM ({source})").fetchall()[0]
    return hashlib.blake2b(repr(row).encode(), digest_size=16).hexdigest()
