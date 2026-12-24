"""Tests for SHACL validation (triplets.validation): pyshacl reference engine,
compile-once IR, and the lexical-form datatype deviation."""
import os

import pytest

pytest.importorskip("rdflib")
pytest.importorskip("pyshacl")

import pandas
import triplets
from triplets import cgmes_tools  # noqa: F401 — triplets.cgmes_tools in the keyword tests

from pathlib import Path

from _parity import SVEDALA_DIR, SKIP_REASON

SVEDALA_EQ = str(SVEDALA_DIR / "20220615T2230Z__Svedala_EQ_1.xml")

# Inline shape (written to tmp) — deterministic, no committed shape files / external repo.
INLINE_SHAPE = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix cim: <http://iec.ch/TC57/CIM100#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .

cim:ACLineSegmentShape a sh:NodeShape ;
    sh:targetClass cim:ACLineSegment ;
    sh:property [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ;
                  sh:message "ACLineSegment must have a name" ] ;
    sh:property [ sh:path cim:Conductor.length ; sh:datatype xsd:float ;
                  sh:message "Conductor.length must be xsd:float" ] .
"""

# Real CGMES SHACL shapes from the test_data/CGMES-AP submodule (skip if not checked out).
CGMES_SHACL_DIR = Path(os.environ.get(
    "TRIPLETS_CGMES_SHACL",
    "test_data/CGMES-AP/CGMES/SHACL"))
CGMES_EQ_SHACL = CGMES_SHACL_DIR / "61970-301_Equipment-AP-Con-Complex-SHACL.ttl"


@pytest.fixture(scope="module")
def svedala_eq():
    if not Path(SVEDALA_EQ).exists():
        pytest.skip(SKIP_REASON)
    return pandas.read_RDF([SVEDALA_EQ])


@pytest.fixture(scope="module")
def shape_file(tmp_path_factory):
    path = tmp_path_factory.mktemp("shapes") / "inline.ttl"
    path.write_text(INLINE_SHAPE)
    return str(path)


def test_typed_data_conforms(svedala_eq, shape_file):
    """With rdf_map, Conductor.length is xsd:float → datatype constraint passes."""
    from triplets.export_schema import schemas
    violations = svedala_eq.validation.shacl.validate(shape_file, rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1,
                                                      rdf_map_scope="*",
                                           engine="reference", lexical=False)
    assert isinstance(violations, pandas.DataFrame)
    assert len(violations) == 0


def test_untyped_data_trips_datatype(svedala_eq, shape_file):
    """Without rdf_map, Conductor.length is a plain string → xsd:float violations."""
    violations = svedala_eq.validation.shacl.validate(shape_file, engine="reference", lexical=False)
    assert len(violations) > 0
    assert (violations["VIOLATION_TYPE"] == "sh:datatype").all()


def test_violations_columns(svedala_eq, shape_file):
    from triplets.validation.shacl_report import VIOLATION_COLUMNS
    violations = svedala_eq.validation.shacl.validate(shape_file)
    # canonical schema + the columns shacl.validate() stamps
    assert list(violations.columns) == VIOLATION_COLUMNS + ["INSTANCE_ID", "EXPECTED", "MESSAGE_SOURCE"]
    # focusNode stripped to bare UUID (no urn:uuid:)
    assert not violations["ID"].str.startswith("urn:uuid:").any()


def test_scope_excludes_out_of_scope_instances(svedala_eq, shape_file):
    """Scoping to an instance without ACLineSegments yields no violations."""
    instance = str(svedala_eq["INSTANCE_ID"].astype(str).iloc[0])
    in_scope = svedala_eq.validation.shacl.validate(shape_file, engine="reference", data_scope=[instance])
    assert len(in_scope) > 0  # the EQ instance has the ACLineSegments
    out_scope = svedala_eq.validation.shacl.validate(shape_file, engine="reference",
                                                     data_scope=["00000000-0000-0000-0000-000000000000"])
    assert len(out_scope) == 0


@pytest.mark.parametrize("flavor", ["pandas", "duckdb"])
def test_pyshacl_scope_equals_prefiltered_and_loads_only_the_scope(shape_file, monkeypatch, flavor):
    """data_scope=["a"] reports what the pre-filtered frame reports (a's
    nameless x3), and only instance a's rows reach the rdflib load — b's
    nameless x2 and its string length on x1 stay out of the data graph."""
    from triplets.validation import shacl_pyshacl
    rows = [("x1", "Type", "ACLineSegment", "a"), ("x1", "IdentifiedObject.name", "L1", "a"),
            ("x3", "Type", "ACLineSegment", "a"),
            ("x2", "Type", "ACLineSegment", "b"), ("x1", "Conductor.length", "long", "b")]
    frame = pandas.DataFrame(rows, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    data = frame
    if flavor == "duckdb":   # the scope is filtered SQL-side
        data = pytest.importorskip("duckdb").connect()
        data.register("_rows", frame)
        data.execute("CREATE TABLE triplets AS SELECT * FROM _rows")
    loaded = []
    load_dataset = shacl_pyshacl.load_dataset
    monkeypatch.setattr(shacl_pyshacl, "load_dataset",
                        lambda rows, **kwargs: loaded.append(set(rows["INSTANCE_ID"])) or load_dataset(rows, **kwargs))

    key = ["ID", "KEY", "VALUE", "VIOLATION_TYPE", "SOURCE_SHAPE", "SEVERITY"]
    scoped = triplets.validation.shacl.validate(data, shape_file, engine="pyshacl", data_scope=["a"])
    prefiltered = triplets.validation.shacl.validate(frame[frame["INSTANCE_ID"] == "a"], shape_file, engine="pyshacl")
    assert loaded == [{"a"}, {"a"}]
    assert list(scoped["ID"]) == ["x3"]
    assert scoped[key].sort_values(key).reset_index(drop=True).equals(
        prefiltered[key].sort_values(key).reset_index(drop=True))
    assert len(triplets.validation.shacl.validate(frame, shape_file, engine="pyshacl")) > 0   # b's rows do trip


# ── lexical-form datatype deviation (documented divergence from pyshacl) ──────
@pytest.fixture(scope="module")
def lexical_data():
    """Hand-built triplets: one canonical float, one integer-form float, one broken value."""
    rows = [
        ("a1", "Type", "ACLineSegment", "eq"), ("a1", "IdentifiedObject.name", "L1", "eq"),
        ("a1", "Conductor.length", "10.5", "eq"),
        ("a2", "Type", "ACLineSegment", "eq"), ("a2", "IdentifiedObject.name", "L2", "eq"),
        ("a2", "Conductor.length", "1", "eq"),
        ("a3", "Type", "ACLineSegment", "eq"), ("a3", "IdentifiedObject.name", "L3", "eq"),
        ("a3", "Conductor.length", "abc", "eq"),
    ]
    return pandas.DataFrame(rows, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])


def test_lexical_two_levels(lexical_data, shape_file):
    """"abc" → sh:datatype Violation; "1" under xsd:float → triplets:lexicalForm Warning."""
    violations = triplets.validation.shacl.validate(lexical_data, shape_file, engine="pandas")
    by_value = violations.set_index("VALUE")
    assert by_value.loc["abc", "VIOLATION_TYPE"] == "sh:datatype"
    assert by_value.loc["abc", "SEVERITY"] == "Violation"
    assert by_value.loc["1", "VIOLATION_TYPE"] == "triplets:lexicalForm"
    assert by_value.loc["1", "SEVERITY"] == "Warning"
    assert "10.5" not in by_value.index


def test_lexical_supplements_pyshacl(lexical_data, shape_file):
    """Default shacl.validate(): pyshacl report + lexical findings, no duplicate rows."""
    from triplets.export_schema import schemas
    violations = triplets.validation.shacl.validate(lexical_data, shape_file,
                                              rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1, rdf_map_scope="*")
    # pyshacl accepts both "1" and "abc"... "abc"^^xsd:float is ill-typed → sh:datatype;
    # "1" passes pyshacl but the lexical check reports it as a Warning.
    assert (violations.loc[violations["VALUE"] == "1", "VIOLATION_TYPE"] == "triplets:lexicalForm").all()
    assert len(violations.loc[violations["VALUE"] == "1"]) == 1
    assert (violations.loc[violations["VALUE"] == "abc", "VIOLATION_TYPE"] == "sh:datatype").all()
    duplicated = violations.duplicated(subset=["ID", "KEY", "VALUE", "VIOLATION_TYPE"])
    assert not duplicated.any()


@pytest.mark.parametrize("engine", ["pandas", "polars", "duckdb", "pyshacl"])
def test_lexical_false_drops_lexical_form(lexical_data, shape_file, engine):
    """lexical=False: no triplets:lexicalForm rows, every other finding unchanged."""
    if engine in ("polars", "duckdb"):
        pytest.importorskip(engine)
    from triplets.export_schema import schemas

    def findings(**kwargs):
        violations = triplets.validation.shacl.validate(lexical_data, shape_file, engine=engine,
                                                        rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1,
                                                        rdf_map_scope="*", **kwargs)
        columns = ["ID", "KEY", "VALUE", "VIOLATION_TYPE", "SOURCE_SHAPE", "SEVERITY"]
        return set(violations[columns].itertuples(index=False, name=None))

    default, pure = findings(), findings(lexical=False)
    lexical = {row for row in default if row[3] == "triplets:lexicalForm"}
    assert {(row[2], row[5]) for row in lexical} == {("1", "Warning")}
    assert pure == default - lexical
    assert {row[2] for row in pure if row[3] == "sh:datatype"} == {"abc"}


NESTED_DATATYPE_SHAPE = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix cim: <http://iec.ch/TC57/CIM100#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .

cim:NestedLengthShape a sh:NodeShape ;
    sh:targetClass cim:ACLineSegment ;
    sh:and ( [ sh:property [ sh:path cim:Conductor.length ; sh:datatype xsd:float ] ] ) .
"""


