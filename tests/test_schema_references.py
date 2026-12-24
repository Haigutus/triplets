"""Reference types (triplets.validation.schema.validate_associations): each source
instance's associations against the referenced objects in the source and target
instances, with the valid classes from the source and target profiles."""
import json

import pandas
import pytest

from triplets import validation
from triplets.validation.report import concat_violations, enrich

ENGINES = ["pandas", "polars", "duckdb"]
CIM = "http://iec.ch/TC57/CIM100#"


@pytest.fixture(params=ENGINES)
def engine(request):
    if request.param != "pandas":
        pytest.importorskip(request.param)
    return request.param


def association(range_class):
    return {"type": "Association", "multiplicity": "0..1", "xsd:minOccours": "0", "xsd:maxOccours": "1",
            "range": CIM + range_class}


def cls(name, *parents, parameters=()):
    return {"type": "Class", "namespace": CIM, "inheritance": [CIM + name, *(CIM + p for p in parents)],
            "parameters": list(parameters)}


SCHEMA = {
    "EQ": {"Breaker": cls("Breaker", "Switch", "Equipment", parameters=["Equipment.EquipmentContainer"]),
           "Bay": cls("Bay", "EquipmentContainer"), "VoltageLevel": cls("VoltageLevel", "EquipmentContainer"),
           "Substation": cls("Substation"),
           "Equipment.EquipmentContainer": association("EquipmentContainer")},
    "SV": {"SvVoltage": cls("SvVoltage", parameters=["SvVoltage.TopologicalNode"]),
           "SvVoltage.TopologicalNode": association("TopologicalNode")},
    "TP": {"TopologicalNode": cls("TopologicalNode", "IdentifiedObject")},
    "OP": {"Breaker": cls("Breaker", "Switch", parameters=["Breaker.backup"]),
           "Breaker.backup": association("Switch"), "Switch": cls("Switch")},
}


def frame(rows):
    return pandas.DataFrame(rows, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])


def breaker(object_id, container, instance="eq"):
    return [(object_id, "Type", "Breaker", instance), (object_id, "Equipment.EquipmentContainer", container, instance)]


CONTAINERS = [("bay1", "Type", "Bay", "eq"), ("sub1", "Type", "Substation", "eq"),
              ("sub1", "IdentifiedObject.name", "Main Sub", "eq")]


def violating(violations, violation_type):
    rows = violations[violations["VIOLATION_TYPE"] == violation_type]
    return set(zip(rows["ID"], rows["VALUE"]))


def test_range_accepts_subclasses(engine):
    """Bay is an EquipmentContainer, Substation is not; the TARGET says what was found."""
    rows = breaker("b1", "bay1") + breaker("b2", "sub1") + CONTAINERS
    v = validation.schema.validate_associations(frame(rows), SCHEMA, ["eq"], ["EQ"], engine=engine)
    assert violating(v, "rdfs:range") == {("b2", "sub1")} and violating(v, "triplets:missing") == set()
    v = enrich(v, data=frame(rows), rdf_map=SCHEMA)              # the schema tells a reference from an enum
    assert v["TARGET"].tolist() == ['referenced object sub1 found — Substation "Main Sub"']
    assert v["TARGET_ID"].tolist() == ["sub1"]
    assert v["EXPECTED"].tolist() == ["a reference to one of: Bay, VoltageLevel"]
    assert v["PROFILE"].tolist() == [["EQ"]]


def test_missing_targets(engine):
    rows = breaker("b1", "ghost") + CONTAINERS
    v = validation.schema.validate_associations(frame(rows), SCHEMA, ["eq"], ["EQ"], engine=engine)
    assert violating(v, "triplets:missing") == {("b1", "ghost")}
    v = enrich(v, data=frame(rows))
    assert v["TARGET"].tolist() == ["referenced object ghost not found in the data"]
    quiet = validation.schema.validate_associations(frame(rows), SCHEMA, ["eq"], ["EQ"], report_missing_targets=False,
                                                    engine=engine)
    assert len(quiet) == 0


