"""Comprehensive tests for all rdf_parser.py data manipulation functions.

Written BEFORE the tools/export refactor as a safety net.
All tests must pass both before and after the refactor.

Uses Svedala IGM data (EQ+SSH+TP+SV, ~95K rows, 50 types, 4 instances).
Benchmarked operations are marked for performance tracking.
"""
import pytest
import pandas
import triplets
from pathlib import Path

# This file deliberately exercises the legacy rdf_parser.* aliases as the
# compat shim's regression net — their DeprecationWarnings are the point,
# asserted explicitly where relevant (pytest.warns) and muted otherwise.
pytestmark = pytest.mark.filterwarnings(
    r"ignore:.*is deprecated, use triplets\.:DeprecationWarning")

SVEDALA_DIR = Path("test_data/relicapgrid/Instance/Svedala/Grid/cimxml")
SVEDALA_FILES = [
    str(SVEDALA_DIR / "20220615T2230Z__Svedala_EQ_1.xml"),
    str(SVEDALA_DIR / "20220615T2230Z_2D_Svedala_SSH_1.xml"),
    str(SVEDALA_DIR / "20220615T2230Z_2D_Svedala_TP_1.xml"),
    str(SVEDALA_DIR / "20220615T2230Z_2D_Svedala_SV_1.xml"),
]

SKIP_REASON = "Svedala test data not available (needs git submodule)"


@pytest.fixture(scope="module")
def svedala_data():
    """Load Svedala IGM dataset (module-scoped, loaded once)."""
    if not SVEDALA_DIR.exists():
        pytest.skip(SKIP_REASON)
    return pandas.read_RDF(SVEDALA_FILES)


@pytest.fixture(scope="module")
def svedala_eq():
    """Just the EQ instance (single file, for simpler tests)."""
    eq_file = SVEDALA_DIR / "20220615T2230Z__Svedala_EQ_1.xml"
    if not eq_file.exists():
        pytest.skip(SKIP_REASON)
    return pandas.read_RDF([str(eq_file)])


# ── Query functions ─────────────────────────────────────────────────────────

class TestTypeTableview:
    def test_returns_dataframe(self, svedala_data):
        tv = svedala_data.type_tableview("ACLineSegment")
        assert isinstance(tv, pandas.DataFrame)
        assert len(tv) == 97

    def test_index_is_id(self, svedala_data):
        tv = svedala_data.type_tableview("ACLineSegment")
        assert tv.index.name == "ID"

    def test_columns_are_properties(self, svedala_data):
        tv = svedala_data.type_tableview("ACLineSegment")
        assert "Type" in tv.columns
        assert "IdentifiedObject.name" in tv.columns

    def test_string_to_number(self, svedala_data):
        tv = svedala_data.type_tableview("ACLineSegment", string_to_number=True)
        # May be float64, int64, or double[pyarrow] depending on backend
        assert pandas.api.types.is_numeric_dtype(tv["Conductor.length"])

    def test_string_to_number_false(self, svedala_data):
        tv = svedala_data.type_tableview("ACLineSegment", string_to_number=False)
        assert tv["Conductor.length"].dtype == object or "str" in str(tv["Conductor.length"].dtype)

    def test_nonexistent_type_returns_none(self, svedala_data):
        tv = svedala_data.type_tableview("NonExistentType123")
        assert tv is None

    def test_list_of_types(self, svedala_data):
        one = svedala_data.type_tableview("FullModel", string_to_number=False)
        listed = svedala_data.type_tableview(["FullModel"], string_to_number=False)
        assert set(one.index) == set(listed.index)
        both = svedala_data.type_tableview(["FullModel", "Distribution"], string_to_number=False)
        assert set(both["Type"]) == {"FullModel", "Distribution"}
        assert len(both) == len(one) + len(svedala_data.type_tableview("Distribution", string_to_number=False))

    def test_multivalue(self, svedala_data):
        tv = svedala_data.type_tableview("FullModel", multivalue=True)
        assert tv is not None
        assert len(tv) > 0

    @pytest.mark.benchmark(group="tools-query")
    def test_benchmark(self, benchmark, svedala_data):
        benchmark(svedala_data.type_tableview, "Terminal", string_to_number=False)


class TestKeyTableview:
    def test_returns_dataframe(self, svedala_data):
        tv = svedala_data.key_tableview("IdentifiedObject.name")
        assert isinstance(tv, pandas.DataFrame)
        assert len(tv) > 0

    def test_nonexistent_key_returns_none(self, svedala_data):
        tv = svedala_data.key_tableview("NonExistent.key")
        assert tv is None

    def test_multivalue(self, svedala_data):
        # FullModel has multiple Model.DependentOn values per ID
        tv = svedala_data.key_tableview("Model.DependentOn", multivalue=True, string_to_number=False)
        assert tv is not None
        assert any(isinstance(v, list) for v in tv["Model.DependentOn"])

    def test_multivalue_polars_parity(self, svedala_data):
        polars = pytest.importorskip("polars")
        pd_tv = svedala_data.key_tableview("Model.DependentOn", multivalue=True, string_to_number=False)
        pl_tv = triplets.tools.key_tableview(
            polars.from_pandas(svedala_data), "Model.DependentOn", multivalue=True, string_to_number=False)
        assert len(pd_tv) == len(pl_tv)


class TestIdTableview:
    def test_returns_dataframe(self, svedala_data):
        # Get a known Substation ID
        subs = svedala_data[(svedala_data["KEY"] == "Type") & (svedala_data["VALUE"] == "Substation")]
        sub_id = subs["ID"].iloc[0]
        tv = triplets.rdf_parser.id_tableview(svedala_data, sub_id)
        assert isinstance(tv, pandas.DataFrame)
        assert len(tv) > 0

    def test_list_input_and_multivalue(self, svedala_data):
        subs = svedala_data[(svedala_data["KEY"] == "Type") & (svedala_data["VALUE"] == "Substation")]
        ids = list(subs["ID"].iloc[:3])
        tv = svedala_data.id_tableview(ids, multivalue=True, string_to_number=False)
        assert len(tv) == 3

    def test_list_input_polars_parity(self, svedala_data):
        polars = pytest.importorskip("polars")
        subs = svedala_data[(svedala_data["KEY"] == "Type") & (svedala_data["VALUE"] == "Substation")]
        ids = list(subs["ID"].iloc[:3])
        pd_tv = svedala_data.id_tableview(ids, string_to_number=False)
        pl_tv = triplets.tools.id_tableview(polars.from_pandas(svedala_data), ids, string_to_number=False)
        assert len(pd_tv) == len(pl_tv) == 3


class TestTypesDict:
    def test_returns_dict(self, svedala_data):
        td = svedala_data.types_dict()
        assert isinstance(td, dict)
        assert "ACLineSegment" in td
        assert "Terminal" in td
        assert "Substation" in td

    def test_count_matches(self, svedala_data):
        td = svedala_data.types_dict()
        assert td["ACLineSegment"] == 97
        assert td["Substation"] == 56

    def test_contains_is_a_subset_with_unchanged_counts(self, svedala_data):
        full = svedala_data.types_dict()
        subset = svedala_data.types_dict(contains="line")
        assert set(subset).issubset(full)
        assert all(full[t] == subset[t] for t in subset)                 # counts unchanged
        assert all("line" in t.casefold() for t in subset)               # case-insensitive default
        assert "ACLineSegment" in subset                                 # matched despite capital L

    def test_contains_case_sensitive(self, svedala_data):
        assert "ACLineSegment" not in svedala_data.types_dict(contains="line", case_insensitive=False)
        assert "ACLineSegment" in svedala_data.types_dict(contains="Line", case_insensitive=False)

    def test_contains_no_match_returns_empty(self, svedala_data):
        assert svedala_data.types_dict(contains="NoSuchType__zzz") == {}

    def test_contains_engine_parity(self, svedala_data):
        polars = pytest.importorskip("polars")
        duckdb = pytest.importorskip("duckdb")
        pd_out = svedala_data.types_dict(contains="line")
        pl_out = polars.from_pandas(svedala_data).types_dict(contains="line")
        con = duckdb.connect()
        con.register("_src", svedala_data)
        con.execute("CREATE TABLE triplets AS SELECT * FROM _src")
        db_out = con.types_dict(contains="line")
        assert pd_out == pl_out == db_out

    @pytest.mark.benchmark(group="tools-query")
    def test_benchmark(self, benchmark, svedala_data):
        benchmark(svedala_data.types_dict)