@pytest.mark.parametrize("engine", ["pandas", "polars", "duckdb"])
def test_lexical_false_nested(lexical_data, tmp_path, engine):
    """lexical=False reaches the nested datatype checks (the pandas fallback of
    polars/duckdb): only the segment holding the invalid value fails the sh:and."""
    if engine != "pandas":
        pytest.importorskip(engine)
    path = tmp_path / "nested.ttl"
    path.write_text(NESTED_DATATYPE_SHAPE)
    violations = triplets.validation.shacl.validate(lexical_data, str(path), engine=engine, lexical=False)
    assert set(zip(violations["ID"], violations["VIOLATION_TYPE"])) == {("a3", "sh:and")}


def test_lexical_polars_input(lexical_data, shape_file):
    polars = pytest.importorskip("polars")
    violations = triplets.validation.shacl.validate(polars.from_pandas(lexical_data), shape_file,
                                              engine="pandas")
    assert (violations["VALUE"] == "1").any()


@pytest.mark.performance
@pytest.mark.skipif(not os.environ.get("TRIPLETS_SLOW_TESTS"),
                    reason="pyshacl on the full complex CGMES SHACL takes >10 min — set TRIPLETS_SLOW_TESTS=1")
@pytest.mark.skipif(not CGMES_EQ_SHACL.exists(),
                    reason="external CGMES SHACL shapes not available")
