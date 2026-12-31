"""Cross-engine parity + timing for the triplet TOOLS (pandas/polars/duckdb).

Tool functions are discovered dynamically; each engine's output is normalised to the
pandas output's data type and compared — pandas is the reference. **No xfails**: the
target is full parity, so any divergence is a real failure. Parity runs on the Svedala
IGM model; the ``-m performance`` timing test runs on RealGrid (~1.14M rows).

Shared discovery/normalisation/comparison helpers live in ``tests/_parity.py``.
"""
import re

import numpy
import pandas
import pytest

import triplets  # noqa: F401 — registers engines/accessors
from triplets.tools import duckdb_engine, pandas_engine, polars_engine

from _parity import (
    SKIP_REASON, SVEDALA_DIR, SVEDALA_FILES,
    build_engine, implemented, parity, run_quiet, shape, to_pandas,
)

# ── dynamic discovery ─────────────────────────────────────────────────────────
ENGINE_MODULES = {"pandas": pandas_engine, "polars": polars_engine, "duckdb": duckdb_engine}
ALL_FUNCTIONS = set().union(*(implemented(m) for m in ENGINE_MODULES.values()))
MUTATING = {"set_value_at_key", "set_value_at_key_and_id", "update_triplets_from_triplets",
            "update_triplets_from_tableview", "remove_triplets_from_triplets", "apply_triplets_diff",
            "rollback_triplets_diff"}


# ── dataset-derived call args (works on Svedala and RealGrid) ─────────────────
def make_context(df: pandas.DataFrame) -> dict:
    type_counts = df[df["KEY"] == "Type"]["VALUE"].value_counts()
    type_name = "ACLineSegment" if "ACLineSegment" in type_counts.index else str(type_counts.index[0])
    reference = str(df[(df["KEY"] == "Type") & (df["VALUE"] == type_name)]["ID"].iloc[0])
    key = "IdentifiedObject.name" if (df["KEY"] == "IdentifiedObject.name").any() else str(df["KEY"].iloc[0])
    name = str(df[df["KEY"] == key]["VALUE"].iloc[0])
    instances = list(df["INSTANCE_ID"].astype(str).unique())
    subset = df[(df["KEY"] == "Type") & (df["VALUE"] == type_name)][["ID", "KEY", "VALUE"]]
    update_data = pandas.DataFrame({"ID": [reference, "NEWID"], "KEY": [key, "Type"],
                                    "VALUE": ["UPDATED", "NewClass"]})
    # Synthetic multi-valued (ID, KEY) rows — Svedala has no genuine multivalues,
    # and the multivalue encoding must be exercised across all three engines.
    multi_data = pandas.DataFrame({
        "ID": ["m1"] * 3 + ["m2"] * 2,
        "KEY": ["Type", "IdentifiedObject.name", "IdentifiedObject.name", "Type",
                "IdentifiedObject.name"],
        "VALUE": ["MultiThing", "first", "second", "MultiThing", "solo"],
        "INSTANCE_ID": ["mi"] * 5,
    })
    # removed (first 100 rows), changed (every *.r value) and added (NEWID) objects
    # plain strings while df may be categorical: engines must diff mixed dtypes
    diff_data = df.iloc[100:].astype(str)
    diff_data.loc[diff_data["KEY"].str.endswith(".r"), "VALUE"] = "0"
    diff_data = pandas.concat([diff_data, df.iloc[:2].astype(str).assign(ID="NEWID")], ignore_index=True)
    return {"type": type_name, "key": key, "name": name, "id": reference, "reference": reference,
            "instances": instances, "subset": subset, "update_data": update_data,
            "new_data": df.iloc[100:], "multi_data": multi_data, "multi_type": "MultiThing",
            "diff_data": diff_data, "diff": pandas_engine.diff_triplets(df, diff_data)}


# ── engine helpers ────────────────────────────────────────────────────────────
def _to_engine(engine, frame):
    """A triplet frame in the engine's native form (duckdb registers pandas directly)."""
    if engine == "polars":
        import polars
        return polars.from_pandas(frame)
    return frame


def _result(engine, data, returned):
    """Resulting triplet set after a mutating call (engines differ on what they return)."""
    if engine == "duckdb":
        return data.sql("SELECT * FROM triplets")
    return returned if returned is not None else data


def _tableview_arg(engine, data, ctx):
    tv = data.type_tableview(ctx["type"])
    return tv.df() if engine == "duckdb" else tv


def _duckdb_wide_table(data, ctx):
    data.execute(
        "CREATE OR REPLACE TABLE _tv AS SELECT * FROM (PIVOT "
        "(SELECT x.ID, x.KEY, x.VALUE FROM triplets x JOIN "
        f"(SELECT DISTINCT ID FROM triplets WHERE KEY='Type' AND VALUE='{ctx['type']}') t "
        "ON x.ID = t.ID) ON KEY USING FIRST(VALUE) GROUP BY ID)")
    return data.tableview_to_triplets(table_name="_tv")


def _tv_kwargs(engine):
    return {"string_to_number": False}


def _printed(call):
    """(return value, stdout) of a printing call: the report text must match across engines."""
    import contextlib
    import io
    with contextlib.redirect_stdout(io.StringIO()) as out:
        result = call()
    return result, out.getvalue()


def _content_hash_spec(engine, data, ctx):
    """Digests are engine-specific by design (each engine uses its native
    row-hash primitive), so parity compares behaviour, not digests: shape,
    determinism, order-invariance (default), order-sensitivity (flag) and
    null != '' (a missing VALUE must not collide with an empty one)."""
    if engine == "duckdb":
        data.execute("CREATE OR REPLACE TABLE _reordered AS SELECT * FROM triplets"
                     " ORDER BY VALUE, KEY, ID, INSTANCE_ID")
        reordered = lambda **kw: data.content_hash(table_name="_reordered", **kw)  # noqa: E731
        for name, value in [("_null", "CAST(NULL AS VARCHAR)"), ("_empty", "''")]:
            data.execute(f"CREATE OR REPLACE TABLE {name} AS SELECT"
                         f" 'a' AS ID, 'k' AS KEY, {value} AS VALUE, 'i' AS INSTANCE_ID")
        null_vs_empty = data.content_hash(table_name="_null") != data.content_hash(table_name="_empty")
    else:
        if engine == "polars":
            import polars
            reordered = data.sample(fraction=1.0, shuffle=True, seed=1).content_hash
            tiny = lambda v: polars.DataFrame(  # noqa: E731
                {"ID": ["a"], "KEY": ["k"], "VALUE": [v], "INSTANCE_ID": ["i"]},
                schema={c: polars.Utf8 for c in ("ID", "KEY", "VALUE", "INSTANCE_ID")})
        else:
            reordered = data.sample(frac=1, random_state=1).content_hash
            tiny = lambda v: pandas.DataFrame(  # noqa: E731
                {"ID": ["a"], "KEY": ["k"], "VALUE": [v], "INSTANCE_ID": ["i"]})
        null_vs_empty = tiny(None).content_hash() != tiny("").content_hash()
    return (len(data.content_hash()),
            data.content_hash() == data.content_hash(),
            data.content_hash() == reordered(),
            data.content_hash(order_sensitive=True) == reordered(order_sensitive=True),
            null_vs_empty)