class TestGetObjectData:
    def test_returns_data(self, svedala_data):
        subs = svedala_data[(svedala_data["KEY"] == "Type") & (svedala_data["VALUE"] == "Substation")]
        sub_id = subs["ID"].iloc[0]
        obj = svedala_data.get_object_data(sub_id)
        # Returns Series (single object) or DataFrame
        assert len(obj) > 0


class TestGetNamespaceMap:
    def test_returns_data(self, svedala_data):
        nsmap = triplets.rdf_parser.get_namespace_map(svedala_data)
        assert nsmap is not None
        # get_namespace_map returns a DataFrame with namespace info
        assert len(nsmap) > 0


# ── Reference functions ─────────────────────────────────────────────────────

class TestReferencesTo:
    def test_returns_dataframe(self, svedala_data):
        subs = svedala_data[(svedala_data["KEY"] == "Type") & (svedala_data["VALUE"] == "Substation")]
        sub_id = subs["ID"].iloc[0]
        refs = svedala_data.references_to(sub_id)
        assert isinstance(refs, pandas.DataFrame)
        assert len(refs) > 0

    @pytest.mark.benchmark(group="tools-references")
    def test_benchmark(self, benchmark, svedala_data):
        subs = svedala_data[(svedala_data["KEY"] == "Type") & (svedala_data["VALUE"] == "Substation")]
        sub_id = subs["ID"].iloc[0]
        benchmark(svedala_data.references_to, sub_id)


class TestReferencesFrom:
    def test_returns_dataframe(self, svedala_data):
        terms = svedala_data[(svedala_data["KEY"] == "Type") & (svedala_data["VALUE"] == "Terminal")]
        term_id = terms["ID"].iloc[0]
        refs = svedala_data.references_from(term_id)
        assert isinstance(refs, pandas.DataFrame)
        assert len(refs) > 0


class TestReferencesSimple:
    def test_returns_dataframe(self, svedala_data):
        subs = svedala_data[(svedala_data["KEY"] == "Type") & (svedala_data["VALUE"] == "Substation")]
        sub_id = subs["ID"].iloc[0]
        refs = svedala_data.references_simple(sub_id)
        assert isinstance(refs, pandas.DataFrame)
        assert len(refs) > 0


class TestReferences:
    def test_returns_dataframe(self, svedala_data):
        subs = svedala_data[(svedala_data["KEY"] == "Type") & (svedala_data["VALUE"] == "Substation")]
        sub_id = subs["ID"].iloc[0]
        refs = svedala_data.references(sub_id)
        assert isinstance(refs, pandas.DataFrame)


# ── Filter functions ────────────────────────────────────────────────────────

class TestFilterByType:
    def test_returns_correct_type(self, svedala_data):
        filtered = triplets.rdf_parser.filter_by_type(svedala_data, "ACLineSegment")
        assert isinstance(filtered, pandas.DataFrame)
        assert len(filtered) > 0
        # All IDs in the result should be ACLineSegment IDs
        acl_ids = set(svedala_data[(svedala_data["KEY"] == "Type") & (svedala_data["VALUE"] == "ACLineSegment")]["ID"])
        assert set(filtered["ID"].unique()).issubset(acl_ids)

    @pytest.mark.benchmark(group="tools-filter")
    def test_benchmark(self, benchmark, svedala_data):
        benchmark(triplets.tools.filter_triplets_by_type, svedala_data, "ACLineSegment")


class TestFilterByTriplet:
    def test_returns_dataframe(self, svedala_data):
        filter_df = pandas.DataFrame({
            "ID": [svedala_data["ID"].iloc[10]],
            "KEY": [svedala_data["KEY"].iloc[10]],
            "VALUE": [svedala_data["VALUE"].iloc[10]],
        })
        filtered = triplets.rdf_parser.filter_by_triplet(svedala_data, filter_df)
        assert isinstance(filtered, pandas.DataFrame)
        assert len(filtered) > 0


class TestFilterByValue:
    def test_summary_has_match_and_type(self, svedala_data):
        # match on an object's name; summary = the match row + that object's Type row
        name = svedala_data[svedala_data["KEY"] == "IdentifiedObject.name"]["VALUE"].iloc[0]
        out = svedala_data.filter_triplets_by_value(name)
        matched_ids = set(svedala_data[svedala_data["VALUE"] == name]["ID"])
        assert set(out["ID"].unique()).issubset(matched_ids)
        assert set(out["KEY"]) >= {"IdentifiedObject.name", "Type"}

    def test_type_row_sorts_first_within_id(self, svedala_data):
        name = svedala_data[svedala_data["KEY"] == "IdentifiedObject.name"]["VALUE"].iloc[0]
        out = svedala_data.filter_triplets_by_value(name)
        for _id, group in out.groupby("ID", sort=False):
            assert group["KEY"].iloc[0] == "Type"

    def test_detailed_returns_all_triplets_of_matched_objects(self, svedala_data):
        name = svedala_data[svedala_data["KEY"] == "IdentifiedObject.name"]["VALUE"].iloc[0]
        matched_ids = set(svedala_data[svedala_data["VALUE"] == name]["ID"])
        out = svedala_data.filter_triplets_by_value(name, detailed=True)
        expected = svedala_data[svedala_data["ID"].isin(matched_ids)]
        assert len(out) == len(expected)
        assert set(out["ID"].unique()) == matched_ids

    def test_no_match_returns_empty(self, svedala_data):
        out = svedala_data.filter_triplets_by_value("NoSuchValue__zzz")
        assert isinstance(out, pandas.DataFrame)
        assert len(out) == 0


# ── Mutate functions ────────────────────────────────────────────────────────

class TestSetValueAtKey:
    def test_modifies_data(self, svedala_eq):
        data = svedala_eq.copy()
        data.set_value_at_key("Model.description", "test_value")
        modified = data[data["KEY"] == "Model.description"]["VALUE"]
        if len(modified) > 0:
            assert all(v == "test_value" for v in modified.values)


class TestSetValueAtKeyAndID:
    def test_modifies_specific_row(self, svedala_data):
        data = svedala_data.copy()
        target = data[(data["KEY"] == "Type") & (data["VALUE"] == "Substation")].iloc[0]
        data.set_value_at_key_and_id("Type", "TestType", target["ID"])
        modified = data[(data["ID"] == target["ID"]) & (data["KEY"] == "Type")]
        assert modified["VALUE"].iloc[0] == "TestType"


class TestUpdateTripletFromTriplet:
    def test_update(self, svedala_eq):
        data = svedala_eq.copy()
        update = pandas.DataFrame({
            "ID": [data["ID"].iloc[5]],
            "KEY": [data["KEY"].iloc[5]],
            "VALUE": ["UPDATED_VALUE"],
            "INSTANCE_ID": [data["INSTANCE_ID"].iloc[5]],
        })
        result = data.update_triplets_from_triplets(update)
        assert isinstance(result, pandas.DataFrame)


class TestUpdateTripletFromTableview:
    def test_update(self, svedala_data):
        tv = svedala_data.type_tableview("Substation", string_to_number=False)
        if tv is not None and len(tv) > 0:
            data = svedala_data.copy()
            result = data.update_triplets_from_tableview(tv)
            assert isinstance(result, pandas.DataFrame)


class TestRemoveTripletFromTriplet:
    def test_removes_rows(self, svedala_data):
        to_remove = svedala_data.head(5)[["ID", "KEY", "VALUE"]]
        original_len = len(svedala_data)
        result = triplets.rdf_parser.remove_triplet_from_triplet(svedala_data, to_remove)
        assert len(result) < original_len


# ── Transform functions ─────────────────────────────────────────────────────

class TestTripletToTableviews:
    def test_returns_dict(self, svedala_eq):
        tvs = triplets.rdf_parser.triplet_to_tableviews(svedala_eq)
        assert isinstance(tvs, dict)
        assert len(tvs) > 0
        for name, df in tvs.items():
            assert isinstance(df, pandas.DataFrame)

    def test_multivalue(self, svedala_eq):
        tvs = triplets.rdf_parser.triplet_to_tableviews(svedala_eq, multivalue=True)
        assert len(tvs) > 0


class TestTableviewsToTriplet:
    def test_roundtrip(self, svedala_eq):
        tvs = triplets.rdf_parser.triplet_to_tableviews(svedala_eq)
        result = triplets.rdf_parser.tableviews_to_triplet(tvs)
        assert isinstance(result, pandas.DataFrame)
        assert "ID" in result.columns
        assert "KEY" in result.columns
        assert "VALUE" in result.columns