@pytest.mark.parametrize("ignored, missing, wrong_type", [
    ((), {("b1", "ghost"), ("v1", "ghost")}, {("b2", "sub1")}),
    (None, {("b1", "ghost"), ("v1", "ghost")}, {("b2", "sub1")}),
    ("Equipment.EquipmentContainer", {("v1", "ghost")}, set()),               # a KEY
    (["Breaker"], {("v1", "ghost")}, set()),                                  # the class that holds them
    (["EquipmentContainer", "Substation"], {("b1", "ghost"), ("v1", "ghost")}, {("b2", "sub1")}),   # the class referred to
    (["Breaker", "SvVoltage.TopologicalNode"], set(), set()),                 # no rule is left
])
def test_ignored_references(engine, ignored, missing, wrong_type):
    """References of a named KEY or class are not checked at all, missing or wrong type."""
    rows = breaker("b1", "ghost") + breaker("b2", "sub1") + CONTAINERS + [
        ("v1", "Type", "SvVoltage", "eq"), ("v1", "SvVoltage.TopologicalNode", "ghost", "eq")]
    v = validation.schema.validate_associations(frame(rows), SCHEMA, ["eq"], ["EQ", "SV"], target_rdf_map_scope=["TP"],
                                                engine=engine, ignored_references=ignored)
    assert violating(v, "triplets:missing") == missing and violating(v, "rdfs:range") == wrong_type


def test_ignored_references_reach_validate_by_header():
    """The keyword passes through; a name the schema has in another profile is no unknown name."""
    from triplets.cgmes_tools import validate_by_header
    data = frame(breaker("b1", "ghost") + CONTAINERS)
    v = validate_by_header(data, SCHEMA, rdf_map_scope=["EQ"], structure=False, engine="pandas")
    assert violating(v, "triplets:missing") == {("b1", "ghost")}
    v = validate_by_header(data, SCHEMA, rdf_map_scope=["EQ"], structure=False, engine="pandas",
                           ignored_references=["Equipment.EquipmentContainer"])
    assert len(v) == 0 and v.attrs["validation"]["ignored_references"] == ["Equipment.EquipmentContainer"]


def test_scope_is_one_id_or_several(engine, caplog):
    """A data_scope and target_data_scope of one ID read like a list of it; an ID the data does
    not hold is logged, once for both validations."""
    data = frame(breaker("b1", "sub1") + breaker("b2", "sub1", "eq2") + CONTAINERS)
    for one, listed in (("eq", ["eq"]), ("eq2", ["eq2", "eq2"])):
        a, b = (validation.schema.validate(data, SCHEMA, scope, ["EQ"], target_data_scope=target, engine=engine)
                for scope, target in ((one, "eq"), (listed, ["eq"])))
        assert len(a) and set(a["INSTANCE_ID"]) == {one}
        assert a[["ID", "KEY", "VIOLATION_TYPE"]].values.tolist() == b[["ID", "KEY", "VIOLATION_TYPE"]].values.tolist()
    assert not caplog.records
    assert validation.schema.validate(data, SCHEMA, ["ghost"], ["EQ"], engine=engine).empty
    assert [record.getMessage() for record in caplog.records] == ["not validated: no INSTANCE_ID ghost in the data"]
    caplog.clear()
    validation.schema.validate_associations(data, SCHEMA, ["eq"], ["EQ"], target_data_scope="gost", engine=engine)
    assert [record.getMessage() for record in caplog.records] == ["not validated: no INSTANCE_ID gost in the data"]


def as_flavor(data, kind):
    """The pandas triplets as *kind*: polars, arrow, a DuckDB connection, or pandas text columns."""
    if kind == "object":
        return data.astype(object).where(data.notna(), None)
    if kind == "str":
        return data.astype("str")
    if kind == "polars":
        return pytest.importorskip("polars").from_pandas(data)
    table = pytest.importorskip("pyarrow").Table.from_pandas(data, preserve_index=False)
    if kind == "arrow":
        return table
    connection = pytest.importorskip("duckdb").connect()
    connection.register("rows", table)
    connection.execute("CREATE TABLE triplets AS SELECT * FROM rows")
    return connection


