"""Shared input-flavor detection and conversion.

Used by tools dispatch, export auto-select, SPARQL/validation input handling,
and result finalization so "which flavor is this?" and "turn it into X" live
in one place. Prefer these helpers over local if-polars/if-duckdb blocks.
flavor() is the single detector — no per-flavor is_polars/is_pandas helpers.
"""


def flavor(data) -> str:
    """Input flavor by defining module: "polars" / "pyarrow" / "duckdb" / "pandas".

    Module-name based so no optional dependency needs to be importable to
    classify another flavor's objects; anything unrecognized is treated as pandas.
    """
    module = type(data).__module__
    if module.startswith("polars"):
        return "polars"
    if module.startswith("pyarrow"):
        return "pyarrow"
    if module.startswith(("duckdb", "_duckdb")):
        return "duckdb"
    return "pandas"


def collected(data):
    """*data* with a polars LazyFrame collected; any other input unchanged. For the entry
    points that read the whole table, more than once."""
    if flavor(data) == "polars":
        import polars
        if isinstance(data, polars.LazyFrame):
            return data.collect()
    return data


def instance_text(instance):
    """An INSTANCE_ID as text; None for a null one, the instance of the rows without an ID."""
    import pandas
    return None if pandas.isna(instance) else str(instance)


def instances(data_scope):
    """A ``data_scope`` (one INSTANCE_ID or an iterable of them) as a list of :func:`instance_text`, each ID once;
    None (every instance) stays None."""
    if data_scope is None:
        return None
    return list(dict.fromkeys([data_scope] if isinstance(data_scope, str) else map(instance_text, data_scope)))


def with_instance_id(data, table=None, schema=None, table_name=None, **_other):
    """*data* collected (:func:`collected`), a table without an INSTANCE_ID column with a null one:
    its rows are one instance. A DuckDB table without the column is read as an arrow table."""
    data = collected(data)
    kind = flavor(data)
    if kind == "duckdb":
        relation = data.sql(f"SELECT * FROM {_duckdb_ref(data, table, schema, table_name)}")
        if "INSTANCE_ID" in relation.columns:
            return data
        data = relation.to_arrow_table()
    elif "INSTANCE_ID" in (data.schema.names if kind == "pyarrow" else data.columns):
        return data
    if kind == "polars":
        import polars
        return data.with_columns(INSTANCE_ID=polars.lit(None, dtype=polars.Utf8))
    if kind == "pandas":
        return data.assign(INSTANCE_ID=None)
    import pyarrow
    return data.append_column("INSTANCE_ID", pyarrow.nulls(len(data), pyarrow.string()))


def as_lazy_as(frame, data):
    """A polars *frame* as a LazyFrame when *data* is one, else collected; any other value
    unchanged. polars joins only two frames of the same kind."""
    if flavor(frame) == flavor(data) == "polars":
        import polars
        if isinstance(data, polars.LazyFrame) and isinstance(frame, (polars.DataFrame, polars.LazyFrame)):
            return frame.lazy()
    return collected(frame)


def _duckdb_ref(data, table=None, schema=None, table_name=None):
    """Quoted DuckDB table ref for *data* (lazy import avoids cycles)."""
    from .tools.duckdb_engine import _resolve_table
    return _resolve_table(data, table=table, schema=schema, table_name=table_name)


def to_pandas(data, *, plain=False, table=None, schema=None, table_name=None):
    """Any supported flavor → pandas DataFrame.

    plain=False
        Keep ArrowDtype when the source is pyarrow (cheap load path).
    plain=True
        Prefer numpy/category-backed frames safe for in-place VALUE mutation
        (cgmes): strip pyarrow table pandas metadata before converting.
    table / schema / table_name
        DuckDB only — forwarded to the connection's table resolve.
    """
    kind = flavor(data)
    if kind == "pandas":
        return data
    if kind == "polars":
        return collected(data).to_pandas()
    if kind == "pyarrow":
        if plain and hasattr(data, "replace_schema_metadata"):
            data = data.replace_schema_metadata(None)
        if plain:
            return data.to_pandas()
        import pandas
        return data.to_pandas(types_mapper=pandas.ArrowDtype)
    if kind == "duckdb":
        ref = _duckdb_ref(data, table=table, schema=schema, table_name=table_name)
        return data.execute(f"SELECT * FROM {ref}").df()
    return data


def as_frame(data, *, plain=False, table=None, schema=None, table_name=None):
    """pandas/polars unchanged; arrow/duckdb → pandas (for exporters that take either frame)."""
    if flavor(data) in ("pandas", "polars"):
        return data
    return to_pandas(data, plain=plain, table=table, schema=schema, table_name=table_name)


def to_arrow(data, *, columns=None, table=None, schema=None, table_name=None):
    """Any supported flavor → pyarrow.Table.

    pyarrow input passes through as-is (a RecordBatch is not upgraded to a
    Table) — callers that require Table-only APIs must normalize themselves.

    columns
        Optional column names to project; None keeps all columns.
    table / schema / table_name
        DuckDB only — forwarded to the connection's table resolve.
    """
    kind = flavor(data)
    if kind == "duckdb":
        ref = _duckdb_ref(data, table=table, schema=schema, table_name=table_name)
        select = ", ".join(columns) if columns is not None else "*"
        return data.sql(f"SELECT {select} FROM {ref}").to_arrow_table()
    if kind == "pyarrow":
        return data.select(columns) if columns is not None else data
    if kind == "polars":
        frame = data.select(list(columns)) if columns is not None else data
        return collected(frame).to_arrow()
    # pandas (and anything else treated as pandas)
    import pyarrow
    frame = data[list(columns)] if columns is not None else data
    return pyarrow.Table.from_pandas(frame, preserve_index=False)


def to_polars(data, *, table=None, schema=None, table_name=None):
    """Any supported flavor → polars DataFrame.

    DuckDB/pyarrow go through Arrow (not a pandas round-trip).
    """
    import polars

    kind = flavor(data)
    if kind == "polars":
        return collected(data)
    if kind == "pyarrow":
        return polars.from_arrow(data)
    if kind == "duckdb":
        return polars.from_arrow(to_arrow(data, table=table, schema=schema,
                                          table_name=table_name))
    return polars.from_pandas(data)


def match_flavor(result, template):
    """If *result* is a pandas DataFrame, convert it to *template*'s flavor.

    polars / pyarrow templates convert; duckdb and pandas leave pandas as-is.
    A named index (the ID of a tableview) becomes a column. Non-DataFrame results pass through unchanged.
    """
    import pandas

    if not isinstance(result, pandas.DataFrame):
        return result
    kind = flavor(template)
    keep_index = result.index.names != [None]
    if kind == "polars":
        import polars
        return polars.from_pandas(result, include_index=keep_index)
    if kind == "pyarrow":
        import pyarrow
        # the pandas metadata names dtypes pandas cannot read back (a dictionary ArrowDtype)
        return pyarrow.Table.from_pandas(result, preserve_index=keep_index).replace_schema_metadata(None)
    return result


def to_return_type(frame, return_type):
    """pandas DataFrame → requested output flavor ("pandas" / "polars" / "arrow")."""
    if return_type == "polars":
        import polars
        return polars.from_pandas(frame)
    if return_type == "arrow":
        import pyarrow
        return pyarrow.Table.from_pandas(frame, preserve_index=False)
    if return_type != "pandas":
        raise ValueError(f"Unknown return_type: {return_type}")
    return frame
