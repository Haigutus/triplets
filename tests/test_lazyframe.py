"""A polars LazyFrame gives the result of the DataFrame it collects to, in every tool and
exporter (#300). cgmes functions: test_parity_cgmes_tools. Validation and SPARQL input: test_shacl_engines / test_schema_validation /
test_sparql."""
import pytest

polars = pytest.importorskip("polars")

import triplets
from polars.testing import assert_frame_equal
from triplets import cgmes_tools, export, tools

# polars warns when a lazy schema is resolved implicitly
pytestmark = pytest.mark.filterwarnings("error::polars.exceptions.PerformanceWarning")

COLUMNS = ["ID", "KEY", "VALUE", "INSTANCE_ID"]


def frame(*rows):
    return polars.DataFrame(rows, schema=COLUMNS, orient="row")


DATA = frame(
    ("h1", "Type", "FullModel", "i1"), ("h1", "Model.profile", "http://entsoe.eu/CIM/EquipmentCore/3/1", "i1"),
    ("n1", "Type", "NamespaceMap", "i1"), ("n1", "cim", "http://iec.ch/TC57/CIM100#", "i1"),
    ("b1", "Type", "Breaker", "i1"), ("b1", "IdentifiedObject.name", "B", "i1"),
    ("b1", "Equipment.EquipmentContainer", "v1", "i1"),
    ("v1", "Type", "VoltageLevel", "i1"), ("v1", "IdentifiedObject.name", "V", "i1"),
    ("b1", "Type", "Breaker", "i2"), ("b1", "IdentifiedObject.name", "B2", "i2"))
UPDATE = frame(("b1", "IdentifiedObject.name", "NEW", "i1"), ("v1", "Type", "VoltageLevel", "i1"))
VIEW = tools.type_tableview(DATA, "Breaker")
DIFF = tools.diff_triplets(DATA, UPDATE)

# tool → its first frame and other arguments
CALLS = {
    "type_tableview": (DATA, "Breaker"), "key_tableview": (DATA, "IdentifiedObject.name"),
    "id_tableview": (DATA, "b1"), "types_dict": (DATA,), "get_object_data": (DATA, "b1"),
    "get_namespace_map": (DATA,), "references_to": (DATA, "v1"), "references_from": (DATA, "b1"),
    "references": (DATA, "b1"), "references_all": (DATA,), "references_to_simple": (DATA, "v1"),
    "references_from_simple": (DATA, "b1"), "references_simple": (DATA, "b1"),
    "filter_triplets_by_type": (DATA, "Breaker"), "filter_triplets_by_triplets": (DATA, UPDATE),
    "filter_triplets": (DATA, None, "Type"), "filter_triplets_by_value": (DATA, "Breaker"),
    "set_value_at_key": (DATA, "IdentifiedObject.name", "Z"),
    "set_value_at_key_and_id": (DATA, "IdentifiedObject.name", "Z", "b1"),
    "triplets_to_tableviews": (DATA,), "tableview_to_triplets": (VIEW,), "tableviews_to_triplets": ({"Breaker": VIEW},),
    "update_triplets_from_triplets": (DATA, UPDATE), "update_triplets_from_tableview": (DATA, VIEW),
    "remove_triplets_from_triplets": (DATA, UPDATE), "diff_triplets": (DATA, UPDATE),
    "apply_triplets_diff": (DATA, DIFF), "rollback_triplets_diff": (DATA, DIFF),
    "diff_triplets_by_instance": (DATA, "i1", "i2"), "print_triplets_diff": (DATA, UPDATE), "content_hash": (DATA,),
}


# a LazyFrame in gives a LazyFrame out; the others return what they return for a DataFrame
STAYS_LAZY = {"filter_triplets", "filter_triplets_by_type", "filter_triplets_by_triplets", "filter_triplets_by_value",
              "set_value_at_key", "set_value_at_key_and_id", "tableview_to_triplets", "tableviews_to_triplets",
              "update_triplets_from_triplets", "update_triplets_from_tableview", "remove_triplets_from_triplets",
              "diff_triplets", "diff_triplets_by_instance"}
# no row order of their own (a full join, a unique, an unpivot), some not even for a DataFrame
ANY_ORDER = {"diff_triplets", "filter_triplets_by_value", "tableview_to_triplets", "tableviews_to_triplets",
             "update_triplets_from_tableview", "references_to_simple", "references_from_simple"}