@pytest.mark.parametrize("kind", ["object", "str", "polars", "arrow", "duckdb"])
@pytest.mark.parametrize("scope", [None, ["eq2", None]])
def test_rows_without_an_instance_are_one_instance(engine, kind, scope, caplog):
    """The rows with a null INSTANCE_ID are validated as one instance (#324), next to the others:
    b1 has two containers there and one in eq2, and refers to an object eq2 does not hold."""
    schema = {"EQ": {**SCHEMA["EQ"], "Breaker": {**SCHEMA["EQ"]["Breaker"], "parameters": [
        "Equipment.EquipmentContainer", "IdentifiedObject.name"]},
        "IdentifiedObject.name": {"type": "Attribute", "xsd:type": "xsd:string", "xsd:minOccours": "1", "xsd:maxOccours": "1"}}}
    data = frame(breaker("b1", "bay1", "eq2") + breaker("b1", "ghost", None) + breaker("b2", "bay1", None)
                 + [("b1", "Equipment.EquipmentContainer", "bay1", None), ("b2", "IdentifiedObject.name", "n", None),
                    ("bay1", "Type", "Bay", "eq2")])
    v = validation.schema.validate(as_flavor(data, kind), schema, scope, ["EQ"], engine=engine)
    found = {(row.ID, row.KEY, row.VIOLATION_TYPE, None if pandas.isna(row.INSTANCE_ID) else row.INSTANCE_ID)
             for row in v.itertuples()}
    assert found == {("b1", "IdentifiedObject.name", "xsd:minOccurs", "eq2"), ("b1", "IdentifiedObject.name", "xsd:minOccurs", None),
                     ("b1", "Equipment.EquipmentContainer", "xsd:maxOccurs", None),
                     ("b1", "Equipment.EquipmentContainer", "triplets:missing", None)}
    assert len(v) == len(found) and not caplog.records
    only_eq2 = validation.schema.validate(as_flavor(data, kind), schema, "eq2", ["EQ"], target_data_scope=[], engine=engine)
    assert set(only_eq2["INSTANCE_ID"]) == {"eq2"} and len(only_eq2) == 1


@pytest.mark.parametrize("kind", ["object", "str", "polars", "arrow", "duckdb"])
def test_table_without_an_instance_column_is_one_instance(engine, kind):
    """No INSTANCE_ID column reads as a null one, in the schema and SHACL validations and by header."""
    from triplets.cgmes_tools import declared_profiles, validate_by_header
    data = frame(breaker("b1", "ghost") + [("h", "Type", "FullModel", "eq"), ("h", "Model.messageType", "EQ", "eq")])
    data = as_flavor(data.drop(columns="INSTANCE_ID"), kind)
    assert declared_profiles(data, SCHEMA) == {None: ["EQ"]}
    for v in (validation.schema.validate(data, SCHEMA, rdf_map_scope=["EQ"], engine=engine),
              validation.schema.validate_associations(data, SCHEMA, rdf_map_scope=["EQ"], engine=engine),
              validate_by_header(data, SCHEMA, engine=engine), validate_by_header(data, SCHEMA, [None], engine=engine)):
        assert violating(v, "triplets:missing") == {("b1", "ghost")} and len(v) == 1
        assert v["INSTANCE_ID"].isna().all()
    assert validation.schema.validate_structure(data, SCHEMA, rdf_map_scope=["EQ"], engine=engine).empty
    shapes = pytest.importorskip("rdflib").Graph().parse(format="turtle", data="""
        @prefix sh: <http://www.w3.org/ns/shacl#> . @prefix cim: <http://iec.ch/TC57/CIM100#> .
        cim:S a sh:NodeShape ; sh:targetClass cim:Breaker ; sh:property [ sh:path cim:Equipment.EquipmentContainer ; sh:maxCount 0 ] .""")
    for shacl_engine in (engine, "pyshacl"):
        for scope in (None, [None]):
            v = validation.shacl.validate(data, shapes, data_scope=scope, engine=shacl_engine)
            assert list(v["ID"]) == ["b1"] and v["INSTANCE_ID"].isna().all()
            v = enrich(v, data=data)
            assert v["OBJECT_TYPE"].tolist() == ["Breaker"] and v["INSTANCE_ID"].isna().all()