def test_real_cgmes_eq_shapes(svedala_eq):
    """Validate Svedala EQ against the real CGMES Equipment SHACL profile."""
    from triplets.export_schema import schemas
    from triplets.validation.shacl_report import VIOLATION_COLUMNS
    violations = svedala_eq.validation.shacl.validate(str(CGMES_EQ_SHACL), rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1,
                                                      rdf_map_scope="*")
    assert list(violations.columns) == [*VIOLATION_COLUMNS, "INSTANCE_ID", "EXPECTED", "MESSAGE_SOURCE"]


UNKNOWN_KEYWORD_CALLS = {
    "shacl.validate": lambda data, shapes: triplets.validation.shacl.validate(data, shapes, scope=["i"]),
    "shacl.validate engine option": lambda data, shapes: triplets.validation.shacl.validate(
        data, shapes, engine="pandas", inference="rdfs"),
    "schema.validate": lambda data, shapes: triplets.validation.schema.validate(data, SCHEMA, closed=True),
    "schema.validate_associations": lambda data, shapes: triplets.validation.schema.validate_associations(
        data, SCHEMA, profiles=["EQ"]),
    "report.enrich": lambda data, shapes: triplets.validation.report.enrich(data, data=data, context=True),
    "declared_profiles": lambda data, shapes: triplets.cgmes_tools.declared_profiles(data, SCHEMA, bogus=1),
    "validate_by_header": lambda data, shapes: triplets.cgmes_tools.validate_by_header(data, SCHEMA, scope=["i"]),
    "accessor": lambda data, shapes: data.validation.shacl.validate(shapes, scope=["i"]),
}
SCHEMA = {"Breaker": {"type": "Class", "namespace": "http://iec.ch/TC57/CIM100#"}}


