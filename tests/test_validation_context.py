"""Tests for the optional context enrichment pass (triplets.validation.context)."""
import pandas
import pytest

rdflib = pytest.importorskip("rdflib")

import triplets
from triplets.validation.context import ENRICHMENT_COLUMNS, enrich

LINE = "11111111-2222-3333-4444-555555555555"
DIST = "dddddddd-2222-3333-4444-555555555555"

DATA = pandas.DataFrame(
    [
        (LINE, "Type", "ACLineSegment", "g1"),
        (LINE, "IdentifiedObject.name", "Line 1", "g1"),
        (DIST, "Type", "Distribution", "g1"),
        (DIST, "label", "20220615T2230Z_Svedala_EQ.xml", "g1"),
    ],
    columns=["ID", "KEY", "VALUE", "INSTANCE_ID"],
)

SHAPE = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix cim: <http://iec.ch/TC57/CIM100#> .

cim:ACLineSegmentShape a sh:NodeShape ;
    sh:targetClass cim:ACLineSegment ;
    sh:name "ACLineSegment completeness" ;
    sh:description "Every line needs a length." ;
    sh:property [ sh:path cim:Conductor.length ; sh:minCount 1 ] .
"""

RDF_MAP = {"EQ": {
    "ACLineSegment": {"type": "Class",
                      "description": "A wire or combination of wires used to carry current."},
    "Conductor.length": {"type": "Attribute", "description": "Segment length for calculating line section capabilities.",
                         "multiplicity": "1..1", "xsd:type": "xsd:float"},
}}


@pytest.fixture(scope="module")
def shapes():
    """One parsed graph for the whole module — anonymous property shapes get
    fresh BNode ids per parse, so enrichment must see the same shapes object
    the validation ran with."""
    import rdflib
    graph = rdflib.Graph()
    graph.parse(data=SHAPE, format="turtle")
    return triplets.validation.shacl.compile(graph)


@pytest.fixture()
def violations(shapes):
    return triplets.validation.shacl.validate(DATA, shapes, engine="pandas")


def test_enrich_all_sources(violations, shapes):
    result = enrich(violations, data=DATA, shapes=shapes, rdf_map=RDF_MAP, rdf_map_scope="EQ")
    assert len(result) == 1
    row = result.iloc[0]
    assert row["VIOLATION_TYPE"] == "sh:minCount"
    assert row["INSTANCE_ID"] == "g1"
    assert row["INSTANCE_LABEL"] == "20220615T2230Z_Svedala_EQ.xml"
    assert row["OBJECT_TYPE"] == "ACLineSegment"
    assert row["OBJECT_NAME"] == "Line 1"
    assert row["SHAPE_NAME"] == "ACLineSegment completeness"
    assert row["SHAPE_DESCRIPTION"] == "Every line needs a length."
    assert row["SCHEMA_DESCRIPTION"].startswith("Segment length")
    assert row["SCHEMA_MULTIPLICITY"] == "1..1"
    assert row["CLASS_DESCRIPTION"].startswith("A wire")


def test_enrich_sources_optional(violations):
    result = enrich(violations)
    assert set(ENRICHMENT_COLUMNS) <= set(result.columns)
    assert result[ENRICHMENT_COLUMNS].isna().all().all()

    only_data = enrich(violations, data=DATA)
    assert only_data["OBJECT_NAME"].iloc[0] == "Line 1"
    assert only_data["SHAPE_NAME"].isna().all()

    only_schema = enrich(violations, rdf_map=RDF_MAP, rdf_map_scope="EQ")
    assert only_schema["SCHEMA_MULTIPLICITY"].iloc[0] == "1..1"
    assert enrich(violations, rdf_map=RDF_MAP)["SCHEMA_MULTIPLICITY"].isna().all()   # no profiles: root, empty here
    assert only_schema["CLASS_DESCRIPTION"].isna().all()   # needs OBJECT_TYPE from data


def test_enrich_after_validate(shapes):
    violations = triplets.validation.shacl.validate(DATA, shapes, engine="pandas", rdf_map=RDF_MAP, rdf_map_scope="*")
    assert "TARGET" not in violations.columns                # what was found comes from enrich
    result = enrich(violations, data=DATA, shapes=shapes, rdf_map=RDF_MAP)   # the run's profiles from attrs
    assert set(ENRICHMENT_COLUMNS) <= set(result.columns)
    assert result["OBJECT_NAME"].iloc[0] == "Line 1"
    assert result["SCHEMA_DESCRIPTION"].iloc[0].startswith("Segment length")
    assert result["SHAPE_NAME"].iloc[0] == "ACLineSegment completeness"


def test_pyshacl_engine_enrichment_degrades_gracefully(shapes):
    """pyshacl SOURCE_SHAPE joins on the same shape IRIs; anonymous property
    shapes fall back to null shape columns — never an error."""
    pytest.importorskip("pyshacl")
    violations = enrich(triplets.validation.shacl.validate(DATA, shapes, engine="pyshacl"), data=DATA, shapes=shapes)
    assert set(ENRICHMENT_COLUMNS) <= set(violations.columns)
    assert (violations["OBJECT_TYPE"] == "ACLineSegment").any()


def test_flatten_schema_first_wins_and_shapes():
    from triplets.export.nquads_utils import flatten_schema
    duplicated = {"EQ": RDF_MAP["EQ"],
                  "TP": {"Conductor.length": {"type": "Attribute", "description": "other",
                                              "multiplicity": "0..1"}}}
    key_info, class_info = flatten_schema(duplicated)
    assert key_info["Conductor.length"]["multiplicity"] == "1..1"   # first profile wins
    assert class_info["ACLineSegment"].startswith("A wire")


def test_enrich_keeps_messages_verbatim(violations):
    """The raw constraint text is never rewritten — the violated path travels
    as sh:resultPath / SARIF [path], not appended into the message."""
    generic = violations.copy()
    generic["MESSAGE"] = "Missing required property (attribute)."
    assert list(enrich(generic)["MESSAGE"]) == ["Missing required property (attribute)."]


def test_schema_context_is_looked_up_by_profile():
    """A KEY whose multiplicity differs between profiles reports the profiles the
    violation was checked against: the PROFILE column when present, else
    rdf_map_scope (one scope, or one per instance); a merged PROFILE reports the
    relaxed multiplicity that was checked."""
    rdf_map = {
        "SIS": {"ProfileMetadata": {"keyword": "SIS"},
                "BaseTimeSeries.timeSeriesKind": {"type": "Enumeration", "multiplicity": "0..1", "description": "sis",
                                                  "xsd:minOccours": "0", "xsd:maxOccours": "1"}},
        "AS": {"ProfileMetadata": {"keyword": "AS"},
               "BaseTimeSeries.timeSeriesKind": {"type": "Enumeration", "multiplicity": "1..1", "description": "as",
                                                 "xsd:minOccours": "1", "xsd:maxOccours": "1"}},
    }
    violations = pandas.DataFrame({"ID": ["t1", "t2"], "KEY": ["BaseTimeSeries.timeSeriesKind"] * 2,
                                   "VALUE": [None, None], "VIOLATION_TYPE": ["sh:minCount"] * 2,
                                   "MESSAGE": [""] * 2, "SEVERITY": ["Violation"] * 2, "SOURCE_SHAPE": [None] * 2})
    by_column = enrich(violations.assign(PROFILE=[["AS"], ["SIS"]]), rdf_map=rdf_map)
    assert by_column["SCHEMA_MULTIPLICITY"].tolist() == ["1..1", "0..1"]
    data = pandas.DataFrame([("t1", "Type", "BaseTimeSeries", "i1"), ("t2", "Type", "BaseTimeSeries", "i2")],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    by_instance = enrich(violations, data=data, rdf_map=rdf_map, rdf_map_scope={"i1": "AS", "i2": ["SIS"]})
    assert by_instance["SCHEMA_MULTIPLICITY"].tolist() == ["1..1", "0..1"]
    assert by_instance["SCHEMA_DESCRIPTION"].tolist() == ["as", "sis"]
    assert enrich(violations, rdf_map=rdf_map, rdf_map_scope="AS")["SCHEMA_DESCRIPTION"].tolist() == ["as", "as"]
    merged = enrich(violations.assign(PROFILE=[["AS", "SIS"]] * 2), rdf_map=rdf_map)
    assert merged["SCHEMA_MULTIPLICITY"].tolist() == ["0..1", "0..1"]
    unscoped = enrich(violations, rdf_map=rdf_map)                    # no profiles: the (empty) root
    assert unscoped["SCHEMA_MULTIPLICITY"].isna().all()


def test_schema_context_reads_the_merged_scope():
    """Profiles merged for a run: a KEY only the second defines comes from that
    profile; another profile's text is never borrowed."""
    rdf_map = {"EQ": {"ProfileMetadata": {"keyword": "EQ"}, "A.x": {"type": "Attribute", "multiplicity": "0..1"}},
               "OTHER": {"ProfileMetadata": {"keyword": "OTHER"}, "A.y": {"type": "Attribute", "multiplicity": "0..n"}},
               "SC": {"ProfileMetadata": {"keyword": "SC"}, "A.y": {"type": "Attribute", "multiplicity": "1..1"}}}
    violations = pandas.DataFrame({"ID": ["a1"], "KEY": ["A.y"], "VALUE": [None], "VIOLATION_TYPE": ["sh:minCount"],
                                   "MESSAGE": [""], "SEVERITY": ["Violation"], "SOURCE_SHAPE": [None]})
    assert enrich(violations, rdf_map=rdf_map, rdf_map_scope="EQ")["SCHEMA_MULTIPLICITY"].tolist() == [None]
    assert enrich(violations, rdf_map=rdf_map, rdf_map_scope=["EQ", "SC"])["SCHEMA_MULTIPLICITY"].tolist() == ["1..1"]