@pytest.mark.parametrize("kind", ["object", "str", "polars", "arrow", "duckdb"])
def test_enrich_keeps_a_finding_of_the_rows_without_an_instance(engine, kind):
    """b1 is in eq2 too: file name and duplicate values are those of the rows without an INSTANCE_ID."""
    schema = {"EQ": {**SCHEMA["EQ"], "Equipment.EquipmentContainer": {
        **SCHEMA["EQ"]["Equipment.EquipmentContainer"], "xsd:maxOccours": "1"}}}
    data = frame([("d2", "Type", "Distribution", "eq2"), ("d2", "label", "two.xml", "eq2"),
                  ("d0", "Type", "Distribution", None), ("d0", "label", "none.xml", None)]
                 + CONTAINERS + breaker("b1", "sub1", "eq2") + breaker("b1", "bay1", None)
                 + [("b1", "Equipment.EquipmentContainer", "vl1", None)])
    v = validation.schema.validate_structure(as_flavor(data, kind), schema, [None], ["EQ"], engine=engine)
    v = enrich(v[v["VIOLATION_TYPE"] == "xsd:maxOccurs"], data=as_flavor(data, kind))
    assert v["INSTANCE_ID"].isna().all() and v["INSTANCE_LABEL"].tolist() == ["none.xml"]
    assert v["TARGET"].tolist() == ["found 2 values: 'bay1', 'vl1'"]


def test_by_header_groups_the_rows_without_an_instance(engine):
    """validate_by_header reads the header of the rows without an INSTANCE_ID like any other."""
    from triplets.cgmes_tools import validate_by_header
    header = [("h", "Type", "FullModel", None), ("h", "Model.messageType", "EQ", None)]
    data = frame(header + breaker("b1", "bay1", None) + breaker("b2", "ghost", None) + CONTAINERS)
    v = validate_by_header(data, SCHEMA, engine=engine)
    assert violating(v, "triplets:missing") == {("b2", "ghost")} and v["INSTANCE_ID"].isna().all()
    assert v.attrs["validation"]["skipped_shapes"] == ["instance eq: no schema profile matched its header"]


def test_a_source_does_not_see_another_source(engine):
    """target_data_scope=[]: each source instance is looked up in itself only, also when several run."""
    data = frame(breaker("b1", "bay2") + breaker("b2", "bay1", "eq2") + [("bay1", "Type", "Bay", "eq"), ("bay2", "Type", "Bay", "eq2")])
    v = validation.schema.validate_associations(data, SCHEMA, ["eq", "eq2"], ["EQ"], target_data_scope=[], engine=engine)
    assert violating(v, "triplets:missing") == {("b1", "bay2"), ("b2", "bay1")}
    assert validation.schema.validate_associations(data, SCHEMA, ["eq", "eq2"], ["EQ"], engine=engine).empty


def test_unknown_ignored_reference_is_logged(caplog):
    validation.schema.compile_associations(SCHEMA, ["EQ"], ignored_references=["SvVoltage", "SvVoltage.TopologicalNode"])
    assert not caplog.records                                                 # names of another profile
    for _ in range(2):                                                        # the cached compile warns too
        validation.schema.compile_associations(SCHEMA, ["EQ"], ignored_references=["Breaker", "isVersionof"])
    assert [record.getMessage() for record in caplog.records] == [
        "ignored_references names no Association or Class of the schema: isVersionof"] * 2


@pytest.mark.parametrize("storage", ["python", "pyarrow"])
def test_pandas_string_storage(storage):
    """The pandas engine finds the same with either storage of the ``str`` dtype, and with objects."""
    if storage == "pyarrow":
        pytest.importorskip("pyarrow")
    rows = breaker("b1", "bay1") + breaker("b2", "sub1") + breaker("b3", "ghost") + CONTAINERS
    with pandas.option_context("mode.string_storage", storage):
        data = frame(rows)
        for typed in (data, data.astype(object)):
            v = validation.schema.validate_associations(typed, SCHEMA, ["eq"], ["EQ"], engine="pandas")
            assert violating(v, "rdfs:range") == {("b2", "sub1")}
            assert violating(v, "triplets:missing") == {("b3", "ghost")}