@pytest.mark.parametrize("call", UNKNOWN_KEYWORD_CALLS.values(), ids=UNKNOWN_KEYWORD_CALLS)
def test_unknown_keyword_raises(shape_file, call):
    """A keyword no parameter and no engine option takes is an error, never dropped:
    the 0.2.0 names (scope, closed, profiles, context) included."""
    data = pandas.DataFrame({"ID": ["b"], "KEY": ["Type"], "VALUE": ["Breaker"], "INSTANCE_ID": ["i"]})
    with pytest.raises(TypeError, match="unexpected keyword"):
        call(data, str(shape_file))


@pytest.mark.parametrize("engine", ["pandas", "polars", "duckdb"])
def test_components_takes_known_names_only(shape_file, engine):
    """One name or several; a name of no constraint component is an error, not a run without rules."""
    pytest.importorskip(engine)
    data = pandas.DataFrame({"ID": ["l", "l"], "KEY": ["Type", "Conductor.length"], "VALUE": ["ACLineSegment", "long"],
                             "INSTANCE_ID": ["i", "i"]})

    def found(components):
        return set(data.validation.shacl.validate(shape_file, engine=engine, components=components)["VIOLATION_TYPE"])
    assert found(None) == found(["sh:datatype", "sh:minCount"]) == {"sh:datatype", "sh:minCount"}
    assert found("sh:datatype") == found(["sh:datatype"]) == {"sh:datatype"}
    assert found("sh:hasValue") == set()   # known, not in these shapes
    with pytest.raises(ValueError, match="sh:dataType"):
        found(["sh:dataType"])
    with pytest.raises(ValueError, match="sh:dataType"):
        data.validation.schema.validate(SCHEMA, engine=engine, components=["sh:dataType"])


CIM = "http://iec.ch/TC57/CIM100#"
LINE = pandas.DataFrame({"ID": ["l", "l"], "KEY": ["Type", "Conductor.length"], "VALUE": ["ACLineSegment", "1"],
                         "INSTANCE_ID": ["i", "i"]})
LINE_SCHEMA = {"EQ": {"ProfileMetadata": {"keyword": "EQ"},
                      "ACLineSegment": {"type": "Class", "namespace": CIM, "inheritance": [CIM + "ACLineSegment"],
                                        "parameters": ["Conductor.length"]},
                      "Conductor.length": {"type": "Attribute", "multiplicity": "0..1", "xsd:minOccours": "0",
                                           "xsd:maxOccours": "1", "xsd:type": "xsd:float"}}}


def test_engine_options_follow_the_engine_signature(shape_file):
    """An engine's own options are the named parameters of its validate — a new one
    is accepted with no other edit, one it does not name raises before the run —
    and keywords the caller did not pass never reach it."""
    from types import SimpleNamespace
    from triplets.validation import shacl_pandas
    seen = {}

    def validate(data, compiled, marker=None, **kwargs):
        seen.update(kwargs, marker=marker)
        return shacl_pandas.validate(data, compiled, **kwargs)

    triplets.validation.register_engine("spy", SimpleNamespace(validate=validate))
    triplets.validation.shacl.validate(LINE, shape_file, engine="spy", marker="m")
    assert seen["marker"] == "m"
    assert not {"table", "schema", "table_name", "max_workers"} & set(seen)
    with pytest.raises(TypeError, match="'max_workers'"):
        triplets.validation.shacl.validate(LINE, shape_file, engine="spy", max_workers=2)
    with pytest.raises(TypeError, match="'marker'"):            # validate_by_header reaches the engine too
        triplets.cgmes_tools.validate_by_header(LINE, SCHEMA, engine="pandas", marker="m")
    with pytest.raises(TypeError, match="'inference'"):             # checked before any run, none resolved here
        triplets.cgmes_tools.validate_by_header(LINE, SCHEMA, engine="pandas", inference="none")