class TestTableviewToTriplet:
    def test_returns_dataframe(self, svedala_data):
        tv = svedala_data.type_tableview("ACLineSegment", string_to_number=False)
        result = tv.tableview_to_triplets()
        assert isinstance(result, pandas.DataFrame)
        assert "ID" in result.columns
        assert "KEY" in result.columns
        assert "VALUE" in result.columns

    def test_multivalue(self, svedala_data):
        tv = svedala_data.type_tableview("FullModel", multivalue=True)
        result = tv.tableview_to_triplets(multivalue=True)
        assert isinstance(result, pandas.DataFrame)

    def test_polars_multivalue_roundtrip(self):
        """Polars multivalue decode: "['a', 'b']" cells explode back to one row each.

        Exercises the native (non-eval) list decoder, tolerant of spacing variation.
        """
        polars = pytest.importorskip("polars")
        from triplets.tools import polars_engine as pe
        # object 'm' has two 'tag' values (multi), 's' has one (collapses to a bare scalar)
        trip = polars.DataFrame({
            "ID":    ["m", "s", "m", "m", "s"],
            "KEY":   ["Type", "Type", "tag", "tag", "tag"],
            "VALUE": ["T", "T", "alpha", "beta", "solo"],
            "INSTANCE_ID": ["i"] * 5,
        })
        tv = pe.type_tableview(trip, "T", string_to_number=False, multivalue=True)
        back = pe.tableview_to_triplets(tv, multivalue=True)
        tags = back.filter(polars.col("KEY") == "tag").sort(["ID", "VALUE"])
        assert tags["VALUE"].to_list() == ["alpha", "beta", "solo"]


# ── Diff functions ──────────────────────────────────────────────────────────

class TestDiffBetweenTriplet:
    def test_returns_dataframe(self, svedala_eq):
        modified = svedala_eq.copy()
        modified.iloc[5, modified.columns.get_loc("VALUE")] = "CHANGED"
        diff = triplets.rdf_parser.diff_between_triplet(svedala_eq, modified)
        assert isinstance(diff, pandas.DataFrame)
        assert len(diff) > 0


class TestDiffBetweenInstance:
    def test_returns_dataframe(self, svedala_data):
        instances = svedala_data["INSTANCE_ID"].unique()
        if len(instances) >= 2:
            diff = svedala_data.diff_triplets_by_instance(instances[0], instances[1])
            assert isinstance(diff, pandas.DataFrame)


class TestPrintTripletDiff:
    def test_runs_without_error(self, svedala_eq):
        # Create modified copy using loc to avoid categorical setitem issues
        modified = svedala_eq.copy()
        # Use a row with plain string VALUE (not categorical)
        idx = modified.index[5]
        modified.at[idx, "VALUE"] = str(modified.at[idx, "VALUE"]) + "_CHANGED"
        triplets.rdf_parser.print_triplet_diff(svedala_eq, modified)


# ── Deprecated tools aliases (renamed in 0.1) ───────────────────────────────

class TestToolsDeprecatedAliases:
    def test_module_alias_warns_and_works(self, svedala_data):
        with pytest.warns(DeprecationWarning, match="filter_triplets_by_type"):
            result = triplets.tools.filter_by_type(svedala_data, "ACLineSegment")
        assert len(result) > 0

    def test_dataframe_method_alias_warns(self, svedala_data):
        with pytest.warns(DeprecationWarning, match="set_value_at_key"):
            svedala_data.copy().set_VALUE_at_KEY("Model.description", "x")

    def test_accessor_alias_warns(self, svedala_data):
        with pytest.warns(DeprecationWarning, match="filter_triplets_by_type"):
            result = svedala_data.triplets.filter_by_type("ACLineSegment")
        assert len(result) > 0

    def test_all_aliases_resolve(self):
        for old_name, new_name in triplets.tools.DEPRECATED_ALIASES.items():
            assert callable(getattr(triplets.tools, old_name)), old_name
            assert callable(getattr(triplets.tools, new_name)), new_name


class TestTripletsStringInvariant:
    """ID/KEY/VALUE are always strings or null — never mixed with numbers (issue #55)."""

    def test_pandas_roundtrip_drops_empty_cells(self):
        """An empty tableview cell yields no triplet (faithful inverse), never a 'nan' string."""
        tableview = pandas.DataFrame(
            {"ID": ["a", "b"], "Type": ["T", "T"], "x.y": ["1", None]}
        ).set_index("ID")
        trip = triplets.tools.tableview_to_triplets(tableview, engine="pandas")
        hole = trip[(trip["ID"] == "b") & (trip["KEY"] == "x.y")]
        assert hole.empty                             # empty cell -> no triplet, not a "nan" row
        assert all(isinstance(v, str) for v in trip["VALUE"])   # every VALUE present and a string
        assert "nan" not in set(trip["VALUE"])

    def test_instance_id_stamped(self):
        """instance_id stamps an INSTANCE_ID column, mirroring update_triplets_from_tableview."""
        tableview = pandas.DataFrame(
            {"ID": ["a"], "Type": ["T"], "x.y": ["1"]}
        ).set_index("ID")
        trip = triplets.tools.tableview_to_triplets(tableview, instance_id="inst-1", engine="pandas")
        assert (trip["INSTANCE_ID"] == "inst-1").all()

    def test_pandas_roundtrip_stringifies_numbers(self, svedala_eq):
        tableview = svedala_eq.tableview_by_type("ACLineSegment", string_to_number=True)
        trip = triplets.tools.tableview_to_triplets(tableview, engine="pandas")
        non_null = trip["VALUE"].dropna()
        assert all(isinstance(v, str) for v in non_null)

    @pytest.mark.parametrize("engine", ["pandas", "polars"])
    def test_set_value_int_becomes_string(self, engine):
        frame = pandas.DataFrame({"ID": ["a"], "KEY": ["k"], "VALUE": ["old"], "INSTANCE_ID": ["i"]})
        if engine == "polars":
            polars = pytest.importorskip("polars")
            data = polars.from_pandas(frame)
            result = triplets.tools.set_value_at_key(data, "k", 42)
            assert result["VALUE"][0] == "42"
        else:
            triplets.tools.set_value_at_key(frame, "k", 42)
            assert frame["VALUE"].iloc[0] == "42"

    @pytest.mark.parametrize("engine", ["pandas", "polars"])
    def test_set_value_none_stays_null(self, engine):
        frame = pandas.DataFrame({"ID": ["a"], "KEY": ["k"], "VALUE": ["old"], "INSTANCE_ID": ["i"]})
        if engine == "polars":
            polars = pytest.importorskip("polars")
            data = polars.from_pandas(frame)
            result = triplets.tools.set_value_at_key(data, "k", None)
            assert result["VALUE"][0] is None         # not the string "None"
        else:
            triplets.tools.set_value_at_key(frame, "k", None)
            assert pandas.isna(frame["VALUE"].iloc[0])


class TestConvenienceAliases:
    """First-class aliases (no deprecation) that group functions by prefix for IDE autocomplete."""

    def test_aliases_are_same_function(self):
        for alias, target in triplets.tools.ALIASES.items():
            assert getattr(triplets.tools, alias) is getattr(triplets.tools, target), alias

    def test_aliases_work_without_warning(self, svedala_data):
        import warnings as warnings_module
        with warnings_module.catch_warnings():
            warnings_module.simplefilter("error", DeprecationWarning)
            counts = svedala_data.get_types_count()
            tv = svedala_data.tableview_by_type("ACLineSegment")
            accessor_tv = svedala_data.triplets.tableview_by_type("ACLineSegment")
        assert counts == svedala_data.types_dict()
        assert len(tv) == len(accessor_tv)


# ── Export functions ────────────────────────────────────────────────────────

class TestExportToExcel:
    @pytest.fixture(autouse=True)
    def _require_openpyxl(self):
        pytest.importorskip("openpyxl")

    def test_export_to_memory(self, svedala_eq):
        result = svedala_eq.export_to_excel(export_to_memory=True)
        assert result is not None
        if isinstance(result, list):
            assert len(result) > 0
            assert hasattr(result[0], 'read')
        else:
            assert hasattr(result, 'read')

    def test_export_single_file(self, svedala_eq):
        result = svedala_eq.export_to_excel(
            export_to_memory=True,
            single_file=True,
            filename="test.xlsx"
        )
        assert hasattr(result, 'read')
        assert result.name == "test.xlsx"

    @pytest.mark.benchmark(group="tools-export")
    def test_benchmark(self, benchmark, svedala_eq):
        benchmark(svedala_eq.export_to_excel, export_to_memory=True, single_file=True)