def test_parsed_frame(tmp_path):
    """The same findings on a frame as the parser returns it (its own column dtypes)."""
    import triplets
    objects = [("Breaker", "b1", "bay1"), ("Breaker", "b2", "sub1"), ("Breaker", "b3", "ghost"),
               ("Bay", "bay1", None), ("Substation", "sub1", None)]
    body = "".join(f'<cim:{kind} rdf:ID="_{name}">'
                   + (f'<cim:Equipment.EquipmentContainer rdf:resource="#_{container}"/>' if container else "")
                   + f"</cim:{kind}>" for kind, name, container in objects)
    path = tmp_path / "eq.xml"
    path.write_text(f'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns:cim="{CIM}">{body}</rdf:RDF>')
    for parser in ("auto", "python_lxml_pandas"):
        data = triplets.parse(str(path), engine=parser)
        v = validation.schema.validate_associations(data, SCHEMA, rdf_map_scope=["EQ"], engine="pandas")
        assert violating(v, "rdfs:range") == {("b2", "sub1")}, data.dtypes
        assert violating(v, "triplets:missing") == {("b3", "ghost")}, data.dtypes


def test_targets_are_looked_up_in_the_target_instances(engine):
    """An SV voltage references a TP node: the node's class comes from the TP
    profile, the node itself from the TP instance."""
    rows = [("v1", "Type", "SvVoltage", "sv"), ("v1", "SvVoltage.TopologicalNode", "n1", "sv"),
            ("v2", "Type", "SvVoltage", "sv"), ("v2", "SvVoltage.TopologicalNode", "bay1", "sv"),
            ("n1", "Type", "TopologicalNode", "tp")] + CONTAINERS
    alone = validation.schema.validate_associations(frame(rows), SCHEMA, ["sv"], ["SV"], engine=engine)
    assert len(alone) == 0                         # the range class is defined by no given profile
    assert any("SvVoltage.TopologicalNode" in entry for entry in alone.attrs["validation"]["skipped_shapes"])
    v = validation.schema.validate_associations(frame(rows), SCHEMA, ["sv"], ["SV"], ["tp", "eq"], ["TP", "EQ"],
                                                engine=engine)
    assert violating(v, "rdfs:range") == {("v2", "bay1")}
    without_targets = validation.schema.validate_associations(frame(rows), SCHEMA, ["sv"], ["SV"], [], ["TP"],
                                                              engine=engine)
    assert violating(without_targets, "triplets:missing") == {("v1", "n1"), ("v2", "bay1")}
    # no data scopes: every instance is a source and a target
    everything = validation.schema.validate_associations(frame(rows), SCHEMA, rdf_map_scope=["SV"],
                                                         target_rdf_map_scope=["TP", "EQ"], engine=engine)
    assert violating(everything, "rdfs:range") == {("v2", "bay1")}


def test_each_source_instance_has_its_own_findings(engine):
    """Several sources in one run: a finding is reported for each instance that states the reference."""
    rows = breaker("b1", "ghost", "eq1") + breaker("b2", "sub1", "eq2") + breaker("b1", "ghost", "eq3") + CONTAINERS
    v = validation.schema.validate_associations(frame(rows), SCHEMA, rdf_map_scope=["EQ"], engine=engine)
    assert set(zip(v["ID"], v["VIOLATION_TYPE"], v["INSTANCE_ID"])) == {
        ("b1", "triplets:missing", "eq1"), ("b1", "triplets:missing", "eq3"), ("b2", "rdfs:range", "eq2")}
    assert len(v) == 3