@pytest.mark.parametrize("engine", ["pandas", "polars"])
def test_schema_validation_lexical_switch(engine):
    """lexical=False drops the triplets:lexicalForm Warning of the schema validations too."""
    pytest.importorskip(engine)
    schema = LINE_SCHEMA
    lexical = triplets.validation.schema.validate_structure(LINE, schema, rdf_map_scope="EQ", engine=engine)
    assert "triplets:lexicalForm" in set(lexical["VIOLATION_TYPE"])
    plain = triplets.validation.schema.validate_structure(LINE, schema, rdf_map_scope="EQ", engine=engine,
                                                          lexical=False)
    assert "triplets:lexicalForm" not in set(plain["VIOLATION_TYPE"])


@pytest.mark.parametrize("engine", ["pandas", "polars", "duckdb"])
def test_duckdb_relation_reaches_the_engine_and_enrich(shape_file, engine):
    """table / schema / table_name name the relation every engine and enrich read."""
    duckdb = pytest.importorskip("duckdb")
    pytest.importorskip("polars") if engine == "polars" else None
    connection = duckdb.connect()
    connection.register("rows", LINE)
    connection.execute("CREATE SCHEMA s; CREATE TABLE s.t AS SELECT * FROM rows")
    violations = triplets.validation.shacl.validate(connection, shape_file, engine=engine, schema="s",
                                                    table_name="t", lexical=False)
    assert ("l", "sh:minCount") in set(zip(violations["ID"], violations["VIOLATION_TYPE"]))
    enriched = triplets.validation.report.enrich(violations, data=connection, schema="s", table_name="t")
    assert set(enriched["OBJECT_TYPE"]) == {"ACLineSegment"}


def test_rdf_parser_get_qname_shim():
    from triplets import rdf_parser
    with pytest.warns(DeprecationWarning):
        assert rdf_parser._get_qname("http://x#", "a") == "{http://x#}a"


ACCESSOR_NAMESPACES = {"shacl": "data", "schema": "data", "report": "violations"}   # module → its object parameter


@pytest.mark.parametrize("flavor", ["pandas", "polars", "duckdb"])
def test_accessor_mirrors_the_module_paths(shape_file, flavor):
    """data.validation.<module>.<function> is triplets.validation.<module>.<function> with
    the data (frame or connection) as its first argument: every public function whose first
    parameter is that object, and no other. A connection is never a violations frame."""
    import inspect
    data = LINE
    if flavor == "polars":
        data = pytest.importorskip("polars").from_pandas(LINE)
    elif flavor == "duckdb":
        data = pytest.importorskip("duckdb").connect()
        data.register("_rows", LINE)
        data.execute("CREATE TABLE triplets AS SELECT * FROM _rows")
    for module_name, first in ACCESSOR_NAMESPACES.items():
        if flavor == "duckdb" and first == "violations":
            assert not hasattr(data.validation, module_name)
            continue
        module, namespace = getattr(triplets.validation, module_name), getattr(data.validation, module_name)
        assert type(namespace).__name__ == f"Validation{module_name.title()}Accessor"
        for name in module.__all__:
            function = getattr(module, name)
            method = inspect.isfunction(function) and next(iter(inspect.signature(function).parameters)) == first
            assert hasattr(namespace, name) == method, name
            assert not method or getattr(namespace, name).__wrapped__ is function
    for path, call in {"shacl.validate": lambda target, *args: target(*args, shape_file, engine="pandas"),
                       "schema.validate": lambda target, *args: target(*args, LINE_SCHEMA, rdf_map_scope="EQ"),
                       "schema.validate_structure": lambda target, *args: target(*args, LINE_SCHEMA,
                                                                                  rdf_map_scope="EQ"),
                       "schema.validate_associations": lambda target, *args: target(*args, LINE_SCHEMA,
                                                                                     rdf_map_scope="EQ")}.items():
        module_name, name = path.split(".")
        through_accessor = call(getattr(getattr(data.validation, module_name), name))
        pandas.testing.assert_frame_equal(through_accessor,
                                          call(getattr(getattr(triplets.validation, module_name), name), data))
    violations = data.validation.shacl.validate(shape_file, engine="pandas")
    assert len(violations) and violations.validation.report.has_violation()
    pandas.testing.assert_frame_equal(violations.validation.report.enrich(data=data),
                                      triplets.validation.report.enrich(violations, data=data))