# ── call specs: name -> fn(engine, data, ctx) -> raw output ───────────────────
CALL_SPECS = {
    "type_tableview": lambda e, d, c: d.type_tableview(c["type"], **_tv_kwargs(e)),
    "key_tableview": lambda e, d, c: d.key_tableview(c["key"], **_tv_kwargs(e)),
    "id_tableview": lambda e, d, c: d.id_tableview(c["id"], **_tv_kwargs(e)),
    "types_dict": lambda e, d, c: d.types_dict(),
    "get_object_data": lambda e, d, c: d.get_object_data(c["id"]),
    "get_namespace_map": lambda e, d, c: d.get_namespace_map(),
    "triplets_to_tableviews": lambda e, d, c: d.triplets_to_tableviews(),
    "filter_triplets": lambda e, d, c: d.filter_triplets(KEY="Type", VALUE=c["type"]),
    "filter_triplets_by_type": lambda e, d, c: d.filter_triplets_by_type([c["type"], "Terminal"], type_key="Type"),
    "filter_triplets_by_triplets": lambda e, d, c: d.filter_triplets_by_triplets(_to_engine(e, c["subset"])),
    "filter_triplets_by_value": lambda e, d, c: d.filter_triplets_by_value(c["name"]),
    "references_to": lambda e, d, c: d.references_to(c["reference"]),
    "references_from": lambda e, d, c: d.references_from(c["reference"]),
    "references": lambda e, d, c: d.references(c["reference"]),
    "references_to_simple": lambda e, d, c: d.references_to_simple(c["reference"]),
    "references_from_simple": lambda e, d, c: d.references_from_simple(c["reference"]),
    "references_simple": lambda e, d, c: d.references_simple(c["reference"]),
    "references_all": lambda e, d, c: d.references_all(),
    "diff_triplets": lambda e, d, c: d.diff_triplets(_to_engine(e, c["new_data"])),
    "diff_triplets_by_instance": lambda e, d, c: d.diff_triplets_by_instance(c["instances"][0], c["instances"][1]),
    "print_triplets_diff": lambda e, d, c: _printed(lambda: d.print_triplets_diff(
        _to_engine(e, c["diff_data"]), exclude_objects=["Terminal"], include_objects=[c["type"], "Terminal", "ConnectivityNode"],
        context_keys=["IdentifiedObject.name"])),
    # tableview_to_triplets operates on a *tableview*, so call it on the tableview object
    # (duckdb has no relation method — it unpivots a wide table by name).
    "tableview_to_triplets": lambda e, d, c: (_duckdb_wide_table(d, c) if e == "duckdb"
                                              else d.type_tableview(c["type"]).tableview_to_triplets()),
    "set_value_at_key": lambda e, d, c: _result(e, d, d.set_value_at_key(c["key"], "X")),
    "set_value_at_key_and_id": lambda e, d, c: _result(e, d, d.set_value_at_key_and_id(c["key"], "X", c["id"])),
    "update_triplets_from_triplets": lambda e, d, c: _result(e, d, d.update_triplets_from_triplets(_to_engine(e, c["update_data"]))),
    "update_triplets_from_tableview": lambda e, d, c: _result(e, d, d.update_triplets_from_tableview(_tableview_arg(e, d, c))),
    "remove_triplets_from_triplets": lambda e, d, c: _result(e, d, d.remove_triplets_from_triplets(_to_engine(e, c["subset"]))),
    "apply_triplets_diff": lambda e, d, c: _result(e, d, d.apply_triplets_diff(_to_engine(e, c["diff"]))),
    "rollback_triplets_diff": lambda e, d, c: _result(e, d, d.rollback_triplets_diff(_to_engine(e, c["diff"]))),
    "content_hash": _content_hash_spec,
}


# ── regex variants: search semantics, like pandas str.contains ────────────────
# Kept out of CALL_SPECS so the coverage guard still checks exact function names.
# The escaped mid-substring of a real IdentifiedObject.name only matches under
# search semantics — a full-match engine (duckdb SIMILAR TO) would return nothing.
def _name_pattern(ctx):
    return re.escape(ctx["name"][1:-1] or ctx["name"])


def _multivalue_tableview(e, d, c):
    """Multi-valued keys render as ['a', 'b'] text (single values bare) — same
    encoding across engines (pandas list cells stringify to the same text)."""
    data = build_engine(e, c["multi_data"])
    return data.type_tableview(c["multi_type"], string_to_number=False, multivalue=True)


def _multivalue_roundtrip(e, d, c):
    """tableview(multivalue=True) → tableview_to_triplets(multivalue=True)."""
    data = build_engine(e, c["multi_data"])
    tv = data.type_tableview(c["multi_type"], string_to_number=False, multivalue=True)
    if e == "duckdb":
        data.execute(f'CREATE OR REPLACE TABLE _mtv AS SELECT * FROM "{c["multi_type"]}"')
        return data.tableview_to_triplets(table_name="_mtv", multivalue=True)
    return tv.tableview_to_triplets(multivalue=True)