class TestExportToCsv:
    def test_export_to_memory(self, svedala_eq):
        result = svedala_eq.export_to_csv(export_to_memory=True)
        assert isinstance(result, list)
        assert len(result) > 0
        assert hasattr(result[0], 'read')


LEXICAL = ["1.0", "0.10", "1e3", "007", "522000000.0", "-0"]   # a column of numbers only


def _lexical_frame():
    rows = [(f"id{i}", key, value, "i1") for i, text in enumerate(LEXICAL)
            for key, value in (("Type", "ParameterValue"), ("ParameterValue.value", text))]
    return pandas.DataFrame(rows, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])


@pytest.mark.parametrize("fmt", ["excel", "csv"])
def test_spreadsheet_export_keeps_the_value_text(fmt):
    """A number is a cell with the VALUE text, so the spreadsheet → CIM direction writes it back unchanged."""
    import io
    from triplets.tools import tableviews_to_triplets
    if fmt == "excel":
        pytest.importorskip("openpyxl")
        file = triplets.export.export_to_excel(_lexical_frame(), export_to_memory=True, single_file=True)
        table = pandas.read_excel(file, sheet_name="ParameterValue", index_col=0, dtype=str)
    else:
        (file,) = triplets.export.export_to_csv(_lexical_frame(), export_to_memory=True, single_file=True)
        table = pandas.read_csv(io.BytesIO(file.getvalue()), index_col=0, dtype=str)
    assert table["ParameterValue.value"].tolist() == LEXICAL
    back = tableviews_to_triplets({"ParameterValue": table})
    assert back.loc[back["KEY"] == "ParameterValue.value", "VALUE"].tolist() == LEXICAL


@pytest.mark.parametrize("flavor", ["pandas", "polars"])
def test_triplets_to_tableviews_string_to_number(flavor):
    data = _lexical_frame() if flavor == "pandas" else pytest.importorskip("polars").from_pandas(_lexical_frame())
    values = lambda views: list(views["ParameterValue"]["ParameterValue.value"])  # noqa: E731
    assert values(triplets.tools.triplets_to_tableviews(data)) == [1.0, 0.1, 1000.0, 7.0, 522000000.0, 0.0]
    assert values(triplets.tools.triplets_to_tableviews(data, string_to_number=False)) == LEXICAL
    with pytest.raises(TypeError):                                # keyword only: the second position is multivalue
        triplets.tools.triplets_to_tableviews(data, False, False)


def test_tableviews_signatures_agree():
    """pandas, polars and DuckDB: multivalue, then string_to_number and sort as keywords;
    every tableview function takes the sort keyword."""
    import inspect
    from triplets.tools import duckdb_engine, pandas_engine, polars_engine
    for engine in (pandas_engine, polars_engine, duckdb_engine):
        parameters = inspect.signature(engine.triplets_to_tableviews).parameters
        assert list(parameters)[-3:] == ["multivalue", "string_to_number", "sort"]
        assert parameters["string_to_number"].kind is inspect.Parameter.KEYWORD_ONLY
        for function in (engine.triplets_to_tableviews, engine.type_tableview, engine.key_tableview, engine.id_tableview):
            assert inspect.signature(function).parameters["sort"].kind is inspect.Parameter.KEYWORD_ONLY


def _typed_objects():
    """Z: 3 objects, B and A: 2 each (B first in the data), C: 1; z1 is re-declared in a second instance."""
    rows = [(f"{name.lower()}{n}", key, value, "eq") for name, count in (("B", 2), ("C", 1), ("A", 2), ("Z", 3))
            for n in range(count) for key, value in (("Type", name), ("IdentifiedObject.name", f"{name}{n}"))]
    return pandas.DataFrame(rows + [("z1", "Type", "Z", "ssh")], columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])


@pytest.mark.parametrize("flavor", ["pandas", "pandas_categorical", "polars", "polars_categorical", "duckdb"])
def test_types_dict_order_is_count_then_name(flavor):
    """Most objects first, ties by type name (not category order), on every engine (#267)."""
    data = _typed_objects()
    if flavor == "pandas_categorical":
        data = data.astype({"VALUE": pandas.CategoricalDtype(sorted(data["VALUE"].unique(), reverse=True))})   # B before A
    elif flavor.startswith("polars"):
        polars = pytest.importorskip("polars")
        data = polars.from_pandas(data)
        if flavor == "polars_categorical":
            data = data.with_columns(polars.col("VALUE").cast(polars.Categorical))
    elif flavor == "duckdb":
        connection = pytest.importorskip("duckdb").connect()
        connection.register("_rows", data)
        connection.execute("CREATE TABLE triplets AS SELECT * FROM _rows")
        data = connection
    types = data.types_dict() if flavor == "duckdb" else triplets.tools.types_dict(data)
    assert [(name, count) for name, count in types.items() if count] == [("Z", 3), ("A", 2), ("B", 2), ("C", 1)]


@pytest.mark.parametrize("multivalue", [False, True])
@pytest.mark.parametrize("flavor", ["pandas", "polars"])
def test_triplets_to_tableviews_in_types_dict_order(flavor, multivalue):
    """The tableviews come in types_dict order, each the type's type_tableview: an object
    with two types is in both, a repeated KEY is one value or a list (#266, #267)."""
    rows = _typed_objects()
    rows = pandas.concat([rows, pandas.DataFrame([("a0", "Type", "C", "eq"), ("a0", "IdentifiedObject.name", "A0-b", "ssh")],
                                                 columns=rows.columns)], ignore_index=True)
    data = rows if flavor == "pandas" else pytest.importorskip("polars").from_pandas(rows)
    views = triplets.tools.triplets_to_tableviews(data, multivalue=multivalue, string_to_number=False)
    assert list(views) == ["Z", "A", "B", "C"]
    for name, view in views.items():
        expected = triplets.tools.type_tableview(data, name, string_to_number=False, multivalue=multivalue)
        assert view.equals(expected)
    assert len(views["C"]) == 2                              # c0, and a0 as a C too


@pytest.mark.parametrize("flavor", ["pandas", "polars"])
@pytest.mark.parametrize("fmt", ["excel", "csv"])
def test_spreadsheet_export_per_instance(fmt, flavor):
    """One export per instance (its Distribution label names the file) keeps the VALUE
    text; string_to_number=True writes number cells instead."""
    import io
    data = pandas.concat([_lexical_frame(), pandas.DataFrame(
        [("d1", "Type", "Distribution", "i1"), ("d1", "label", "model.xml", "i1")], columns=_lexical_frame().columns)])
    if flavor == "polars":
        data = pytest.importorskip("polars").from_pandas(data)

    def column(**options):
        if fmt == "excel":
            pytest.importorskip("openpyxl")
            (file,) = triplets.export.export_to_excel(data, export_to_memory=True, **options)
            assert file.name == "model.xlsx"
            return pandas.read_excel(file, sheet_name="ParameterValue", index_col=0, dtype=object)["ParameterValue.value"]
        files = {file.name: file for file in triplets.export.export_to_csv(data, export_to_memory=True, **options)}
        return pandas.read_csv(io.BytesIO(files["model_ParameterValue.csv"].getvalue()), index_col=0,
                               dtype=str)["ParameterValue.value"]
    assert column().tolist() == LEXICAL
    numbers = column(string_to_number=True)
    assert [float(value) for value in numbers] == [1.0, 0.1, 1000.0, 7.0, 522000000.0, 0.0]
    assert numbers.tolist() != LEXICAL and (fmt == "csv" or not any(isinstance(value, str) for value in numbers))


# CIM XML export engines; cython_pugixml skipped when the extension is not built
CIMXML_ENGINES = ["python_lxml", "cython_pugixml"]


def require_cimxml_engine(engine):
    if engine == "cython_pugixml":
        pytest.importorskip("triplets.export.cimxml_cython_pugixml")