def test_flat_names_are_gone():
    """Validation lives in the shacl / schema / report submodules only — no flat
    names on the package, no df.shacl namespace."""
    polars = pytest.importorskip("polars")
    duckdb = pytest.importorskip("duckdb")
    for name in ("validate_shacl", "validate_schema", "validate_schema_references", "compile", "compile_schema",
                 "compile_references", "CompiledShapes", "enrich", "locate_violations", "export_to_sarif",
                 "export_to_shacl_report", "violations_to_csv", "violations_to_excel", "concat_violations",
                 "has_violation", "VIOLATION_COLUMNS", "ENRICHMENT_COLUMNS", "LOCATION_COLUMNS", "VALIDATION_FAILURE"):
        assert not hasattr(triplets.validation, name), name
    for target in (pandas.DataFrame, polars.DataFrame, duckdb.DuckDBPyConnection):
        assert not hasattr(target, "shacl")
        assert hasattr(target, "validation")


# ── the same wrong triple in two files: a finding for each ────────────────────
TWO_FILE_SHAPE = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix cim: <http://iec.ch/TC57/CIM100#> .
cim:S a sh:NodeShape ; sh:targetClass cim:Breaker ; sh:property cim:P , cim:N .
cim:P sh:path cim:Switch.open ; sh:in ( "true" "false" ) .
cim:N sh:path cim:IdentifiedObject.name ; sh:minCount 1 .
"""
BREAKER_FILE = """<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns:cim="http://iec.ch/TC57/CIM100#">
{padding}<cim:Breaker rdf:about="urn:uuid:00000000-0000-0000-0000-000000000001">
<cim:Switch.open>maybe</cim:Switch.open>
</cim:Breaker>
</rdf:RDF>
"""


@pytest.fixture
def two_files(tmp_path):
    """(shapes, [eq.xml, ssh.xml]) — one breaker with the same wrong value in both files."""
    shapes = tmp_path / "shapes.ttl"
    shapes.write_text(TWO_FILE_SHAPE)
    files = [tmp_path / "eq.xml", tmp_path / "ssh.xml"]
    for lines, path in enumerate(files):
        path.write_text(BREAKER_FILE.format(padding="\n" * lines))
    return str(shapes), [str(path) for path in files]


def _as_flavor(data, kind):
    if kind == "pandas":
        return data
    if kind == "polars":
        return pytest.importorskip("polars").from_pandas(data.astype(str))
    if kind == "pyarrow":
        return pytest.importorskip("pyarrow").Table.from_pandas(data.astype(str), preserve_index=False)
    connection = pytest.importorskip("duckdb").connect()
    connection.register("frame", data.astype(str))
    connection.execute("CREATE TABLE triplets AS SELECT * FROM frame")
    return connection


@pytest.mark.parametrize("kind", ["pandas", "polars", "pyarrow", "duckdb"])
def test_wrong_value_in_two_files(two_files, kind):
    """Each file to fix is a row at its own line; one run gives what a run per file gives."""
    shapes, files = two_files
    data = pandas.read_RDF(files)
    instances = data["INSTANCE_ID"].astype(str).unique().tolist()
    source = _as_flavor(data, kind)
    engine = "duckdb" if kind == "duckdb" else "pandas"
    violations = triplets.validation.shacl.validate(source, shapes, engine=engine)
    wrong = violations[violations["VIOLATION_TYPE"] == "sh:in"]
    assert wrong["INSTANCE_ID"].tolist() == instances
    assert violations.loc[violations["VIOLATION_TYPE"] == "sh:minCount", "INSTANCE_ID"].isna().tolist() == [True]
    for instance in instances:
        alone = triplets.validation.shacl.validate(source, shapes, engine=engine, data_scope=iter([instance]))
        assert sorted(zip(alone["VIOLATION_TYPE"], alone["INSTANCE_ID"])) == [("sh:in", instance), ("sh:minCount", instance)]

    located = wrong.validation.report.enrich(data=source).validation.report.locate(files)
    assert list(zip(located["SOURCE_URI"], located["SOURCE_LINE"])) == [(files[0], 3), (files[1], 4)]


@pytest.mark.parametrize("kind", ["pandas", "polars", "pyarrow", "duckdb"])
def test_integer_ids(two_files, kind):
    """IDs and INSTANCE_IDs of another column type than text name the instances too."""
    from triplets.validation._core import _instance_triples, _rows
    data = pandas.DataFrame([(1, "Switch.open", "maybe", 10), (1, "Switch.open", "maybe", 20), (2, "Switch.open", "maybe", 10)],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    if kind == "polars":
        data = pytest.importorskip("polars").from_pandas(data)
    elif kind == "pyarrow":
        data = pytest.importorskip("pyarrow").Table.from_pandas(data, preserve_index=False)
    elif kind == "duckdb":
        connection = pytest.importorskip("duckdb").connect()
        connection.register("frame", data)
        connection.execute("CREATE TABLE triplets AS SELECT * FROM frame")
        data = connection
    assert _rows(data, ["Switch.open"], ["1"], [10, 20])["INSTANCE_ID"].astype(int).tolist() == [10, 20]
    assert _instance_triples(data, [20], ["Switch.open"]) == {"20": {("1", "Switch.open", "maybe")}}


def test_absent_property_of_a_one_file_run(two_files):
    """The second file's own finding is located in it, not in the first file that has the ID."""
    shapes, files = two_files
    data = pandas.read_RDF(files)
    second = data["INSTANCE_ID"].astype(str).unique()[1]
    violations = data.validation.shacl.validate(shapes, data_scope=[second])
    absent = violations[violations["VIOLATION_TYPE"] == "sh:minCount"]
    located = absent.validation.report.enrich(data=data).validation.report.locate(files)
    assert list(zip(located["SOURCE_URI"], located["SOURCE_LINE"])) == [(files[1], 3)]