EXTRA_SPECS = {
    "filter_triplets[regex]": lambda e, d, c: d.filter_triplets(KEY=c["key"], VALUE=_name_pattern(c), regex=True),
    "filter_triplets[regex-list]": lambda e, d, c: d.filter_triplets(VALUE=[_name_pattern(c), "^no-such-value$"], regex=True),
    "filter_triplets_by_value[regex]": lambda e, d, c: d.filter_triplets_by_value(_name_pattern(c), regex=True),
    "type_tableview[multivalue]": _multivalue_tableview,
    "tableview_to_triplets[multivalue]": _multivalue_roundtrip,
}
SPECS = {**CALL_SPECS, **EXTRA_SPECS}


# ── module-level dispatch: triplets.tools.<fn>(obj), all flavors ──────────────
# The accessor methods above bind the engine by object type; these go through
# tools._get_engine, which must route duckdb connections to the duckdb engine.
MODULE_DISPATCH_SPECS = {
    "types_dict": lambda e, d, c: triplets.tools.types_dict(d),
    "type_tableview": lambda e, d, c: triplets.tools.type_tableview(d, c["type"], **_tv_kwargs(e)),
    "filter_triplets": lambda e, d, c: triplets.tools.filter_triplets(d, KEY="Type", VALUE=c["type"]),
    "references_all": lambda e, d, c: triplets.tools.references_all(d),
}


# ── fixtures ──────────────────────────────────────────────────────────────────
@pytest.fixture(scope="module")
def svedala_pandas():
    if not SVEDALA_DIR.exists():
        pytest.skip(SKIP_REASON)
    return pandas.read_RDF(SVEDALA_FILES)


@pytest.fixture(scope="module")
def svedala_ctx(svedala_pandas):
    return make_context(svedala_pandas)


# ── coverage guard: every discovered function has a call spec ─────────────────
def test_call_specs_cover_all_functions():
    missing = ALL_FUNCTIONS - set(CALL_SPECS)
    extra = set(CALL_SPECS) - ALL_FUNCTIONS
    assert not missing and not extra, f"missing specs: {sorted(missing)}; stale specs: {sorted(extra)}"


# ── Test 1: parity (Svedala) — no xfails, mismatches FAIL ─────────────────────
PARITY_PARAMS = [pytest.param(f, e, id=f"{f}-{e}")
                 for f in sorted(SPECS) for e in ("polars", "duckdb")]


@pytest.mark.parametrize("func,engine", PARITY_PARAMS)
def test_parity(svedala_pandas, svedala_ctx, func, engine):
    pytest.importorskip(engine)
    spec = SPECS[func]

    try:
        ref = run_quiet(spec, "pandas", svedala_pandas.copy(), svedala_ctx)
    except Exception as exc:                              # noqa: BLE001
        pytest.fail(f"pandas reference raised for {func}: {type(exc).__name__}: {exc}")

    try:
        out = run_quiet(spec, engine, build_engine(engine, svedala_pandas), svedala_ctx)
    except Exception as exc:                              # noqa: BLE001
        pytest.fail(f"{engine}.{func} raised: {type(exc).__name__}: {exc}")

    assert parity(ref, out), (
        f"{engine}.{func} output differs from pandas\n"
        f"  pandas: {type(ref).__name__} {shape(ref)}\n"
        f"  {engine}: {type(out).__name__} {shape(out)}")


@pytest.mark.parametrize("func,engine", [pytest.param(f, e, id=f"{f}-{e}")
                                         for f in sorted(MODULE_DISPATCH_SPECS)
                                         for e in ("polars", "duckdb")])
def test_module_dispatch_parity(svedala_pandas, svedala_ctx, func, engine):
    pytest.importorskip(engine)
    spec = MODULE_DISPATCH_SPECS[func]
    ref = run_quiet(spec, "pandas", svedala_pandas.copy(), svedala_ctx)
    out = run_quiet(spec, engine, build_engine(engine, svedala_pandas), svedala_ctx)
    assert parity(ref, out), f"tools.{func}({engine}) differs from pandas"


@pytest.mark.parametrize("engine", ["polars", "duckdb"])
def test_print_triplets_diff_missing_and_repeated_values(engine):
    """A missing VALUE and a row repeated on one side match themselves, and exclusion drops a
    changed object: same report as pandas."""
    pytest.importorskip(engine)
    old = pandas.DataFrame({"ID": ["a", "a", "a", "a", "b", "b"],
                            "KEY": ["Type", "Type", "x", "y", "Type", "x"],
                            "VALUE": ["Breaker", "Breaker", None, "1", "Line", "2"],
                            "INSTANCE_ID": ["i1", "i2", "i1", "i1", "i1", "i1"]})
    new = old.drop(index=[1, 5]).assign(VALUE=lambda data: data["VALUE"].where(data["KEY"] != "y", "2"))
    for options, count in (({}, 3), ({"exclude_objects": ["Breaker"]}, 1)):  # Breaker "a" changed, not added
        expected = _printed(lambda: build_engine("pandas", old).print_triplets_diff(new, **options))
        assert expected[0] == count
        assert _printed(lambda: build_engine(engine, old).print_triplets_diff(_to_engine(engine, new), **options)) == expected
    # a missing VALUE on one side only comes back as "" from every engine
    for name in ("pandas", engine):
        diff = to_pandas(build_engine(name, old).diff_triplets(_to_engine(name, new.drop(index=2))))
        assert diff.loc[(diff["ID"] == "a") & (diff["KEY"] == "x"), "VALUE"].tolist() == [""]
        # missing on one side, "" on the other: no difference
        diff = to_pandas(build_engine(name, old).diff_triplets(_to_engine(name, new.fillna({"VALUE": ""}))))
        assert diff.loc[(diff["ID"] == "a") & (diff["KEY"] == "x")].empty


def test_polars_tableview_row_order_matches_pandas(svedala_pandas):
    """Rows come in pandas order on every call: float sums over a view (scale_load) depend on it."""
    data = build_engine("polars", svedala_pandas)
    expected = svedala_pandas.type_tableview("ConformLoad").index.tolist()
    for _ in range(5):
        assert polars_engine.type_tableview(data, "ConformLoad")["ID"].to_list() == expected


@pytest.mark.parametrize("engine", ["polars", "duckdb"])
def test_references_keep_the_reference_loaded_first(svedala_pandas, engine):
    """Several objects of one level reference the same object: ID_FROM and ID_TO are of the first one."""
    substation = svedala_pandas.loc[(svedala_pandas["KEY"] == "Type") & (svedala_pandas["VALUE"] == "Substation"), "ID"].iloc[0]
    assert parity(svedala_pandas.references(substation, levels=4),
                  build_engine(engine, svedala_pandas).references(substation, levels=4))