@pytest.mark.parametrize("flavor", ["pandas", "polars", "duckdb"])
def test_enrich_data_scope_reads_what_the_run_saw(flavor):
    """The run sees only i2, so x1 is missing — enrich(data_scope=) agrees; the
    whole data would find x1 in i1."""
    cim = "http://iec.ch/TC57/CIM100#"
    schema = {"EQ": {"ProfileMetadata": {"keyword": "EQ"},
                     "Breaker": {"type": "Class", "namespace": cim, "inheritance": [cim + "Breaker"],
                                 "parameters": ["Equipment.EquipmentContainer"]},
                     "VoltageLevel": {"type": "Class", "namespace": cim, "inheritance": [cim + "VoltageLevel"]},
                     "Equipment.EquipmentContainer": {"type": "Association", "xsd:minOccours": "0",
                                                      "xsd:maxOccours": "1", "range": cim + "VoltageLevel"}}}
    data = pandas.DataFrame([("x1", "Type", "VoltageLevel", "i1"), ("b1", "Type", "Breaker", "i2"),
                             ("b1", "Equipment.EquipmentContainer", "x1", "i2")],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    violations = triplets.validation.schema.validate_associations(data, schema, ["i2"], ["EQ"], [],
                                                                  engine="pandas")   # no targets
    assert violations["VIOLATION_TYPE"].tolist() == ["triplets:missing"]
    if flavor == "polars":
        data = pytest.importorskip("polars").from_pandas(data)
    elif flavor == "duckdb":
        connection = pytest.importorskip("duckdb").connect()
        connection.register("_rows", data)
        connection.execute("CREATE TABLE triplets AS SELECT * FROM _rows")
        data = connection
    scoped = enrich(violations, data=data, data_scope=["i2"])
    assert scoped["TARGET"].tolist() == ["referenced object x1 not found in the data"]
    assert enrich(violations, data=data, data_scope="i2")["TARGET"].tolist() == scoped["TARGET"].tolist()
    assert scoped["TARGET_ID"].tolist() == scoped["TARGET_TYPE"].tolist() == [None]   # dangling: None, not NaN
    found = enrich(violations, data=data)
    assert found["TARGET"].tolist() == ["referenced object x1 found — VoltageLevel"]
    assert found["TARGET_ID"].tolist() == ["x1"] and found["TARGET_TYPE"].tolist() == ["VoltageLevel"]

    # the SARIF export enriches the same way: with the run's scope the finding is
    # not linked to x1, which the run did not see
    sarif = lambda **scope: violations.validation.report.to_sarif(data=data, group=False, export_to_memory=True,
                                                                  **scope).read()
    assert b"referenced object x1 not found in the data" in sarif(data_scope=["i2"])
    assert b"referenced object x1 found" in sarif()


def test_concat_violations_merges_run_metadata(shapes):
    """Two runs of the same shapes: rows concatenated, the run window spans both,
    shape counts once, data sources united."""
    from triplets.validation.report import concat_violations
    other = DATA.assign(INSTANCE_ID="g2", ID=DATA["ID"].str.replace("1111", "9999"))
    first = triplets.validation.shacl.validate(DATA, shapes, engine="pandas")
    second = triplets.validation.shacl.validate(other.assign(VALUE=other["VALUE"].replace(
        "20220615T2230Z_Svedala_EQ.xml", "other.xml")), shapes, engine="pandas")
    both = concat_violations([first, second])
    meta = both.attrs["validation"]
    assert len(both) == 2
    assert meta["started_at"] == first.attrs["validation"]["started_at"]
    assert meta["generated_at"] == second.attrs["validation"]["generated_at"]
    assert meta["node_shapes"] == first.attrs["validation"]["node_shapes"]
    assert meta["source"] == ["20220615T2230Z_Svedala_EQ.xml", "other.xml"]
    assert concat_violations([]).empty and "SOURCE_SHAPE" in concat_violations([]).columns
    schema_run = first.copy()
    schema_run.attrs["validation"] = {**first.attrs["validation"], "language": "rdfs"}
    with pytest.raises(ValueError, match="one constraint language"):
        concat_violations([first, schema_run])
    # a frame without metadata is told by its rows: schema shapes are no SHACL run
    bare = pandas.DataFrame(first).assign(SOURCE_SHAPE="urn:triplets:schema:EQ#ACLineSegment.Conductor.length")
    bare.attrs = {}
    with pytest.raises(ValueError, match="one constraint language"):
        concat_violations([bare, first])
    assert len(concat_violations([bare, bare, bare.iloc[0:0]])) == 2
    assert len(concat_violations([first, pandas.DataFrame(columns=first.columns)])) == 1
    partial = first.drop(columns=["SOURCE_SHAPE"])                    # a hand-made frame without the column
    partial.attrs = {}
    assert len(concat_violations([partial, first])) == 2


@pytest.mark.parametrize("engine", ["pandas", "polars", "duckdb"])
def test_enrich_found_values_are_the_counted_set(engine):
    """sh:maxCount counts a set of value nodes: TARGET lists each value once (a name
    stated in two instances is one), without the rows that have no VALUE."""
    pytest.importorskip(engine)
    shapes = """@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix cim: <http://iec.ch/TC57/CIM100#> .
cim:S a sh:NodeShape ; sh:targetClass cim:Breaker ; sh:property [ sh:path cim:IdentifiedObject.name ; sh:maxCount 1 ] ."""
    data = pandas.DataFrame([("b1", "Type", "Breaker", "eq"), ("b1", "IdentifiedObject.name", "A", "eq"),
                             ("b1", "Type", "Breaker", "ssh"), ("b1", "IdentifiedObject.name", "A", "ssh"),
                             ("b1", "IdentifiedObject.name", "B", "ssh"), ("b1", "IdentifiedObject.name", None, "ssh")],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    violations = triplets.validation.shacl.validate(data, rdflib.Graph().parse(data=shapes, format="turtle"),
                                                    engine=engine)
    assert enrich(violations, data=data)["TARGET"].tolist() == ["found 2 values: 'A', 'B'"]


def test_enrich_paths_with_steps():
    """A path that ends in rdf:type names the found class, a value over several steps that is an
    object names the object. A count of such values says nothing of the first KEY's own."""
    shapes = """@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix cim: <http://iec.ch/TC57/CIM100#> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
cim:S a sh:NodeShape ; sh:targetClass cim:Breaker ;
    sh:property [ sh:path ( cim:Equipment.EquipmentContainer cim:Bay.VoltageLevel rdf:type ) ; sh:in ( cim:Bay ) ] ,
        [ sh:path ( cim:Equipment.EquipmentContainer cim:Bay.VoltageLevel ) ; sh:class cim:Bay ] ,
        [ sh:path ( cim:Equipment.EquipmentContainer [ sh:inversePath cim:Equipment.EquipmentContainer ] ) ; sh:maxCount 1 ] ."""
    data = pandas.DataFrame([("b1", "Type", "Breaker", "eq"), ("b1", "Equipment.EquipmentContainer", "bay1", "eq"),
                             ("d1", "Type", "Disconnector", "eq"), ("d1", "Equipment.EquipmentContainer", "bay1", "eq"),
                             ("bay1", "Type", "Bay", "eq"), ("bay1", "Bay.VoltageLevel", "v1", "eq"),
                             ("v1", "Type", "VoltageLevel", "eq"), ("v1", "IdentifiedObject.name", "110", "eq")],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    shapes = rdflib.Graph().parse(data=shapes, format="turtle")
    violations = triplets.validation.shacl.validate(data, shapes, engine="pandas")
    found = enrich(violations, data=data, shapes=shapes).astype(object)
    found = found.where(found.notna(), None).set_index("VIOLATION_TYPE")
    assert set(found["KEY"]) == {"Equipment.EquipmentContainer"}
    assert found.loc["sh:in", "TARGET"] == "association target found, of type VoltageLevel"
    assert found.loc["sh:class", ["VALUE", "TARGET_ID", "TARGET_TYPE"]].tolist() == ["v1", "v1", "VoltageLevel"]
    assert found.loc["sh:maxCount", "TARGET"] is None


@pytest.mark.parametrize("nested", [False, True])
def test_enrich_instance_of_a_value_missing_over_several_keys(nested):
    """b1's container has no name: b1 is in both instances, and the finding is in the first one, not in the one
    without the first KEY of the path."""
    path = "[ sh:path ( cim:Equipment.EquipmentContainer cim:IdentifiedObject.name ) ; sh:minCount 1 ]"
    if nested:
        path = f"[ sh:path cim:Substation.Breaker ; sh:property {path} ]"
    shapes = rdflib.Graph().parse(data=f"""@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix cim: <http://iec.ch/TC57/CIM100#> .
cim:S a sh:NodeShape ; sh:targetClass cim:{"Substation" if nested else "Breaker"} ; sh:property {path} .""", format="turtle")
    data = pandas.DataFrame([("b1", "Type", "Breaker", "eq"), ("b1", "Equipment.EquipmentContainer", "bay1", "eq"),
                             ("bay1", "Type", "Bay", "eq"), ("s1", "Type", "Substation", "eq"), ("s1", "Substation.Breaker", "b1", "eq"),
                             ("b1", "Type", "Breaker", "ssh"), ("b1", "Switch.open", "true", "ssh")],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    violations = triplets.validation.shacl.validate(data, shapes, engine="pandas")
    enriched = enrich(violations, data=data, shapes=shapes)
    assert enriched[["ID", "INSTANCE_ID"]].values.tolist() == [["b1", "eq"]]


def test_enrich_target_of_a_type_path_below_a_property_shape():
    """The TARGET of a nested ( KEY rdf:type ) finding is the class that was found."""
    shapes = rdflib.Graph().parse(data="""@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix cim: <http://iec.ch/TC57/CIM100#> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
cim:S a sh:NodeShape ; sh:targetClass cim:Substation ; sh:property [ sh:path cim:Substation.Breaker ; sh:property [
    sh:path ( cim:Equipment.EquipmentContainer rdf:type ) ; sh:in ( cim:Line ) ] ] .""", format="turtle")
    data = pandas.DataFrame([("s1", "Type", "Substation", "eq"), ("s1", "Substation.Breaker", "b1", "eq"), ("b1", "Type", "Breaker", "eq"),
                             ("b1", "Equipment.EquipmentContainer", "bay1", "eq"), ("bay1", "Type", "Bay", "eq")],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    enriched = enrich(triplets.validation.shacl.validate(data, shapes, engine="pandas"), data=data, shapes=shapes)
    assert enriched["TARGET"].tolist() == ["association target found, of type Bay"]


@pytest.mark.parametrize("flavor", ["pandas", "polars", "duckdb"])
def test_enrich_warns_on_an_instance_id_the_data_lacks(flavor, caplog):
    """Findings of a model id the caller made (INSTANCE_ID rewritten) enriched with the data as
    parsed: no file and no duplicate values, logged; with the data the run validated, the model's (#263)."""
    shapes = """@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix cim: <http://iec.ch/TC57/CIM100#> .
cim:S a sh:NodeShape ; sh:targetClass cim:Breaker ; sh:property [ sh:path cim:IdentifiedObject.name ; sh:maxCount 1 ] ."""
    parsed = pandas.DataFrame([("d1", "Type", "Distribution", "f1"), ("d1", "label", "eq.xml", "f1"),
                               ("b1", "Type", "Breaker", "f1"), ("b1", "IdentifiedObject.name", "B1", "f1"),
                               ("d2", "Type", "Distribution", "f2"), ("d2", "label", "other.xml", "f2"),
                               ("b2", "Type", "Breaker", "f2"), ("b2", "IdentifiedObject.name", "B2", "f2"),
                               ("b2", "IdentifiedObject.name", "B2-again", "f2")],
                              columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    violations = triplets.validation.shacl.validate(parsed.assign(INSTANCE_ID="model"),
                                                    rdflib.Graph().parse(data=shapes, format="turtle"),
                                                    engine="pandas").assign(INSTANCE_ID="model")   # as a schema run names it
    data = parsed
    if flavor == "polars":
        data = pytest.importorskip("polars").from_pandas(parsed)
    elif flavor == "duckdb":
        connection = pytest.importorskip("duckdb").connect()
        connection.register("_rows", parsed)
        connection.execute("CREATE TABLE triplets AS SELECT * FROM _rows")
        data = connection
    columns = ["INSTANCE_ID", "INSTANCE_LABEL", "OBJECT_NAME", "TARGET"]
    with caplog.at_level("WARNING", logger="triplets.validation"):
        kept = enrich(violations, data=data)[columns].astype(object)
    assert kept.where(kept.notna(), None).values.tolist() == [["model", None, "B2", None]]
    assert "1 finding(s) name INSTANCE_ID(s) the data lacks (model)" in caplog.text
    caplog.clear()
    model = pandas.concat([parsed[~parsed["ID"].isin(["d1", "d2"])],   # the model's own metadata, not the files'
                           pandas.DataFrame([("m", "Type", "Distribution", "f"), ("m", "label", "model.xml", "f")],
                                            columns=parsed.columns)]).assign(INSTANCE_ID="model")
    with caplog.at_level("WARNING", logger="triplets.validation"):
        validated = enrich(violations, data=model)[columns]
    assert validated.values.tolist() == [["model", "model.xml", "B2", "found 2 values: 'B2', 'B2-again'"]]
    assert "the data lacks" not in caplog.text


@pytest.mark.parametrize("flavor", ["pandas", "polars", "arrow", "duckdb"])
def test_file_name_is_the_label_of_a_distribution(flavor):
    """INSTANCE_LABEL and the run's source read the label of the Distribution, wherever its rows
    are (#325); the label of any other object is data, and an instance without a Distribution has no file."""
    data = pandas.DataFrame([("o", "Type", "Island", "i1"), ("o", "label", "my label", "i1"),
                             ("d", "belongsToContainer", "grid.zip", "i1"), ("d", "label", "TP.xml", "i1"),
                             ("d", "Type", "Distribution", "i1"),
                             ("p", "Type", "Island", "i2"), ("p", "label", "other label", "i2")],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    if flavor == "polars":
        data = pytest.importorskip("polars").from_pandas(data)
    elif flavor == "arrow":
        data = pytest.importorskip("pyarrow").Table.from_pandas(data, preserve_index=False)
    elif flavor == "duckdb":
        connection = pytest.importorskip("duckdb").connect()
        connection.register("_rows", data)
        connection.execute("CREATE TABLE triplets AS SELECT * FROM _rows")
        data = connection
    shapes = """@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix cim: <http://iec.ch/TC57/CIM100#> .
cim:S a sh:NodeShape ; sh:targetClass cim:Island ; sh:property [ sh:path cim:label ; sh:maxLength 1 ] ."""
    violations = triplets.validation.shacl.validate(data, rdflib.Graph().parse(data=shapes, format="turtle"), engine="pandas")
    assert violations.attrs["validation"]["source"] == ["grid.zip/TP.xml"]
    labels = enrich(violations, data=data).set_index("ID")["INSTANCE_LABEL"]
    assert labels["o"] == "grid.zip/TP.xml" and pandas.isna(labels["p"])


@pytest.mark.parametrize("engine", ["pandas", "polars", "duckdb", "pyshacl"])
def test_source_is_the_validated_files(engine):
    """The run's source names the files of the instances in data_scope, not of the others in the data."""
    pytest.importorskip(engine)
    data = pandas.DataFrame([("o1", "Type", "Island", "a"), ("d1", "Type", "Distribution", "a"), ("d1", "label", "a.xml", "a"),
                             ("o2", "Type", "Island", "b"), ("d2", "Type", "Distribution", "b"), ("d2", "label", "b.xml", "b"),
                             ("o3", "Type", "Island", None), ("d3", "Type", "Distribution", None), ("d3", "label", "n.xml", None)],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    shapes = rdflib.Graph().parse(format="turtle", data="""@prefix sh: <http://www.w3.org/ns/shacl#> .
        @prefix cim: <http://iec.ch/TC57/CIM100#> . cim:S a sh:NodeShape ; sh:targetClass cim:Island ; sh:nodeKind sh:IRI .""")
    schema = {"EQ": {"ProfileMetadata": {"keyword": "EQ"}, "Island": {"type": "Class", "parameters": []}}}
    runs = [lambda scope: triplets.validation.shacl.validate(data, shapes, data_scope=scope, engine=engine)]
    if engine != "pyshacl":
        runs.append(lambda scope: triplets.validation.schema.validate_structure(data, schema, scope, "*", engine=engine))
        runs.append(lambda scope: triplets.validation.schema.validate_associations(data, schema, scope, "*", engine=engine))
    for run in runs:
        assert [run(scope).attrs["validation"]["source"] for scope in ("b", ["b", "a"], ["a", None], None)] == [
            ["b.xml"], ["a.xml", "b.xml"], ["a.xml", "n.xml"], ["a.xml", "b.xml", "n.xml"]]


def test_enrich_unknown_instance_warning_says_the_list_is_cut(caplog):
    violations = pandas.DataFrame({"ID": [LINE] * 7, "KEY": ["Conductor.length"] * 7, "VALUE": [None] * 7,
                                   "VIOLATION_TYPE": ["sh:minCount"] * 7, "MESSAGE": ["m"] * 7,
                                   "SEVERITY": ["Violation"] * 7, "SOURCE_SHAPE": ["s"] * 7, "INSTANCE_ID": [f"m{n}" for n in range(7)]})
    with caplog.at_level("WARNING", logger="triplets.validation"):
        enrich(violations, data=DATA)
    assert "7 finding(s) name INSTANCE_ID(s) the data lacks (m0, m1, m2, m3, m4, … (2 more))" in caplog.text


def test_target_type_is_a_class_before_a_description():
    """A target that one file states as rdf:Description and another as its class has the class."""
    data = pandas.DataFrame([("x1", "Type", "VoltageLevel", "i1"), ("x1", "Type", "Description", "i2"),
                             ("b1", "Type", "Breaker", "i2"), ("b1", "Equipment.EquipmentContainer", "x1", "i2")],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    violations = pandas.DataFrame([{"ID": "b1", "KEY": "Equipment.EquipmentContainer", "VALUE": "x1",
                                    "VIOLATION_TYPE": "sh:class", "MESSAGE": "m", "SEVERITY": "Violation",
                                    "SOURCE_SHAPE": None}])
    found = enrich(violations, data=data).iloc[0]
    assert (found["TARGET_TYPE"], found["TARGET"]) == ("VoltageLevel", "referenced object x1 found — VoltageLevel")


@pytest.mark.parametrize("to_flavor", [
    lambda frame: frame,
    lambda frame: frame.astype("string"),
    lambda frame: pytest.importorskip("pyarrow").Table.from_pandas(frame, preserve_index=False),
    lambda frame: pytest.importorskip("polars").from_pandas(frame),
], ids=["pandas", "pandas string", "pyarrow", "polars"])
@pytest.mark.parametrize("other_name, target", [(None, "VoltageLevel"), ("N2", 'VoltageLevel "N2"')])
def test_target_name_that_is_null(to_flavor, other_name, target):
    """A null VALUE (a cleared name) states nothing: another file's name counts, else the class alone."""
    name = "IdentifiedObject.name"
    data = pandas.DataFrame([("x1", "Type", "VoltageLevel", "i1"), ("x1", name, None, "i1"), ("x1", name, other_name, "i2"),
                             ("b1", "Type", "Breaker", "i1"), ("b1", "Equipment.EquipmentContainer", "x1", "i1")],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    violations = pandas.DataFrame([{"ID": "b1", "KEY": "Equipment.EquipmentContainer", "VALUE": "x1",
                                    "VIOLATION_TYPE": "sh:class", "MESSAGE": "m", "SEVERITY": "Violation",
                                    "SOURCE_SHAPE": None}])
    assert enrich(violations, data=to_flavor(data))["TARGET"].tolist() == [f"referenced object x1 found — {target}"]