class TestExportToCimxml:
    @pytest.mark.parametrize("engine", CIMXML_ENGINES)
    def test_export_to_memory(self, svedala_eq, engine):
        require_cimxml_engine(engine)
        from triplets.export_schema import schemas
        result = svedala_eq.export_to_cimxml(
            rdf_map=schemas.ENTSOE_CGMES_2_4_15_552_ED1,
            export_type="xml_per_instance",
            export_to_memory=True,
            engine=engine,
        )
        assert isinstance(result, list)
        assert len(result) > 0

    @pytest.mark.parametrize("engine", CIMXML_ENGINES)
    def test_numeric_values_export(self, svedala_eq, engine):
        """Non-string VALUEs (e.g. numbers from edited tableviews) must export — issue #50."""
        require_cimxml_engine(engine)
        from triplets.export_schema import schemas
        data = svedala_eq.copy()
        data["VALUE"] = data["VALUE"].astype(object)
        data.loc[data["KEY"] == "Conductor.length", "VALUE"] = 42
        data.loc[data["KEY"] == "ACLineSegment.r", "VALUE"] = 1.5

        result = data.export_to_cimxml(
            rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1,
            export_type="xml_per_instance",
            export_to_memory=True,
            engine=engine,
        )
        result[0].seek(0)
        reimported = pandas.read_RDF([result[0]])
        lengths = reimported[reimported["KEY"] == "Conductor.length"]["VALUE"].astype(str).unique()
        assert list(lengths) == ["42"]

    def test_missing_columns_raise(self, svedala_eq, tmp_path):
        broken = svedala_eq.rename(columns={"VALUE": "VAL"})
        with pytest.raises(ValueError, match="missing columns.*VALUE"):
            broken.export_to_cimxml(export_to_memory=True)
        with pytest.raises(ValueError, match="missing columns.*VALUE"):
            triplets.export.export_to_nquads(broken, str(tmp_path / "x.nq"))

    def test_polars_input_exports(self, svedala_eq):
        """Polars input converts to pandas at the orchestrator and exports.

        Note: the mixed string/int VALUE problem from issue #50 cannot occur
        with polars input — polars columns are strictly typed, so a mixed
        object VALUE column is rejected at frame construction already.
        """
        polars = pytest.importorskip("polars")
        from triplets.export_schema import schemas
        result = polars.from_pandas(svedala_eq).triplets.export_to_cimxml(
            rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1,
            export_type="xml_per_instance",
            export_to_memory=True,
        )
        result[0].seek(0)
        reimported = pandas.read_RDF([result[0]])
        assert reimported.get_types_count()["ACLineSegment"] == svedala_eq.get_types_count()["ACLineSegment"]

    def test_duckdb_input_exports(self, svedala_eq, tmp_path):
        """DuckDB exports fetch the triplets table into pandas and export.

        As with polars, DuckDB columns are strictly typed (VALUE is VARCHAR),
        so the mixed string/int case from issue #50 cannot occur here.
        """
        duckdb = pytest.importorskip("duckdb")
        from triplets.export_schema import schemas
        con = duckdb.connect()
        con.register("source", svedala_eq)
        con.execute("CREATE TABLE triplets AS SELECT * FROM source")

        result = con.export_to_cimxml(
            rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1,
            export_type="xml_per_instance",
            export_to_memory=True,
        )
        result[0].seek(0)
        reimported = pandas.read_RDF([result[0]])
        assert reimported.get_types_count()["ACLineSegment"] == svedala_eq.get_types_count()["ACLineSegment"]

    def test_datatypes_flag(self, svedala_eq):
        """datatypes=True annotates literals with rdf:datatype like the nquads export."""
        from triplets.export_schema import schemas
        result = svedala_eq.export_to_cimxml(
            rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1,
            export_type="xml_per_instance",
            export_to_memory=True,
            datatypes=True,
        )
        xml = result[0].getvalue().decode()
        assert 'rdf:datatype="http://www.w3.org/2001/XMLSchema#float"' in xml
        # xsd:string keys stay unannotated (RDF 1.1 default)
        assert 'IdentifiedObject.name rdf:datatype' not in xml

        # typed output still reimports identically
        result[0].seek(0)
        reimported = pandas.read_RDF([result[0]])
        assert reimported.get_types_count()["ACLineSegment"] == svedala_eq.get_types_count()["ACLineSegment"]

    def test_engines_identical_with_datatypes(self, svedala_eq):
        """datatypes=True: both engines write the same rdf:datatype attributes, and rdflib
        reads each ED2 output as the graph of the N-Quads export (typed literals included)."""
        require_cimxml_engine("cython_pugixml")
        import collections
        import re
        rdflib = pytest.importorskip("rdflib")
        from rdflib.compare import isomorphic
        from triplets.export_schema import schemas
        rdf_map = schemas.ENTSOE_CGMES_3_0_0_552_ED2
        dataset = rdflib.Dataset()
        dataset.parse(triplets.export.export_to_nquads(svedala_eq, rdf_map=rdf_map, export_undefined=False,
                                                       export_to_memory=True), format="nquads")
        expected = rdflib.Graph()
        for subject, predicate, value, _ in dataset.quads((None, None, None, None)):
            expected.add((subject, predicate, value))

        attributes = {}
        for engine in CIMXML_ENGINES:
            xml = svedala_eq.export_to_cimxml(rdf_map=rdf_map, export_type="xml_per_instance",
                                              export_to_memory=True, engine=engine, datatypes=True)[0].getvalue()
            attributes[engine] = collections.Counter(re.findall(rb'rdf:datatype="([^"]+)"', xml))
            assert isomorphic(rdflib.Graph().parse(data=xml, format="xml"), expected), engine
        assert attributes["python_lxml"] == attributes["cython_pugixml"]
        assert attributes["cython_pugixml"][b"http://www.w3.org/2001/XMLSchema#float"] > 0

    def test_engines_produce_identical_output(self, svedala_eq):
        require_cimxml_engine("cython_pugixml")
        from triplets.export_schema import schemas
        outputs = {}
        for engine in CIMXML_ENGINES:
            result = svedala_eq.export_to_cimxml(
                rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1,
                export_type="xml_per_instance",
                export_to_memory=True,
                engine=engine,
            )
            outputs[engine] = pandas.read_RDF([result[0]])
        diff = triplets.tools.diff_triplets(outputs["python_lxml"], outputs["cython_pugixml"])
        # Distribution/NamespaceMap meta objects get fresh IDs per parse — exclude them
        meta_ids = set(diff[(diff["KEY"] == "Type") & diff["VALUE"].isin(["Distribution", "NamespaceMap"])]["ID"])
        real_diff = diff[~diff["ID"].isin(meta_ids) & (diff["KEY"] != "label")]
        assert len(real_diff) == 0, f"Engines differ:\n{real_diff.head(10)}"


class TestNquadsSchemaIRIs:
    """N-Quads class and enum IRIs follow schema namespaces; full URIs pass through."""

    CIM16 = "http://iec.ch/TC57/2013/CIM-schema-cim16#"

    def test_nquads_class_and_enum_use_schema_namespace(self):
        from triplets.export.nquads_utils import make_object
        from triplets.export_schema import schemas
        from triplets.iri import datatypes, load_rdf_map, namespaces, value_types
        rdf_map = load_rdf_map(schemas.ENTSOE_CGMES_2_4_15_552_ED1)
        maps = dict(namespaces=namespaces(rdf_map), value_types=value_types(rdf_map), datatypes=datatypes(rdf_map))
        class_iri = f"<{self.CIM16}ControlArea>"
        enum_iri = f"<{self.CIM16}ControlAreaTypeKind.Interchange>"
        assert make_object("Type", "ControlArea", **maps) == class_iri
        assert make_object("ControlArea.type", "ControlAreaTypeKind.Interchange", **maps) == enum_iri
        assert make_object("ControlArea.type", f"{self.CIM16}ControlAreaTypeKind.Interchange", **maps) == enum_iri

        data = pandas.DataFrame(
            [("ca", "Type", "ControlArea", "i"), ("ca", "ControlArea.type", "ControlAreaTypeKind.Interchange", "i")],
            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"],
        )
        buf = triplets.export.export_to_nquads(data, rdf_map=schemas.ENTSOE_CGMES_2_4_15_552_ED1, export_to_memory=True)
        text = buf.getvalue().decode()
        assert class_iri in text
        assert enum_iri in text
        buf.seek(0)
        back = triplets.parser.nquads.read_nquads(buf)
        assert set(back.loc[back["KEY"] == "Type", "VALUE"]) == {"ControlArea"}
        assert set(back.loc[back["KEY"] == "ControlArea.type", "VALUE"]) == {"ControlAreaTypeKind.Interchange"}