def test_target_of_an_undefined_class_is_not_judged(engine):
    """Issue #255: a referenced object typed only with classes no source or target
    profile defines cannot be decided — neither rdfs:range nor triplets:missing; one
    type the profiles define (and not the range) is still a finding."""
    rows = (breaker("b1", "line1") + breaker("b2", "sub1") + breaker("b3", "both") + breaker("b4", "bay2")
            + [("line1", "Type", "Line", "grid"), ("both", "Type", "Line", "grid"), ("bay2", "Type", "Line", "grid"),
               ("both", "Type", "Substation", "eq"), ("bay2", "Type", "Bay", "eq")] + CONTAINERS)
    v = validation.schema.validate_associations(frame(rows), SCHEMA, ["eq"], ["EQ"], ["eq", "grid"], engine=engine)
    assert violating(v, "rdfs:range") == {("b2", "sub1"), ("b3", "both")}
    assert violating(v, "triplets:missing") == set()
    # an SV voltage on a Bay: Bay is the EQ profile's class — judged only with EQ among the targets
    voltage = [("v1", "Type", "SvVoltage", "sv"), ("v1", "SvVoltage.TopologicalNode", "bay1", "sv")] + CONTAINERS
    assert len(validation.schema.validate_associations(frame(voltage), SCHEMA, ["sv"], ["SV"], ["eq"], ["TP"],
                                                       engine=engine)) == 0
    v = validation.schema.validate_associations(frame(voltage), SCHEMA, ["sv"], ["SV"], ["eq"], ["TP", "EQ"],
                                                engine=engine)
    assert violating(v, "rdfs:range") == {("v1", "bay1")}


def test_findings_are_on_source_rows_only(engine):
    """EQ and SSH share object IDs: a bad reference stored only in the target file
    is not the source instance's finding."""
    rows = breaker("b1", "bay1") + CONTAINERS + breaker("b1", "sub1", instance="ssh")
    assert len(validation.schema.validate_associations(frame(rows), SCHEMA, ["eq"], ["EQ"], ["ssh"],
                                                       engine=engine)) == 0
    v = validation.schema.validate_associations(frame(rows), SCHEMA, ["ssh"], ["EQ"], ["eq"], engine=engine)
    assert violating(v, "rdfs:range") == {("b1", "sub1")}


def test_source_profiles_are_merged(engine):
    """EQ + OP: both profiles' associations of Breaker are checked."""
    rows = breaker("b1", "sub1") + [("b1", "Breaker.backup", "bay1", "eq")] + CONTAINERS
    v = validation.schema.validate_associations(frame(rows), SCHEMA, ["eq"], ["EQ", "OP"], engine=engine)
    assert set(zip(v["KEY"], v["VALUE"])) == {("Equipment.EquipmentContainer", "sub1"), ("Breaker.backup", "bay1")}
    assert {tuple(profile) for profile in v["PROFILE"]} == {("EQ", "OP")}


def test_multi_typed_target_conforms(engine):
    """SSH/TP re-type EQ objects (issue #100): ANY of the target's types in the range set conforms."""
    rows = breaker("b1", "x1") + [("x1", "Type", "Substation", "eq"), ("x1", "Type", "Bay", "eq")]
    assert len(validation.schema.validate_associations(frame(rows), SCHEMA, ["eq"], ["EQ"], engine=engine)) == 0


def test_one_key_on_several_classes(engine):
    """Two classes hold the same association: each reference is judged once, for its own object."""
    schema = {"EQ": {**SCHEMA["EQ"], "Fuse": cls("Fuse", "Equipment", parameters=["Equipment.EquipmentContainer"])}}
    rows = (breaker("b1", "bay1") + breaker("b2", "sub1") + CONTAINERS
            + [("f1", "Type", "Fuse", "eq"), ("f1", "Equipment.EquipmentContainer", "bay1", "eq"),
               ("f2", "Type", "Fuse", "eq"), ("f2", "Equipment.EquipmentContainer", "ghost", "eq")])
    v = validation.schema.validate_associations(frame(rows), schema, ["eq"], ["EQ"], engine=engine)
    assert sorted(zip(v["ID"], v["VIOLATION_TYPE"])) == [("b2", "rdfs:range"), ("f2", "triplets:missing")]