def test_polars_references_have_one_row_order(svedala_pandas, svedala_ctx):
    pytest.importorskip("polars")
    data, reference = build_engine("polars", svedala_pandas), svedala_ctx["reference"]
    for call in (lambda: data.references_to_simple(reference), lambda: data.references_from_simple(reference),
                 lambda: data.references_simple(reference, levels=4), lambda: data.references_all()):
        assert call().equals(call())


# ── references_from / references_to walk (#221) ───────────────────────────────
def _objects(*rows):
    return pandas.DataFrame(rows, columns=["ID", "KEY", "VALUE"]).assign(INSTANCE_ID="i")


# a and b reference each other, each by two keys
CYCLE = _objects(("a", "Type", "A"), ("a", "A.first", "b"), ("a", "A.second", "b"),
                 ("b", "Type", "B"), ("b", "B.first", "a"), ("b", "B.second", "a"))
DIAMOND = _objects(("a", "Type", "A"), ("a", "A.x", "b"), ("a", "A.y", "c"), ("b", "Type", "B"),
                   ("b", "B.x", "d"), ("c", "Type", "C"), ("c", "C.x", "d"), ("d", "Type", "D"))
TWO_LEVELS = _objects(("a", "Type", "A"), ("a", "A.x", "b"), ("a", "A.y", "c"),
                      ("b", "Type", "B"), ("b", "B.x", "c"), ("c", "Type", "C"))
SELF_MRID = _objects(("a", "Type", "A"), ("a", "IdentifiedObject.mRID", "a"), ("a", "A.x", "b"),
                     ("b", "Type", "B"), ("b", "IdentifiedObject.mRID", "b"))
DANGLING = _objects(("a", "Type", "A"), ("a", "A.x", "missing"))

# walk -> (data, function, start, levels, blocks); each (object, level, ID_FROM, ID_TO)
# block stands for every row of that object
WALKS = {
    "cycle-from": (CYCLE, "references_from", "a", 99, [("a", 0, None, None), ("b", 1, "a", "b"), ("a", 2, "b", "a")]),
    "cycle-to": (CYCLE, "references_to", "a", 99, [("a", 0, None, None), ("b", 1, "b", "a"), ("a", 2, "a", "b")]),
    "cycle-from-levels-1": (CYCLE, "references_from", "a", 1, [("a", 0, None, None), ("b", 1, "a", "b")]),
    "cycle-to-levels-1": (CYCLE, "references_to", "a", 1, [("a", 0, None, None), ("b", 1, "b", "a")]),
    # two keys to the same object are one reference
    "two-keys-from": (CYCLE.iloc[:4], "references_from", "a", 99, [("a", 0, None, None), ("b", 1, "a", "b")]),
    # a references b and c, both reference d: one block per reference
    "diamond-from": (DIAMOND, "references_from", "a", 99, [("a", 0, None, None), ("b", 1, "a", "b"),
                     ("c", 1, "a", "c"), ("d", 2, "b", "d"), ("d", 2, "c", "d")]),
    "diamond-to": (DIAMOND, "references_to", "d", 99, [("d", 0, None, None), ("b", 1, "b", "d"),
                   ("c", 1, "c", "d"), ("a", 2, "a", "b"), ("a", 2, "a", "c")]),
    # c is reached at level 1 from a and at level 2 from b
    "two-levels-from": (TWO_LEVELS, "references_from", "a", 99, [("a", 0, None, None), ("b", 1, "a", "b"),
                        ("c", 1, "a", "c"), ("c", 2, "b", "c")]),
    "two-levels-to": (TWO_LEVELS, "references_to", "c", 99, [("c", 0, None, None), ("a", 1, "a", "c"),
                      ("b", 1, "b", "c"), ("a", 2, "a", "b")]),
    # a reference to the object itself (by mRID) is followed once
    "self-from": (SELF_MRID, "references_from", "a", 99, [("a", 0, None, None), ("a", 1, "a", "a"),
                  ("b", 1, "a", "b"), ("b", 2, "b", "b")]),
    "self-to": (SELF_MRID, "references_to", "b", 99, [("b", 0, None, None), ("a", 1, "a", "b"),
                ("b", 1, "b", "b"), ("a", 2, "a", "a")]),
    # an ID without rows of its own still has its referrers
    "dangling-to": (DANGLING, "references_to", "missing", 99, [("a", 1, "a", "missing")]),
    "dangling-from": (DANGLING, "references_from", "missing", 99, []),
}


def _walk_rows(frame):
    # pandas and polars carry ID_FROM / ID_TO only once a reference is followed
    frame = to_pandas(frame).reindex(columns=["ID", "KEY", "VALUE", "INSTANCE_ID", "level", "ID_FROM", "ID_TO"]).astype(object)
    return sorted((tuple(None if pandas.isna(value) else value for value in row)
                   for row in frame.itertuples(index=False)), key=str)


@pytest.mark.parametrize("engine", ["pandas", "polars", "duckdb"])
@pytest.mark.parametrize("walk", sorted(WALKS))
def test_references_walk_follows_each_reference_once(walk, engine):
    pytest.importorskip(engine)
    data, function, start, levels, blocks = WALKS[walk]
    expected = sorted(((row.ID, row.KEY, row.VALUE, row.INSTANCE_ID, level, id_from, id_to)
                       for name, level, id_from, id_to in blocks
                       for row in data[data["ID"] == name].itertuples()), key=str)
    assert _walk_rows(getattr(build_engine(engine, data), function)(start, levels=levels)) == expected

# ── Test 2: timing on RealGrid (opt-in via -m performance) ────────────────────
TIMING_PARAMS = [pytest.param(f, e, id=f"{f}-{e}")
                 for f in sorted(ALL_FUNCTIONS) for e in ("pandas", "polars", "duckdb")]