def test_wrong_value_in_two_files_reports(two_files):
    """SARIF counts two findings on one object; the SHACL report has a result for each, with its
    own location."""
    rdflib = pytest.importorskip("rdflib")
    from triplets.validation.sarif import build_sarif
    from triplets.validation.shacl_report import report_to_violations, violations_to_report_graph

    shapes, files = two_files
    data = pandas.read_RDF(files)
    violations = data.validation.shacl.validate(shapes)
    violations = violations.validation.report.enrich(data=data).validation.report.locate(files)

    results = {result["ruleId"].split("/")[-1]: result for result in build_sarif(violations)["runs"][0]["results"]}
    assert "[context_count] 2 finding(s), 1 object(s)" in results["sh:in"]["message"]["text"]
    assert [location["physicalLocation"]["region"]["startLine"] for location in results["sh:in"]["locations"]] == [3, 4]

    sh = rdflib.Namespace("http://www.w3.org/ns/shacl#")
    report = violations_to_report_graph(violations)
    places = [[str(text) for text in report.objects(wrong, sh.resultMessage) if "[context_location]" in text]
              for wrong in report.subjects(sh.value, rdflib.Literal("maybe"))]
    assert sorted(places) == [[f"[context_location] {files[0]} line 3"], [f"[context_location] {files[1]} line 4"]]
    assert sorted(report_to_violations(report)["VIOLATION_TYPE"]) == ["sh:in", "sh:in", "sh:minCount"]