def test_without_inheritance(engine):
    """A concrete range (Switch) accepts Switch only; an abstract one is skipped."""
    rows = breaker("b1", "bay1") + [("b1", "Breaker.backup", "b2", "eq")] + breaker("b2", "bay1") + CONTAINERS
    v = validation.schema.validate_associations(frame(rows), SCHEMA, ["eq"], ["EQ", "OP"], inheritance=False,
                                                engine=engine)
    assert violating(v, "rdfs:range") == {("b1", "b2")}
    assert any("EquipmentContainer" in entry for entry in v.attrs["validation"]["skipped_shapes"])
    assert v.attrs["validation"]["inheritance"] is False


def test_severity(engine):
    rows = breaker("b1", "sub1") + breaker("b2", "ghost") + CONTAINERS
    v = validation.schema.validate_associations(frame(rows), SCHEMA, ["eq"], ["EQ"], engine=engine, severity="Warning")
    assert set(v["VIOLATION_TYPE"]) == {"rdfs:range", "triplets:missing"} and set(v["SEVERITY"]) == {"Warning"}


def test_duckdb_connection_keeps_source_rows_only():
    """The source-row filter on a DuckDB connection (the SQL branch)."""
    duckdb = pytest.importorskip("duckdb")
    connection = duckdb.connect()
    connection.register("_rows", frame(breaker("b1", "bay1") + CONTAINERS + breaker("b1", "sub1", instance="ssh")))
    connection.execute("CREATE TABLE triplets AS SELECT * FROM _rows")
    assert len(validation.schema.validate_associations(connection, SCHEMA, ["eq"], ["EQ"], ["ssh"],
                                                       engine="duckdb")) == 0
    v = validation.schema.validate_associations(connection, SCHEMA, ["ssh"], ["EQ"], ["eq"], engine="duckdb")
    assert violating(v, "rdfs:range") == {("b1", "sub1")}


def test_missing_targets_export(tmp_path):
    """triplets:missing travels through the SHACL report and SARIF like any finding."""
    import json
    rdflib = pytest.importorskip("rdflib")
    rows = breaker("b1", "ghost") + CONTAINERS
    v = validation.schema.validate_associations(frame(rows), SCHEMA, ["eq"], ["EQ"], engine="pandas")
    v.validation.report.to_shacl_report(path=str(tmp_path / "report.ttl"))
    graph = rdflib.Graph().parse(str(tmp_path / "report.ttl"), format="turtle")
    component = rdflib.URIRef("http://www.w3.org/ns/shacl#sourceConstraintComponent")
    assert [str(value).rsplit("#", 1)[-1] for value in graph.objects(None, component)] == ["missing"]
    v.validation.report.to_sarif(path=str(tmp_path / "report.sarif"))
    sarif = json.loads((tmp_path / "report.sarif").read_text())
    results = sarif["runs"][0]["results"]
    assert len(results) == 1 and "ghost" in json.dumps(results[0])


def test_compiled_references_cache():
    compiled = validation.schema.compile_associations(SCHEMA, ["SV"], ["TP"])
    assert compiled is validation.schema.compile_associations(SCHEMA, ["SV"], ["TP"])
    assert compiled is not validation.schema.compile_associations(SCHEMA, ["SV"], ["TP"], report_missing_targets=False)
    assert compiled is not validation.schema.compile_associations(SCHEMA, ["SV"], ["TP"], severity="Warning")
    with pytest.raises(ValueError, match="severity"):
        validation.schema.compile_associations(SCHEMA, ["SV"], ["TP"], severity="Error")
    assert set(compiled.ir["component"]) == {"triplets:range", "triplets:missing"}
    assert compiled.ir["params"].iloc[0] == ["TopologicalNode"]