class TestNquadsNullGraph:
    """A null INSTANCE_ID writes an N-Triples line (no graph term) from both writers,
    and reads back as INSTANCE_ID None."""

    ROWS = [("a", "Type", "Breaker", None), ("a", "IdentifiedObject.name", "x", None),
            ("b", "Type", "Breaker", "inst")]

    def test_pandas_and_polars_agree(self):
        polars = pytest.importorskip("polars")
        frame = pandas.DataFrame(self.ROWS, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
        pandas_lines = triplets.export.export_to_nquads(frame, export_to_memory=True).getvalue().decode().splitlines()
        polars_lines = triplets.export.export_to_nquads(polars.from_pandas(frame), export_to_memory=True).getvalue().decode().splitlines()
        assert sorted(pandas_lines) == sorted(polars_lines)
        assert all("  " not in line for line in pandas_lines)
        assert pandas_lines[0].endswith("<http://triplets#Breaker> .")     # no schema: every name is undefined
        assert pandas_lines[2].endswith("<urn:uuid:inst> .")
        back = triplets.parser.nquads.read_nquads("\n".join(pandas_lines))
        assert back["INSTANCE_ID"].tolist()[:2] == [None, None] or back["INSTANCE_ID"].isna().tolist()[:2] == [True, True]
        assert back["INSTANCE_ID"].tolist()[2] == "inst"


class TestExportToNetworkx:
    def test_returns_graph(self, svedala_eq):
        networkx = pytest.importorskip("networkx")
        G = svedala_eq.export_to_networkx()
        assert isinstance(G, networkx.Graph)
        assert G.number_of_nodes() > 0


# ── Polars engine tests ─────────────────────────────────────────────────────

class TestPolarsMultivalue:
    """Test multivalue support in polars engine."""

    @pytest.fixture(scope="class")
    def pl_data(self):
        polars = pytest.importorskip("polars")
        if not SVEDALA_DIR.exists():
            pytest.skip(SKIP_REASON)
        return polars.read_rdf(SVEDALA_FILES)

    def test_type_tableview_multivalue(self, pl_data):
        from triplets.tools import polars_engine as pe
        tv = pe.type_tableview(pl_data, "FullModel", multivalue=True)
        assert tv is not None
        assert len(tv) > 0
        # DependentOn should be comma-separated for multi-value
        dep = tv["Model.DependentOn"][0]
        assert isinstance(dep, str)

    def test_type_tableview_multivalue_single_values(self, pl_data):
        import polars
        from triplets.tools import polars_engine as pe
        tv = pe.type_tableview(pl_data, "Substation", multivalue=True, string_to_number=False)
        assert tv is not None
        assert len(tv) > 0
        # Substation shouldn't have multi-values, so all should be plain strings
        for col in tv.columns:
            if col == "ID":
                continue
            assert tv[col].dtype == polars.Utf8 or tv[col].dtype == polars.String

    def test_type_tableview_parity_with_pandas(self, pl_data, svedala_data):
        """Polars multivalue and pandas multivalue should have same row count."""
        from triplets.tools import polars_engine as pe
        tv_pl = pe.type_tableview(pl_data, "ACLineSegment", multivalue=True, string_to_number=False)
        tv_pd = svedala_data.type_tableview("ACLineSegment", multivalue=True)
        assert len(tv_pl) == len(tv_pd)


class TestPolarsExportCsv:
    """Test CSV export via polars engine."""

    @pytest.fixture(scope="class")
    def pl_eq(self):
        polars = pytest.importorskip("polars")
        eq_file = SVEDALA_DIR / "20220615T2230Z__Svedala_EQ_1.xml"
        if not eq_file.exists():
            pytest.skip(SKIP_REASON)
        return polars.read_rdf([str(eq_file)])

    def test_csv_export_to_memory(self, pl_eq):
        result = triplets.export.export_to_csv(pl_eq, export_to_memory=True, single_file=True)
        assert isinstance(result, list)
        assert len(result) > 0
        assert hasattr(result[0], "read")

    def test_csv_export_multivalue(self, pl_eq):
        result = triplets.export.export_to_csv(pl_eq, export_to_memory=True, single_file=True, multivalue=True)
        assert isinstance(result, list)
        assert len(result) > 0


class TestPolarsExportNquads:
    """Test N-Quads export via polars engine."""

    @pytest.fixture(scope="class")
    def pl_eq(self):
        polars = pytest.importorskip("polars")
        eq_file = SVEDALA_DIR / "20220615T2230Z__Svedala_EQ_1.xml"
        if not eq_file.exists():
            pytest.skip(SKIP_REASON)
        return polars.read_rdf([str(eq_file)])

    def test_nquads_export(self, pl_eq, tmp_path):
        output = str(tmp_path / "test.nq")
        triplets.export.export_to_nquads(pl_eq, output)
        import os
        assert os.path.exists(output)
        with open(output) as f:
            lines = f.readlines()
        assert len(lines) == len(pl_eq)
        # Each line should be a valid N-Quad
        assert lines[0].endswith(" .\n")
        assert "<urn:uuid:" in lines[0]


class TestNquadsDatatypes:
    """With an export schema, literal attributes get xsd datatype annotations."""

    @pytest.fixture(scope="class")
    def nquads_lines(self, svedala_eq, tmp_path_factory):
        from triplets.export_schema import schemas
        output = str(tmp_path_factory.mktemp("nq") / "typed.nq")
        triplets.export.export_to_nquads(svedala_eq, output, rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1)
        with open(output) as f:
            return f.readlines()

    def test_numeric_literal_gets_datatype(self, nquads_lines):
        length_lines = [l for l in nquads_lines if "Conductor.length" in l]
        assert length_lines
        assert all('^^<http://www.w3.org/2001/XMLSchema#float>' in l for l in length_lines)

    def test_reference_keys_stay_iris(self, nquads_lines):
        # xsd:anyURI keys (e.g. Model.DependentOn) are references, not typed literals
        dep_lines = [l for l in nquads_lines if "Model.DependentOn" in l]
        assert dep_lines
        assert all("^^" not in l for l in dep_lines)

    def test_rdflib_parses_export(self, nquads_lines, tmp_path):
        rdflib = pytest.importorskip("rdflib")
        path = tmp_path / "validate.nq"
        path.write_text("".join(nquads_lines))

        dataset = rdflib.Dataset()
        dataset.parse(str(path), format="nquads")
        assert len(dataset) == len(nquads_lines)

        # typed literals round-trip through rdflib with the right python type
        length_predicate = rdflib.URIRef("http://iec.ch/TC57/CIM100#Conductor.length")
        lengths = [obj for _, _, obj, _ in dataset.quads((None, length_predicate, None, None))]
        assert lengths
        for literal in lengths:
            assert literal.datatype == rdflib.XSD.float
            assert isinstance(literal.toPython(), float)

    def test_references_resolve_within_dataset(self, svedala_eq, nquads_lines, tmp_path):
        """Every urn:uuid reference resolves to a subject — except the references
        the source data itself knows are dangling (boundary objects, other models)."""
        rdflib = pytest.importorskip("rdflib")
        from triplets import cgmes_tools

        path = tmp_path / "refs.nq"
        path.write_text("".join(nquads_lines))
        dataset = rdflib.Dataset()
        dataset.parse(str(path), format="nquads")

        subjects = set()
        uuid_objects = set()
        for s, _, o, _ in dataset.quads((None, None, None, None)):
            subjects.add(str(s))
            if isinstance(o, rdflib.URIRef) and str(o).startswith("urn:uuid:"):
                uuid_objects.add(str(o))
        unresolved = {o.removeprefix("urn:uuid:") for o in uuid_objects - subjects}

        dangling = cgmes_tools.get_dangling_references(svedala_eq, detailed=True)
        known_dangling = set(dangling["VALUE_FROM"].astype(str))

        assert unresolved, "single EQ file must have boundary references"
        assert unresolved == unresolved & known_dangling, \
            f"references neither resolved nor known-dangling: {sorted(unresolved - known_dangling)[:5]}"

    def test_string_literal_stays_plain(self, nquads_lines):
        # xsd:string is the RDF 1.1 default — no annotation
        name_lines = [l for l in nquads_lines if "IdentifiedObject.name>" in l]
        assert name_lines
        assert all("^^" not in l for l in name_lines)

    def test_mrid_is_literal_not_reference(self, nquads_lines):
        # mRID is a string attribute by schema; the UUID heuristic must not turn it into a urn:uuid reference
        mrid_lines = [l for l in nquads_lines if "IdentifiedObject.mRID>" in l]
        assert mrid_lines
        for line in mrid_lines:
            obj = line.split("> ", 2)[2]  # object + graph part after subject and predicate
            assert obj.startswith('"'), line

    def test_without_schema_no_datatypes(self, svedala_eq, tmp_path):
        output = str(tmp_path / "untyped.nq")
        triplets.export.export_to_nquads(svedala_eq, output)
        with open(output) as f:
            content = f.read()
        assert "^^<" not in content

    def test_polars_engine_matches_pandas(self, svedala_eq, tmp_path):
        pytest.importorskip("polars")
        from triplets.export_schema import schemas
        outputs = {}
        for engine in ("pandas", "polars"):
            output = str(tmp_path / f"typed_{engine}.nq")
            triplets.export.export_to_nquads(svedala_eq, output, rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1, engine=engine)
            with open(output) as f:
                outputs[engine] = sorted(f.readlines())
        assert outputs["pandas"] == outputs["polars"]


# ── Roundtrip test (export CIM XML → reimport → compare) ────────────────────

class TestCimxmlRoundtrip:
    """Export Svedala EQ (CGMES 3.0) to CIM XML, reimport, verify data is identical."""

    @pytest.mark.parametrize("engine", CIMXML_ENGINES)
    def test_roundtrip_types_match(self, svedala_eq, engine):
        require_cimxml_engine(engine)
        from triplets.export_schema import schemas

        result = svedala_eq.export_to_cimxml(
            rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1,
            export_type="xml_per_instance",
            export_to_memory=True,
            engine=engine,
        )
        assert len(result) > 0
        result[0].seek(0)
        reimported = pandas.read_RDF([result[0]])

        # All object types should survive the roundtrip
        orig_types = set(svedala_eq.types_dict().keys()) - {"Distribution", "NamespaceMap"}
        reimp_types = set(reimported.types_dict().keys()) - {"Distribution", "NamespaceMap"}
        assert orig_types == reimp_types, f"Missing: {orig_types - reimp_types}, Extra: {reimp_types - orig_types}"

    @pytest.mark.parametrize("engine", CIMXML_ENGINES)
    def test_roundtrip_object_counts_match(self, svedala_eq, engine):
        require_cimxml_engine(engine)
        from triplets.export_schema import schemas

        result = svedala_eq.export_to_cimxml(
            rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1,
            export_type="xml_per_instance",
            export_to_memory=True,
            engine=engine,
        )
        result[0].seek(0)
        reimported = pandas.read_RDF([result[0]])

        orig_td = svedala_eq.types_dict()
        reimp_td = reimported.types_dict()
        for type_name in orig_td:
            if type_name in ("Distribution", "NamespaceMap"):
                continue
            assert orig_td[type_name] == reimp_td.get(type_name, 0), \
                f"{type_name}: {orig_td[type_name]} -> {reimp_td.get(type_name, 0)}"

    @pytest.mark.parametrize("engine", CIMXML_ENGINES)
    def test_roundtrip_no_data_diff(self, svedala_eq, engine):
        require_cimxml_engine(engine)
        from triplets.export_schema import schemas

        result = svedala_eq.export_to_cimxml(
            rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1,
            export_type="xml_per_instance",
            export_to_memory=True,
            engine=engine,
        )
        result[0].seek(0)
        reimported = pandas.read_RDF([result[0]])

        # Diff excluding meta rows (Distribution, NamespaceMap have different IDs per parse)
        diff = triplets.tools.diff_triplets(svedala_eq, reimported)
        meta_ids = set()
        for meta_type in ("Distribution", "NamespaceMap"):
            ids = diff[
                (diff["KEY"].astype(str) == "Type") &
                (diff["VALUE"].astype(str) == meta_type)
            ]["ID"].astype(str).unique()
            meta_ids.update(ids)
        data_diff = diff[~diff["ID"].astype(str).isin(meta_ids)]
        assert len(data_diff) == 0, f"Data diff has {len(data_diff)} rows:\n{data_diff.head(10)}"


# ── DuckDB tools tests ──────────────────────────────────────────────────────

class TestDuckdbTools:
    """Test triplet tools operations via DuckDB monkey-patched connection."""

    @pytest.fixture(scope="class")
    def db(self):
        duckdb = pytest.importorskip("duckdb")
        import triplets
        if not SVEDALA_DIR.exists():
            pytest.skip(SKIP_REASON)
        data = duckdb.connect()
        data.read_rdf(SVEDALA_FILES)
        return data

    def test_types_dict(self, db):
        td = db.types_dict()
        assert isinstance(td, dict)
        assert "ACLineSegment" in td
        assert "Substation" in td

    def test_type_tableview(self, db):
        tv = db.type_tableview("Substation").df()
        assert len(tv) > 0
        assert "IdentifiedObject.name" in tv.columns

    def test_filter_triplets_exact(self, db):
        df = db.filter_triplets(KEY="Type", VALUE="Substation").df()
        assert len(df) > 0
        assert all(df["KEY"] == "Type")

    def test_filter_triplets_regex(self, db):
        df = db.filter_triplets(KEY="Model.*", regex=True).df()
        assert len(df) > 0

    def test_filter_by_type(self, db):
        df = db.filter_triplets_by_type("ACLineSegment").df()
        assert len(df) > 0

    def test_references_to(self, db):
        sub_id = db.filter_triplets(KEY="Type", VALUE="Substation").df()["ID"].iloc[0]
        df = db.references_to(sub_id).df()
        assert isinstance(df, pandas.DataFrame)

    # ── newly added tools ──────────────────────────────────────────────────

    @pytest.fixture
    def fresh_db(self):
        """Function-scoped connection — safe for the mutating tools."""
        duckdb = pytest.importorskip("duckdb")
        import triplets  # noqa: F401
        if not SVEDALA_DIR.exists():
            pytest.skip(SKIP_REASON)
        con = duckdb.connect()
        con.read_rdf(SVEDALA_FILES)
        return con

    def _acls_id(self, db):
        return db.filter_triplets(KEY="Type", VALUE="ACLineSegment").df()["ID"].iloc[0]

    def test_type_tableview_creates_named_view(self, fresh_db):
        # default view name == type name, re-queryable by name from the catalog
        rel = fresh_db.type_tableview("ACLineSegment")
        by_name = fresh_db.sql('SELECT COUNT(*) AS n FROM "ACLineSegment"').df()["n"].iloc[0]
        assert by_name == len(rel.df())
        views = [r[0] for r in fresh_db.execute(
            "SELECT view_name FROM duckdb_views() WHERE NOT internal").fetchall()]
        assert "ACLineSegment" in views
        # custom view name
        fresh_db.type_tableview("ACLineSegment", view_name="acls_view")
        assert fresh_db.sql("SELECT COUNT(*) AS n FROM acls_view").df()["n"].iloc[0] == by_name

    def test_tableview_view_reflects_base_mutation(self, fresh_db):
        # the view is lazy: mutating the base table shows through (and the
        # CREATE OR REPLACE TABLE mutation is not blocked by the dependent view)
        fresh_db.type_tableview("ACLineSegment")
        fresh_db.set_value_at_key("IdentifiedObject.name", "ZZZ")
        names = fresh_db.sql('SELECT DISTINCT "IdentifiedObject.name" AS n FROM "ACLineSegment"').df()["n"].tolist()
        assert names == ["ZZZ"]

    def test_key_tableview(self, db):
        tv = db.key_tableview("IdentifiedObject.name").df()
        assert len(tv) > 0
        assert "IdentifiedObject.name" in tv.columns

    def test_id_tableview(self, db):
        tv = db.id_tableview(self._acls_id(db)).df()
        assert len(tv) == 1

    def test_get_object_data(self, db):
        df = db.get_object_data(self._acls_id(db)).df()
        assert set(df.columns) == {"KEY", "VALUE"}
        assert (df["KEY"] == "Type").any()

    def test_get_namespace_map(self, db):
        namespace_map, xml_base = db.get_namespace_map()
        assert isinstance(namespace_map, dict)
        assert "Type" not in namespace_map

    def test_triplets_to_tableviews(self, db):
        views = db.triplets_to_tableviews()
        assert isinstance(views, dict)
        assert "ACLineSegment" in views
        assert len(views["ACLineSegment"].df()) > 0

    def test_references_from(self, db):
        df = db.references_from(self._acls_id(db)).df()
        assert isinstance(df, pandas.DataFrame)

    def test_references_simple_and_directional(self, db):
        ref = self._acls_id(db)
        assert "Type" in db.references_to_simple(ref).df().columns
        assert "Type" in db.references_from_simple(ref).df().columns
        assert len(db.references(ref).df()) > 0
        assert "ID" in db.references_simple(ref).df().columns

    def test_references_all(self, db):
        df = db.references_all().df()
        assert list(df.columns) == ["ID_FROM", "KEY", "ID_TO"]
        assert len(df) > 0

    def test_filter_triplets_by_triplets(self, db):
        acls = db.filter_triplets(KEY="Type", VALUE="ACLineSegment").df()
        df = db.filter_triplets_by_triplets(acls).df()
        assert set(df["ID"]) == set(acls["ID"])

    def test_diff_triplets(self, fresh_db):
        full = fresh_db.filter_triplets().df()
        diff = fresh_db.diff_triplets(full.head(50)).df()
        # identical-minus-subset → only left_only rows, count = total - 50
        assert (diff["_merge"] == "left_only").all()
        assert len(diff) == len(full) - 50

    def test_diff_triplets_by_instance(self, db):
        instances = db.filter_triplets().df()["INSTANCE_ID"].unique()
        df = db.diff_triplets_by_instance(instances[0], instances[1]).df()
        assert isinstance(df, pandas.DataFrame)

    def test_set_value_at_key_mutates_and_chains(self, fresh_db):
        ret = fresh_db.set_value_at_key("IdentifiedObject.name", "ZZZ")
        assert ret is fresh_db  # returns self for chaining
        names = fresh_db.filter_triplets(KEY="IdentifiedObject.name").df()["VALUE"].unique()
        assert list(names) == ["ZZZ"]

    def test_set_value_at_key_and_id(self, fresh_db):
        acls = self._acls_id(fresh_db)
        fresh_db.set_value_at_key_and_id("IdentifiedObject.name", "ONLY", acls)
        changed = fresh_db.filter_triplets(KEY="IdentifiedObject.name", VALUE="ONLY").df()
        assert len(changed) == 1 and changed["ID"].iloc[0] == acls

    def test_update_triplets_from_triplets(self, fresh_db):
        acls = self._acls_id(fresh_db)
        upd = pandas.DataFrame({"ID": [acls, "NEWID"],
                                "KEY": ["IdentifiedObject.name", "Type"],
                                "VALUE": ["UPDATED", "NewClass"]})
        fresh_db.update_triplets_from_triplets(upd)
        got = fresh_db.filter_triplets(ID=acls, KEY="IdentifiedObject.name").df()["VALUE"].iloc[0]
        assert got == "UPDATED"
        assert len(fresh_db.filter_triplets(ID="NEWID").df()) == 1

    def test_update_triplets_from_tableview(self, fresh_db):
        acls = self._acls_id(fresh_db)
        tv = fresh_db.type_tableview("ACLineSegment").df()
        tv["IdentifiedObject.name"] = "FROM_TV"
        fresh_db.update_triplets_from_tableview(tv)
        got = fresh_db.filter_triplets(ID=acls, KEY="IdentifiedObject.name").df()["VALUE"].iloc[0]
        assert got == "FROM_TV"

    def test_remove_triplets_from_triplets(self, fresh_db):
        before = len(fresh_db.filter_triplets().df())
        to_remove = fresh_db.filter_triplets(KEY="Type", VALUE="ACLineSegment").df()[["ID", "KEY", "VALUE"]]
        fresh_db.remove_triplets_from_triplets(to_remove)
        after = len(fresh_db.filter_triplets().df())
        assert before - after == len(to_remove)

    def test_tableview_to_triplets(self, fresh_db):
        fresh_db.execute(
            "CREATE TABLE tv AS SELECT * FROM ("
            "  PIVOT (SELECT d.ID, d.KEY, d.VALUE FROM triplets d "
            "         JOIN (SELECT DISTINCT ID FROM triplets WHERE KEY='Type' AND VALUE='ACLineSegment') t "
            "         ON d.ID = t.ID) ON KEY USING FIRST(VALUE) GROUP BY ID)")
        trip = fresh_db.tableview_to_triplets(table_name="tv").df()
        assert list(trip.columns) == ["ID", "KEY", "VALUE"]
        assert (trip["KEY"] == "Type").any()


# ── module dispatcher boundary errors ────────────────────────────────────────

class TestDispatchBoundary:
    """triplets.tools.<fn> rejects mismatched or unknown explicit engines."""

    @pytest.fixture()
    def tiny(self):
        return pandas.DataFrame({"ID": ["a"], "KEY": ["Type"],
                                 "VALUE": ["Breaker"], "INSTANCE_ID": ["i1"]})

    @pytest.fixture()
    def con(self, tiny):
        duckdb = pytest.importorskip("duckdb")
        con = duckdb.connect()
        con.register("_src", tiny)
        con.execute("CREATE TABLE triplets AS SELECT * FROM _src")
        return con

    def test_connection_routes_to_duckdb_engine(self, con):
        assert triplets.tools.types_dict(con) == {"Breaker": 1}

    def test_explicit_engine_mismatch(self, tiny, con):
        with pytest.raises(TypeError, match="the input is a pandas DataFrame"):
            triplets.tools.types_dict(tiny, engine="duckdb")
        with pytest.raises(TypeError, match="the input is a DuckDB connection"):
            triplets.tools.types_dict(con, engine="pandas")

    def test_unknown_engine(self, tiny):
        with pytest.raises(ValueError, match="Unknown tools engine: sqlite"):
            triplets.tools.types_dict(tiny, engine="sqlite")

    def test_surface_gap_raises_not_implemented(self, con):
        with pytest.raises(NotImplementedError, match="has no duckdb engine"):
            triplets.tools.tableviews_to_triplets({"T": con.sql("SELECT 1 AS ID")})


@pytest.mark.parametrize("multivalue", [False, True])
@pytest.mark.parametrize("flavor", ["pandas", "polars", "duckdb"])
def test_tableviews_sort_false_has_the_same_rows(flavor, multivalue):
    """Every tableview function: sort=True orders the rows by ID; sort=False gives the same rows."""
    ids = [f"t{n:03d}" for n in range(300)][::-1]            # 300 objects, data in reverse ID order
    rows = pandas.DataFrame([(id, key, value, "eq") for id in ids
                             for key, value in (("Type", "T"), ("IdentifiedObject.name", id), ("IdentifiedObject.name", "again"))],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    if flavor == "polars":
        data = pytest.importorskip("polars").from_pandas(rows)
    elif flavor == "duckdb":
        duckdb = pytest.importorskip("duckdb")
        data = duckdb.connect()
        data.execute("CREATE TABLE triplets AS SELECT * FROM rows")
    else:
        data = rows
    options = {"multivalue": multivalue} if flavor == "duckdb" else {"multivalue": multivalue, "string_to_number": False}
    calls = {"triplets_to_tableviews": lambda **sort: triplets.tools.triplets_to_tableviews(data, **options, **sort)["T"],
             "type_tableview": lambda **sort: triplets.tools.type_tableview(data, "T", **options, **sort),
             "key_tableview": lambda **sort: triplets.tools.key_tableview(data, "IdentifiedObject.name", **options, **sort),
             "id_tableview": lambda **sort: triplets.tools.id_tableview(data, ids, **options, **sort)}

    def frame(view):
        if flavor == "duckdb":
            return view.df()                                       # read now: DuckDB replaces a view by name
        return view.reset_index() if flavor == "pandas" else view.to_pandas()

    for name, call in calls.items():
        ordered = frame(call())
        unordered = frame(call(sort=False))
        assert list(ordered["ID"]) == sorted(ids), name
        if flavor != "pandas":                                    # the pandas pivot always sorts
            assert list(unordered["ID"]) != sorted(ids), name
        pandas.testing.assert_frame_equal(unordered.sort_values("ID", ignore_index=True), ordered, check_like=True)


def test_polars_tableview_null_and_categorical_key():
    """A null KEY is the "null" column, also with a Categorical KEY; a non-text KEY names its column."""
    polars = pytest.importorskip("polars")
    data = polars.DataFrame({"ID": ["a", "a", "a", "b"], "KEY": ["Type", None, "x", "Type"],
                             "VALUE": ["T", "v", None, "T"], "INSTANCE_ID": ["i"] * 4})
    for keys in (data, data.with_columns(polars.col("KEY").cast(polars.Categorical))):
        view = triplets.tools.type_tableview(keys, "T", string_to_number=False)
        assert view.columns == ["ID", "Type", "null", "x"]
        assert view.rows() == [("a", "T", "v", None), ("b", "T", None, None)]
    numbered = polars.DataFrame({"ID": ["a", "a", "b"], "KEY": [1, 2, 1], "VALUE": ["x", "y", "z"], "INSTANCE_ID": ["i"] * 3})
    assert triplets.tools.id_tableview(numbered, ["a", "b"], string_to_number=False).columns == ["ID", "1", "2"]