def lazy(value):
    if isinstance(value, dict):
        return {key: lazy(item) for key, item in value.items()}
    return value.lazy() if isinstance(value, polars.DataFrame) else value


def assert_same(result, expected, ordered=False):
    if isinstance(result, polars.LazyFrame):
        result = result.collect()
    if isinstance(expected, polars.DataFrame):
        assert_frame_equal(result, expected, check_row_order=ordered, check_column_order=ordered)
    elif isinstance(expected, dict):
        assert set(result) == set(expected)
        for key in expected:
            assert_same(result[key], expected[key], ordered)
    elif isinstance(expected, tuple):
        for left, right in zip(result, expected, strict=True):
            assert_same(left, right, ordered)
    else:
        assert result == expected


def test_every_tool_is_called():
    assert set(CALLS) == set(tools.DISPATCHED)
    assert STAYS_LAZY | ANY_ORDER <= set(CALLS)


@pytest.mark.parametrize("name", CALLS)
def test_tool(name):
    """Any mix of lazy and collected frames; the result is lazy only for a lazy first frame
    given to a tool that keeps it lazy."""
    function, (data, *others) = getattr(tools, name), CALLS[name]
    expected = function(data, *others)
    for first, rest in ((lazy(data), others), (lazy(data), map(lazy, others)), (data, map(lazy, others))):
        result = function(first, *rest)
        assert_same(result, expected, ordered=name not in ANY_ORDER)
        if not isinstance(expected, (dict, tuple, int, str)):
            stays_lazy = name in STAYS_LAZY and first is not data
            assert isinstance(result, polars.LazyFrame if stays_lazy else polars.DataFrame)


def test_tableviews_of_both_kinds():
    views = tools.triplets_to_tableviews(DATA)
    mixed = {name: view.lazy() if number % 2 else view for number, (name, view) in enumerate(views.items())}
    assert_same(tools.tableviews_to_triplets(mixed), tools.tableviews_to_triplets(views))


def test_lazy_joins_keep_the_row_order():
    """A tableview takes the first VALUE of a repeated KEY, so a lazy result must keep its rows
    in place on every collect."""
    data = frame(("h1", "Type", "FullModel", "i1"), *(("h1", "Model.DependentOn", f"m{n}", "i1") for n in range(200)))
    other = frame(("x1", "Type", "Breaker", "i1"))
    for call in (lambda d: tools.update_triplets_from_triplets(d, other), lambda d: tools.filter_triplets_by_triplets(d, data),
                 lambda d: tools.remove_triplets_from_triplets(d, other), lambda d: tools.filter_triplets_by_type(d, "FullModel")):
        expected = call(data)
        for _ in range(10):
            assert_same(call(data.lazy()), expected, ordered=True)


def test_tool_keyword_arguments():
    result = tools.update_triplets_from_triplets(data=DATA.lazy(), update_data=UPDATE)
    assert_same(result, tools.update_triplets_from_triplets(DATA, UPDATE))


@pytest.mark.parametrize("name", ["export_to_csv", "export_to_nquads", "export_to_excel", "export_to_arrow",
                                  "export_to_networkx", "export_to_cimxml"])
def test_export(name):
    options = {} if name in ("export_to_arrow", "export_to_networkx") else {"export_to_memory": True}
    if name == "export_to_cimxml":
        options["export_type"] = "xml_per_instance"

    def content(data):
        result = getattr(export, name)(data, **options)
        if name == "export_to_arrow":
            return result.to_pylist()
        if name == "export_to_networkx":
            return sorted(result.edges)
        if name == "export_to_excel":         # a workbook holds its creation time
            import pandas
            return [{sheet: table.to_csv() for sheet, table in pandas.read_excel(file, sheet_name=None).items()}
                    for file in result]
        return [file.getvalue() for file in (result if isinstance(result, list) else [result])]

    assert content(DATA.lazy()) == content(DATA)


def test_cgmes_functions_by_header():
    """The two cgmes functions that take a schema; test_parity_cgmes_tools runs the others."""
    schema = triplets.export_schema.schemas.ENTSOE_CGMES_2_4_15_552_ED1
    assert cgmes_tools.declared_profiles(DATA.lazy(), schema) == cgmes_tools.declared_profiles(DATA, schema)
    result, expected = (cgmes_tools.validate_by_header(data, schema) for data in (DATA.lazy(), DATA))
    assert len(expected) and result.to_csv() == expected.to_csv()