def test_schema_file_name_is_the_callers(tmp_path):
    """references names the file this call was given, never the one that filled
    the compile cache — through schema.validate_associations and through a direct
    compile; the content has one compiled_hash under any name, so a concat counts
    its shapes once."""
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    for path in (first, second):
        path.write_text(json.dumps(SCHEMA))
    data = frame([("sv1", "Type", "SvVoltage", "sv"), ("sv1", "SvVoltage.TopologicalNode", "tn1", "sv"),
                  ("tn1", "Type", "TopologicalNode", "tp")])
    compiled_hash = validation.schema.compile_associations(SCHEMA, ["SV"], ["TP"]).hash
    for rdf_map, name in ((first, "first.json"), (SCHEMA, "rdf_map"), (str(second), "second.json")):
        meta = validation.schema.validate_associations(data, rdf_map, ["sv"], ["SV"], ["tp"], ["TP"],
                                                       engine="pandas").attrs["validation"]
        assert meta["references"] == [name]
        assert meta["compiled_hash"] == compiled_hash       # one loaded dict, one compile
    runs = [validation.shacl.validate(data, validation.schema.compile_associations(rdf_map, ["SV"], ["TP"]),
                                      engine="pandas")
            for rdf_map in (second, first, SCHEMA)]
    metas = [run.attrs["validation"] for run in runs]
    assert [meta["references"] for meta in metas] == [["second.json"], ["first.json"], ["rdf_map"]]
    assert {meta["compiled_hash"] for meta in metas} == {compiled_hash}
    merged = concat_violations(runs).attrs["validation"]
    assert merged["references"] == ["second.json", "first.json", "rdf_map"]
    assert (merged["node_shapes"], merged["constraints"]) == (metas[0]["node_shapes"], metas[0]["constraints"])


def test_accessor():
    v = frame(breaker("b1", "sub1") + CONTAINERS).validation.schema.validate_associations(SCHEMA, ["eq"], ["EQ"])
    assert violating(v, "rdfs:range") == {("b1", "sub1")}


def test_validate_runs_structure_and_associations(engine):
    """schema.validate = validate_structure + validate_associations of the same
    instances and profiles; either can be switched off, and each keyword reaches
    the validator that takes it."""
    data = frame(breaker("b1", "ghost") + breaker("b2", "sub1") + CONTAINERS + [("b1", "Breaker.madeUp", "x", "eq")])
    structure = validation.schema.validate_structure(data, SCHEMA, ["eq"], ["EQ"], report_undefined_keys=True,
                                                     engine=engine)
    associations = validation.schema.validate_associations(data, SCHEMA, ["eq"], ["EQ"], report_missing_targets=False,
                                                           engine=engine)
    assert set(zip(structure["ID"], structure["VIOLATION_TYPE"])) == {("b1", "schema:domainIncludes")}
    assert violating(associations, "rdfs:range") == {("b2", "sub1")} and len(associations) == 1

    def run(**switches):
        return validation.schema.validate(data, SCHEMA, ["eq"], ["EQ"], report_undefined_keys=True,
                                          report_missing_targets=False, engine=engine, **switches)

    pandas.testing.assert_frame_equal(run(), concat_violations([structure, associations]))
    pandas.testing.assert_frame_equal(run(associations=False), structure)
    pandas.testing.assert_frame_equal(run(structure=False), associations)
    with pytest.raises(ValueError, match="structure=True or associations=True"):
        run(structure=False, associations=False)


def test_validate_parses_an_rdf_map_path_once(tmp_path, monkeypatch):
    """schema.validate reads an rdf_map file once for both runs and names it in references."""
    path = tmp_path / "schema.json"
    path.write_text(json.dumps(SCHEMA))
    parsed, load = [], validation.schema.load_rdf_map
    monkeypatch.setattr(validation.schema, "load_rdf_map",
                        lambda rdf_map: (parsed.append(rdf_map) if not isinstance(rdf_map, dict) else None)
                        or load(rdf_map))
    violations = validation.schema.validate(frame(breaker("b2", "sub1") + CONTAINERS), path, ["eq"], ["EQ"],
                                            engine="pandas")
    assert parsed == [path] and violations.attrs["validation"]["references"] == ["schema.json"]
    assert violating(violations, "rdfs:range") == {("b2", "sub1")}


def test_validate_takes_a_data_scope_iterator(engine):
    """A generator data_scope reaches both runs, not only the first."""
    data = frame(breaker("b2", "sub1") + CONTAINERS)
    v = validation.schema.validate(data, SCHEMA, (instance for instance in ["eq"]), ["EQ"], engine=engine)
    assert violating(v, "rdfs:range") == {("b2", "sub1")}