@pytest.mark.performance
@pytest.mark.benchmark(group="engine-tools")
@pytest.mark.parametrize("func,engine", TIMING_PARAMS)
def test_benchmark(benchmark, realgrid_data, func, engine):
    pytest.importorskip(engine)
    ctx = make_context(realgrid_data)
    spec = CALL_SPECS[func]

    # skip cells that crash on this engine — timing can't measure a crash
    try:
        run_quiet(spec, engine, build_engine(engine, realgrid_data), ctx)
    except Exception as exc:                              # noqa: BLE001
        pytest.skip(f"{engine}.{func} errors: {type(exc).__name__}")

    benchmark.extra_info.update({"engine": engine, "function": func})

    def realise(data):
        to_pandas(run_quiet(lambda: spec(engine, data, ctx)))   # force lazy compute (+ mute stdout)

    if func in MUTATING:
        benchmark.pedantic(realise, setup=lambda: ((build_engine(engine, realgrid_data),), {}),
                           rounds=3, iterations=1)
    else:
        data = build_engine(engine, realgrid_data)
        benchmark(lambda: realise(data))


# ── arguments, on every engine ────────────────────────────────────────────────
SMALL = pandas.DataFrame([("b1", "Type", "Breaker", "i1"), ("b1", "IdentifiedObject.name", "B1", "i1"),
                          ("b2", "Type", "Breaker", "i1"), ("b2", "IdentifiedObject.name", "B2", "i1"),
                          ("l1", "Type", "Line", "i1")], columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
ENGINES = ["pandas", "polars", "duckdb"]


@pytest.mark.parametrize("engine", ENGINES)
def test_filter_by_triplets_keeps_each_row_once(engine):
    """An ID that repeats in the filter frame does not repeat the object's rows."""
    pytest.importorskip(engine)
    data = build_engine(engine, SMALL)
    assert len(to_pandas(data.filter_triplets_by_triplets(_to_engine(engine, SMALL[SMALL.ID == "b1"])))) == 2
    assert len(to_pandas(data.filter_triplets_by_value("B", detailed=True, regex=True))) == 4


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("kind", [list, tuple, set, pandas.Series, numpy.array, pandas.Index])
def test_several_values_in_any_container(engine, kind):
    pytest.importorskip(engine)
    data = build_engine(engine, SMALL)
    ids = kind(["b1", "b2"])
    assert len(to_pandas(data.filter_triplets(ID=ids))) == 4
    assert len(to_pandas(data.filter_triplets_by_type(kind(["Line"])))) == 1
    assert len(to_pandas(data.id_tableview(ids))) == 2
    assert len(to_pandas(data.id_tableview(pandas.DataFrame({"ID": ["b1", "b2"]})))) == 2


@pytest.mark.parametrize("name", ["type_tableview", "filter_triplets_by_type", "filter_triplets_by_triplets",
                                  "update_triplets_from_triplets", "content_hash", "get_namespace_map", "get_loaded_profiles",
                                  "without_metadata"])
def test_arrow_dictionary_ids(name):
    """An ID column of Arrow dictionary type gives the result of a text column."""
    pyarrow = pytest.importorskip("pyarrow")
    from triplets._header import without_metadata
    from triplets.cgmes_tools import get_loaded_profiles
    data = pandas.DataFrame([("d", "Type", "Distribution", "i"), ("d", "label", "a.xml", "i"),
                             ("n", "Type", "NamespaceMap", "i"), ("n", "cim", "http://c#", "i"),
                             ("h", "Type", "FullModel", "i"), ("h", "Model.messageType", "EQ", "i"),
                             ("b", "Type", "Breaker", "i"), ("b", "IdentifiedObject.name", "B1", "i")],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    encoded = data.astype({"ID": pandas.ArrowDtype(pyarrow.dictionary(pyarrow.int32(), pyarrow.string()))})
    call = {"type_tableview": lambda frame: pandas_engine.type_tableview(frame, "Breaker"),
            "filter_triplets_by_type": lambda frame: pandas_engine.filter_triplets_by_type(frame, "Breaker"),
            "filter_triplets_by_triplets": lambda frame: pandas_engine.filter_triplets_by_triplets(frame, frame.tail(1)),
            "update_triplets_from_triplets": lambda frame: pandas_engine.update_triplets_from_triplets(frame, frame.tail(1)),
            "get_namespace_map": pandas_engine.get_namespace_map,
            "content_hash": lambda frame: len(pandas_engine.content_hash(frame)),
            "get_loaded_profiles": get_loaded_profiles, "without_metadata": without_metadata}[name]
    expected, result = call(data), call(encoded)
    if name in ("get_namespace_map", "content_hash"):
        assert result == expected
    else:
        assert len(expected) and result.reset_index().astype(str).equals(expected.reset_index().astype(str))


@pytest.mark.parametrize("engine", ["pandas", "polars"])
def test_a_null_id_matches_nothing(engine):
    pyarrow = pytest.importorskip("pyarrow")
    pytest.importorskip(engine)
    data = pandas.DataFrame([(None, "Type", "Breaker", "i"), ("t", "Type", "Terminal", "i")], columns=SMALL.columns)
    data = data.astype(pandas.ArrowDtype(pyarrow.string())) if engine == "pandas" else build_engine(engine, data)
    assert len(data.filter_triplets_by_type("Breaker")) == 0
    assert len(data.filter_triplets_by_type("Terminal")) == 1


def test_arrow_table_runs_on_the_pandas_engine():
    """A pyarrow Table in gives a Table out, readable by pandas."""
    pyarrow = pytest.importorskip("pyarrow")
    data = pyarrow.Table.from_pandas(SMALL.astype({"KEY": "category"}), preserve_index=False)
    for result, expected in ((triplets.tools.filter_triplets_by_type(data, "Breaker"), 4),
                             (triplets.tools.filter_triplets_by_type(data=data, type_name="Breaker"), 4),
                             (triplets.tools.filter_triplets_by_triplets(data, data), 5),
                             (triplets.tools.type_tableview(data, "Breaker"), 2)):
        assert isinstance(result, pyarrow.Table) and len(result.to_pandas()) == expected
    assert triplets.tools.types_dict(data) == {"Breaker": 2, "Line": 1}


def test_duckdb_view_columns_keep_the_data_order():
    pytest.importorskip("duckdb")
    rows = [("b1", "Type", "Breaker", "i1"), *(("b1", f"K{n}", "v", "i1") for n in (7, 3, 9, 1, 5, 8, 2))]
    data = build_engine("duckdb", pandas.DataFrame(rows, columns=SMALL.columns))
    assert data.type_tableview("Breaker").columns == ["ID", "Type", "K7", "K3", "K9", "K1", "K5", "K8", "K2"]


@pytest.mark.parametrize("engine", ENGINES)
def test_namespace_map_without_an_xml_base(engine):
    pytest.importorskip(engine)
    data = pandas.DataFrame([("n", "Type", "NamespaceMap", "i1"), ("n", "cim", "http://c#", "i1")], columns=SMALL.columns)
    assert build_engine(engine, data).get_namespace_map() == ({"cim": "http://c#"}, "")


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("pattern, names", [("(?i)^b[12]$", {"b1", "b2"}), (["(?i)^B1$", "^nothing$"], {"b1"}),
                                            (["^nothing$", "(?i)^B1$", "^b2$"], {"b1"})])
def test_regex_with_a_global_flag(engine, pattern, names):
    """Of several patterns it counts for its own only."""
    pytest.importorskip(engine)
    rows = [("b1", "IdentifiedObject.name", "b1", "i1"), ("b2", "IdentifiedObject.name", "B2", "i1"), ("l", "IdentifiedObject.name", "L", "i1")]
    data = build_engine(engine, pandas.DataFrame(rows, columns=SMALL.columns, dtype=object))
    for result in (data.filter_triplets(VALUE=pattern, regex=True), data.filter_triplets_by_value(pattern, regex=True)):
        assert set(to_pandas(result)["ID"]) == names


def test_flags_in_a_list_of_regexes_without_pyarrow():
    """pandas without pyarrow uses Python's re, which takes a flag for the whole regex only at its start."""
    import re
    from triplets.tools._shared import any_pattern
    regex = any_pattern(["^nothing$", "(?i)^B1$", "^b2$"])
    assert [name for name in ("b1", "B1", "b2", "B2") if re.search(regex, name)] == ["b1", "B1", "b2"]


@pytest.mark.parametrize("engine", ENGINES)
def test_filter_values_of_any_type(engine):
    """Several values in every filter; a value that is no text is compared as its text."""
    import uuid
    pytest.importorskip(engine)
    ids = [uuid.UUID(int=n) for n in range(3)]
    data = build_engine(engine, pandas.DataFrame([(str(i), "n", f"v{n}", "i1") for n, i in enumerate(ids)], columns=SMALL.columns))
    assert len(to_pandas(data.filter_triplets(ID=ids[0]))) == 1
    assert len(to_pandas(data.filter_triplets_by_value(["v0", "v2"], detailed=True))) == 2


def test_tableviews_of_categorical_values():
    expected = SMALL.triplets_to_tableviews()
    result = SMALL.astype("category").triplets_to_tableviews()
    assert list(result) == list(expected)
    for name in expected:
        assert result[name].astype(str).equals(expected[name].astype(str))


def test_pyarrow_round_trip():
    """Every function gives the rows and columns of the pandas engine: no index column, no lost update."""
    pyarrow = pytest.importorskip("pyarrow")
    table = pyarrow.Table.from_pandas(SMALL, preserve_index=False)

    def rows(frame):
        frame = to_pandas(frame)
        frame = frame.reset_index() if frame.index.names != [None] else frame
        return list(frame.columns), frame.astype(str).values.tolist()
    tools = triplets.tools
    assert rows(tools.filter_triplets(table, KEY="Type")) == rows(tools.filter_triplets(SMALL, KEY="Type"))
    view = tools.type_tableview(table, "Breaker")
    assert rows(tools.tableview_to_triplets(view)) == rows(tools.tableview_to_triplets(SMALL.type_tableview("Breaker")))
    views = tools.triplets_to_tableviews(table)
    assert {type(frame) for frame in views.values()} == {pyarrow.Table}
    assert rows(tools.tableviews_to_triplets(views)) == rows(tools.tableviews_to_triplets(SMALL.triplets_to_tableviews()))
    changed = tools.set_value_at_key(table, "Type", "X")
    assert isinstance(changed, pyarrow.Table) and changed.filter(pyarrow.compute.equal(changed["VALUE"], "X")).num_rows == 3


@pytest.mark.parametrize("value", [None, float("nan"), pandas.NA])
def test_null_value_is_no_text(value):
    data = SMALL.copy()
    assert data.set_value_at_key("Type", value) is data
    assert data.loc[data["KEY"] == "Type", "VALUE"].isna().all()


# ── update by position ────────────────────────────────────────────────────────
VALUES = [("a", "N", "n1", "i"), ("a", "N", "n2", "i"), ("b", "N", "x", "i"), ("a", "N", "m1", "j"), ("c", "N", "z", None)]


def _updated(engine, rows, columns=SMALL.columns, **options):
    """ID, VALUE and INSTANCE_ID of VALUES after an update with *rows*, in data order."""
    pytest.importorskip(engine)
    data = build_engine(engine, pandas.DataFrame(VALUES, columns=SMALL.columns))
    update = pandas.DataFrame(rows, columns=columns, dtype=object)
    result = to_pandas(_result(engine, data, data.update_triplets_from_triplets(_to_engine(engine, update), **options)))
    result = result[["ID", "VALUE", "INSTANCE_ID"]].astype(object)
    return [tuple(row) for row in result.where(result.notna(), None).to_numpy()]


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("rows, options, changed", [
    (VALUES, {}, {}),                                                                       # itself: no change
    ([("a", "N", "A", "i")], {}, {0: ("a", "A", "i")}),                                     # fewer: the rest stays
    ([("a", "N", v, "i") for v in "ABC"], {}, {0: ("a", "A", "i"), 1: ("a", "B", "i"), 5: ("a", "C", "i")}),
    ([("a", "N", v, "i") for v in "ABC"], {"add": False}, {0: ("a", "A", "i"), 1: ("a", "B", "i")}),
    ([("a", "N", v, "i") for v in "ABC"], {"update": False}, {5: ("a", "C", "i")}),
    ([("b", "N", None, "i")], {}, {2: ("b", None, "i")}),
    ([("c", "N", "Z", None)], {}, {4: ("c", "Z", None)}),                                   # no INSTANCE_ID on both sides
    ([("q", "N", "2", "i"), ("q", "N", "1", "i")], {}, {5: ("q", "2", "i"), 6: ("q", "1", "i")}),
])
def test_update_by_position(engine, rows, options, changed):
    """The n-th new value of a KEY replaces the n-th old one; what has none is added."""
    expected = dict(enumerate((ID, VALUE, INSTANCE_ID) for ID, _, VALUE, INSTANCE_ID in VALUES)) | changed
    assert _updated(engine, rows, **options) == list(expected.values())


@pytest.mark.parametrize("engine", ENGINES)
def test_update_without_instance_reaches_every_instance(engine):
    """A value that repeats (one object in two files) counts once."""
    rows = _updated(engine, [("a", "N", "A"), ("a", "N", "A"), ("q", "N", "new")], columns=["ID", "KEY", "VALUE"])
    assert rows == [("a", "A", "i"), ("a", "n2", "i"), ("b", "x", "i"), ("a", "A", "j"), ("c", "z", None), ("q", "new", None)]


@pytest.mark.parametrize("engine", ENGINES)
def test_update_of_data_without_an_instance_column(engine):
    """tableview_to_triplets() without an instance_id gives such data."""
    pytest.importorskip(engine)
    data = build_engine(engine, pandas.DataFrame([("a", "N", "x"), ("b", "N", "y")], columns=["ID", "KEY", "VALUE"]))
    update = pandas.DataFrame([("a", "N", "z"), ("q", "N", "new")], columns=["ID", "KEY", "VALUE"])
    result = to_pandas(_result(engine, data, data.update_triplets_from_triplets(_to_engine(engine, update))))
    assert result[["ID", "KEY", "VALUE"]].astype(str).values.tolist() == [["a", "N", "z"], ["b", "N", "y"], ["q", "N", "new"]]


def test_update_that_adds_nothing_keeps_the_dtypes():
    data = pandas.DataFrame(VALUES, columns=SMALL.columns).astype({"ID": "category", "KEY": "category", "VALUE": "string"})
    for rows in ([], [("a", "N", "A", "i")]):
        update = pandas.DataFrame(rows, columns=SMALL.columns, dtype=object)
        assert data.update_triplets_from_triplets(update).dtypes.equals(data.dtypes)


@pytest.mark.parametrize("engine", ["pandas", "polars"])
def test_header_read_and_written_back_is_unchanged(engine):
    """A header KEY with several values (Model.profile): the first is read and written."""
    from triplets import cgmes_tools
    pytest.importorskip(engine)
    rows = [("m", "Type", "FullModel", "i"), *(("m", "Model.profile", value, "i") for value in ("p1", "p2", "p3"))]
    data = build_engine(engine, pandas.DataFrame(rows, columns=SMALL.columns))
    metadata = cgmes_tools.get_metadata_from_FullModel(data)
    assert metadata == {"Model.profile": "p1"}
    assert to_pandas(cgmes_tools.update_FullModel_from_dict(data, metadata))["VALUE"].tolist() == ["FullModel", "p1", "p2", "p3"]


# ── null values and empty results ─────────────────────────────────────────────
NULLS = pandas.DataFrame([("a", "K", None, "i1"), ("a", "N", "x", "i1"), ("a", "N", "x", "i2")], columns=SMALL.columns)


@pytest.mark.parametrize("engine", ENGINES)
def test_null_values_are_removed_and_compared(engine):
    pytest.importorskip(engine)
    data = build_engine(engine, NULLS)
    assert to_pandas(data.diff_triplets_by_instance("i1", "i2"))["KEY"].tolist() == ["K"]
    left = _result(engine, data, data.remove_triplets_from_triplets(_to_engine(engine, NULLS[:1])))
    assert to_pandas(left)["KEY"].tolist() == ["N", "N"]


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("name, columns", [
    ("get_object_data", None),
    ("references_to", {"ID", "KEY", "VALUE", "INSTANCE_ID", "level", "ID_TO", "ID_FROM"}),
    ("references_from", {"ID", "KEY", "VALUE", "INSTANCE_ID", "level", "ID_TO", "ID_FROM"}),
    ("references_to_simple", None), ("references_from_simple", None), ("references_simple", None)])
def test_nothing_found_is_an_empty_result(engine, name, columns):
    """An ID the data does not hold, with a quote in it, on every engine."""
    pytest.importorskip(engine)
    result = to_pandas(getattr(build_engine(engine, SMALL), name)("no'ne"))
    assert len(result) == 0 and (columns is None or set(result.columns) == columns)


@pytest.mark.parametrize("engine", ENGINES)
def test_object_without_references(engine):
    """The object itself, and only the asked columns that exist."""
    pytest.importorskip(engine)
    data = build_engine(engine, SMALL)
    for name in ("references_to", "references_from"):
        assert set(to_pandas(getattr(data, name)("b1"))["KEY"]) == {"Type", "IdentifiedObject.name"}
        assert "Type" in to_pandas(getattr(data, f"{name}_simple")("b1", columns=["Type", "no.such"])).columns
    assert to_pandas(data.references_simple("b1"))["Type"].tolist() == ["Breaker"]


@pytest.mark.parametrize("engine", ENGINES)
def test_reference_columns_in_the_asked_order(engine):
    """The columns of the *_simple functions: in the order asked for, without those the data lacks."""
    pytest.importorskip(engine)
    rows = [("a", "Type", "Breaker", "i"), ("a", "N", "nameA", "i"), ("a", "Container", "b", "i"),
            ("b", "Type", "Bay", "i"), ("b", "N", "nameB", "i")]
    data = build_engine(engine, pandas.DataFrame(rows, columns=SMALL.columns))
    for name in ("references_to_simple", "references_from_simple", "references_simple"):
        for asked in (["Type", "no.such", "N"], ["N", "Type"]):
            found = to_pandas(getattr(data, name)("b", columns=asked)).columns
            assert [column for column in found if column in ("Type", "N", "no.such")] == [c for c in asked if c != "no.such"]
    assert to_pandas(data.references_simple("none", columns=["Type"])).empty


def _rows(data):
    return sorted(map(tuple, to_pandas(data)[["ID", "KEY", "VALUE", "INSTANCE_ID"]].astype(object).values.tolist()))


OLD = [("b1", "Type", "Breaker", "i1"), ("b1", "IdentifiedObject.name", "B1", "i1"), ("b1", "IdentifiedObject.description", None, "i1"),
       ("b2", "Type", "Breaker", "i1"), ("b2", "IdentifiedObject.name", "B1", "i1")]
NEW = [("b1", "Type", "Breaker", "i1"), ("b1", "IdentifiedObject.name", "B1 new", "i1"), ("b1", "IdentifiedObject.description", None, "i1"),
       ("l1", "Type", "Line", "i1")]


@pytest.mark.parametrize("engine", ENGINES)
def test_apply_and_rollback_diff(engine, caplog):
    """apply gives the new data and rollback the old data; a second time they change nothing."""
    pytest.importorskip(engine)
    old, new = [pandas.DataFrame(rows, columns=SMALL.columns) for rows in (OLD, NEW)]
    diff = _to_engine(engine, pandas_engine.diff_triplets(old, new))
    data = build_engine(engine, old)
    data = _result(engine, data, data.apply_triplets_diff(diff))
    assert _rows(data) == _rows(new)
    assert not caplog.records
    data = build_engine(engine, new)
    assert _rows(_result(engine, data, data.apply_triplets_diff(diff))) == _rows(new)
    assert "3 of the 3 triplets to remove are not in the data" in caplog.text
    data = build_engine(engine, new)
    assert _rows(_result(engine, data, data.rollback_triplets_diff(diff))) == _rows(old)


@pytest.mark.parametrize("engine", ENGINES)
def test_apply_diff_to_an_instance(engine, caplog):
    """With instance_id only that instance changes; without it every instance loses the removed triplets."""
    pytest.importorskip(engine)
    both = pandas.concat([SMALL, SMALL.assign(INSTANCE_ID="i2")], ignore_index=True)
    diff = pandas.DataFrame([("l1", "Type", "Line", "i1", None, "left_only"), ("l2", "Type", "Line", None, "i3", "right_only")],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID_OLD", "INSTANCE_ID_NEW", "_merge"])
    lines = {}
    for instance_id in (None, "i2"):
        data = build_engine(engine, both)
        rows = _rows(_result(engine, data, data.apply_triplets_diff(_to_engine(engine, diff), instance_id)))
        lines[instance_id] = [(ID, INSTANCE_ID) for ID, _, VALUE, INSTANCE_ID in rows if VALUE == "Line"]
    assert lines == {None: [("l2", "i3")], "i2": [("l1", "i1"), ("l2", "i2")]}
    assert not caplog.records


def test_diff_of_two_instances_is_one_triplet_to_remove(caplog):
    """The same triplet in two instances is in the diff twice: all of it is in the data."""
    both = pandas.concat([SMALL, SMALL.assign(INSTANCE_ID="i2")], ignore_index=True)
    for engine in ENGINES:
        data = build_engine(engine, both)
        diff = _to_engine(engine, pandas_engine.diff_triplets(both, SMALL.iloc[:4]))
        assert len(to_pandas(_result(engine, data, data.apply_triplets_diff(diff)))) == 8
    assert not caplog.records


def test_remove_triplets_of_a_repeated_index():
    """The frame of a plain pandas.concat has each index value twice: only the given triplets are removed."""
    data = pandas.concat([SMALL, SMALL.assign(ID="x" + SMALL.ID)])
    assert _rows(data.remove_triplets_from_triplets(SMALL.iloc[:1])) == _rows(data.iloc[1:])


@pytest.mark.parametrize("engine", ENGINES)
def test_apply_the_diff_of_the_engine(engine):
    """Each engine applies and rolls back its own diff; on duckdb the rows of the relation, not the relation."""
    pytest.importorskip(engine)
    old, new = [pandas.DataFrame(rows, columns=SMALL.columns) for rows in (OLD, NEW)]
    data = build_engine(engine, old)
    diff = data.diff_triplets(_to_engine(engine, new))
    diff = diff.df() if engine == "duckdb" else diff
    data = data.apply_triplets_diff(diff)
    assert _rows(_result(engine, data, data)) == _rows(new)
    data = data.rollback_triplets_diff(diff)
    assert _rows(_result(engine, data, data)) == _rows(old)


@pytest.mark.parametrize("engine", ENGINES)
def test_apply_diff_with_missing_values(engine, caplog):
    """A row without INSTANCE_ID makes the data more than one instance; a missing ID, KEY or VALUE is the same in the diff."""
    pytest.importorskip(engine)
    rows = [(None, "Type", "Line", None), ("b1", "Type", "Breaker", "i1"), ("b1", "IdentifiedObject.name", None, "i1")]
    diff = pandas.DataFrame([(None, "Type", "Line", "left_only", None), ("b1", "IdentifiedObject.name", None, "left_only", None),
                             ("b1", "IdentifiedObject.name", "", "left_only", None), ("b1", "Type", "Breaker", "right_only", "i1"),
                             ("b2", "Type", "Breaker", "right_only", "i2")],
                            columns=["ID", "KEY", "VALUE", "_merge", "INSTANCE_ID_NEW"])
    data = build_engine(engine, pandas.DataFrame(rows, columns=SMALL.columns))
    data = data.apply_triplets_diff(_to_engine(engine, diff))
    assert _rows(_result(engine, data, data)) == [("b1", "Type", "Breaker", "i1"), ("b2", "Type", "Breaker", "i2")]
    assert not caplog.records


def test_duckdb_diff_without_the_instance_of_the_added_triplets():
    """An error before the table changes, not after the triplets are removed."""
    duckdb = pytest.importorskip("duckdb")
    data = build_engine("duckdb", pandas.concat([SMALL, SMALL.assign(INSTANCE_ID="i2")], ignore_index=True))
    diff = SMALL[["ID", "KEY", "VALUE"]].assign(_merge="left_only")
    with pytest.raises(duckdb.BinderException, match="INSTANCE_ID_NEW"):
        data.apply_triplets_diff(diff)
    assert len(data.sql("FROM triplets").df()) == 2 * len(SMALL)


def test_apply_diff_keeps_the_dtypes(minimal_cim):
    data = pandas.read_RDF(minimal_cim)
    diff = pandas_engine.diff_triplets(data, data.iloc[1:].astype(object))
    changed = data.apply_triplets_diff(diff).rollback_triplets_diff(diff)
    assert len(changed) == len(data)
    assert changed.dtypes.astype(str).tolist() == data.dtypes.astype(str).tolist()
