"""Tests for the SARIF 2.1.0 exporter (triplets.validation.sarif)."""
import io
import json
import re

from pathlib import Path
from urllib.parse import quote

import pandas
import pytest

pytest.importorskip("rdflib")

import triplets
from triplets.validation.report import to_sarif
from triplets.validation.sarif import build_sarif

SHAPE = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix cim: <http://iec.ch/TC57/CIM100#> .

cim:NameShape a sh:NodeShape ;
    sh:targetClass cim:ACLineSegment ;
    sh:name "Line completeness" ;
    sh:description "Lines carry a name and a length." ;
    sh:property [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ;
                  sh:message "every line needs a name" ] ;
    sh:property [ sh:path cim:Conductor.length ; sh:minCount 1 ; sh:severity sh:Warning ] .
"""


def frame(count=8):
    """count nameless, lengthless lines + the instance meta rows."""
    rows = [(f"{i:08d}-2222-3333-4444-555555555555", "Type", "ACLineSegment", "g1")
            for i in range(count)]
    rows += [("dddddddd-2222-3333-4444-555555555555", "Type", "Distribution", "g1"),
             ("dddddddd-2222-3333-4444-555555555555", "label", "Svedala EQ.xml", "g1")]
    return pandas.DataFrame(rows, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])


@pytest.fixture(scope="module")
def shapes():
    import rdflib
    graph = rdflib.Graph()
    graph.parse(data=SHAPE, format="turtle")
    return triplets.validation.shacl.compile(graph)


@pytest.fixture(scope="module")
def violations(shapes):
    data = frame()
    violations = triplets.validation.shacl.validate(data, shapes, engine="pandas")   # 8 name + 8 length violations
    return triplets.validation.report.enrich(violations, data=data, shapes=shapes)


def test_document_skeleton(violations):
    document = build_sarif(violations)
    assert document["version"] == "2.1.0"
    assert document["$schema"].endswith("sarif-schema-2.1.0.json")
    run = document["runs"][0]
    assert run["tool"]["driver"]["name"] == "triplets-shacl"
    for result in run["results"]:
        assert run["tool"]["driver"]["rules"][result["ruleIndex"]]["id"] == result["ruleId"]


def test_grouped_default(violations):
    run = build_sarif(violations)["runs"][0]
    assert len(run["results"]) == 2                      # one per rule, not 16
    by_level = {result["level"]: result for result in run["results"]}
    error = by_level["error"]                            # name shape: default severity
    assert error["occurrenceCount"] == 8
    assert "8 finding(s), 8 object(s)" in error["message"]["text"]
    assert "every line needs a name" in error["message"]["text"]
    assert "…" in error["message"]["text"]               # first 3 … last 3
    assert len(error["locations"]) == 6
    assert by_level["warning"]["occurrenceCount"] == 8   # sh:severity sh:Warning

    logical = error["locations"][0]["logicalLocations"][0]
    assert logical["fullyQualifiedName"].startswith("ACLineSegment/")
    assert error["locations"][0]["physicalLocation"]["artifactLocation"]["uri"] == "Svedala%20EQ.xml"
    assert error["properties"]["count"] == 8
    assert len(error["properties"]["sampleIDs"]) == 6


def test_small_group_lists_all(shapes):
    data = frame(count=2)
    violations = triplets.validation.report.enrich(triplets.validation.shacl.validate(data, shapes, engine="pandas"),
                                                   data=data, shapes=shapes)
    result = build_sarif(violations)["runs"][0]["results"][0]
    assert result["occurrenceCount"] == 2
    assert len(result["locations"]) == 2
    assert "…" not in result["message"]["text"]


def test_ungrouped(violations):
    run = build_sarif(violations, group=False)["runs"][0]
    assert len(run["results"]) == 16                     # one per violation row
    result = run["results"][0]
    assert "occurrenceCount" not in result
    assert len(result["locations"]) == 1
    assert result["properties"]["objectType"] == "ACLineSegment"
    assert "value" not in result["properties"]           # nulls dropped


def test_message_blocks_prefixed(violations):
    """One line per origin, each prefixed with where it came from — same tags
    as the sh:ValidationReport resultMessages. [shacl_message] marks text taken
    verbatim from the shape's own sh:message; engine-worded text is [engine_message]."""
    results = build_sarif(violations)["runs"][0]["results"]
    texts = {result["level"]: result["message"]["text"] for result in results}
    assert texts["error"].startswith("[shacl_message] every line needs a name")  # authored, verbatim
    assert texts["warning"].startswith("[engine_message] ")                        # engine default text
    lines = texts["error"].split("\n")
    assert "[shacl_path] IdentifiedObject.name" in lines
    assert any(line == "[context_count] 8 finding(s), 8 object(s)" for line in lines)
    assert any(line.startswith("[context_examples] ") for line in lines)


def test_grouped_shows_every_value_of_one_object(violations):
    """Several findings of one rule on one ID (a sh:sparql rule whose focus is a constant and
    whose ?value is the bad object): one object, and every finding is counted and shown."""
    values = ["bad-1", "bad-2", "bad-3"]
    findings = violations[violations["SEVERITY"] == "Violation"].head(3).assign(ID="IDchecks", VALUE=values)
    [result] = build_sarif(findings)["runs"][0]["results"]
    lines = result["message"]["text"].split("\n")
    assert "[context_count] 3 finding(s), 1 object(s)" in lines
    [examples] = [line for line in lines if line.startswith("[context_examples] ")]
    assert all(f"= '{value}'" in examples for value in values)
    assert result["properties"]["sampleValues"] == values
    assert result["occurrenceCount"] == len(result["locations"]) == 3


@pytest.mark.parametrize("count", [2, 8])
def test_examples_name_an_object_in_two_files_once(violations, count):
    """Every finding is counted and located, each object is named once."""
    findings = violations[violations["SEVERITY"] == "Violation"].head(count)
    findings = findings.loc[findings.index.repeat(2)].reset_index(drop=True)
    findings["INSTANCE_LABEL"] = ["EQ.xml", "SSH.xml"] * count
    [result] = build_sarif(findings)["runs"][0]["results"]
    lines = result["message"]["text"].split("\n")
    assert f"[context_count] {2 * count} finding(s), {count} object(s)" in lines
    [examples] = [line.removeprefix("[context_examples] ") for line in lines if line.startswith("[context_examples] ")]
    objects = examples.replace(" … ", ", ").split(", ")
    assert len(objects) == len(set(objects)) == min(count, 4)
    assert len(result["locations"]) == min(2 * count, 6)


def test_examples_show_that_objects_are_left_out(violations):
    """The first and the last samples are one object: the others are the ellipsis."""
    findings = violations[violations["SEVERITY"] == "Violation"].head(8)
    one = findings.head(1)
    findings = pandas.concat([one] * 3 + [findings] + [one] * 3)
    [result] = build_sarif(findings)["runs"][0]["results"]
    assert result["message"]["text"].split("[context_examples] ")[1].split("\n")[0].endswith(" …")


@pytest.mark.parametrize("line", [None, float("nan")])
def test_source_without_a_line_is_the_whole_file(violations, line):
    [result, *_] = build_sarif(violations.assign(SOURCE_URI="eq.xml", SOURCE_LINE=line))["runs"][0]["results"]
    assert result["locations"][0]["physicalLocation"] == {"artifactLocation": {"uri": "eq.xml"},
                                                          "region": {"startLine": 1, "endLine": 1}}


def test_rules_metadata(violations):
    rules = build_sarif(violations)["runs"][0]["tool"]["driver"]["rules"]
    assert len(rules) == 2
    for rule in rules:
        assert rule["id"].endswith("/sh:minCount")
        assert rule["shortDescription"]["text"] == "SHACL Line completeness (8×)"  # sh:name + grouped count
        assert rule["fullDescription"]["text"] == "Lines carry a name and a length."
        assert rule["properties"]["constraint"] == "sh:minCount"


def test_rule_help(violations):
    """Every rule carries help (text + markdown): the authored sh:message, path,
    expected value and a link to the constraint's SHACL spec section; no schema
    context without the rdf_map, no Shape line for an anonymous property shape."""
    rules = build_sarif(violations)["runs"][0]["tool"]["driver"]["rules"]
    helps = {rule["defaultConfiguration"]["level"]: rule["help"] for rule in rules}
    assert all(set(rule_help) == {"text", "markdown"} for rule_help in helps.values())
    markdown = helps["error"]["markdown"]
    for line in ("- every line needs a name", "- Path: `IdentifiedObject.name`",
                 "- Expected: at least 1 value(s)",
                 "- Constraint: [sh:minCount](https://www.w3.org/TR/shacl/#MinCountConstraintComponent)"):
        assert line in markdown
    assert "Constraint: sh:minCount — https://www.w3.org/TR/shacl/#MinCountConstraintComponent" \
        in helps["error"]["text"]
    assert "fewer than" not in helps["warning"]["text"]           # engine wording is per result
    assert all("Schema context" not in rule_help["text"] and "Shape:" not in rule_help["text"]
               for rule_help in helps.values())


def test_rule_help_source_and_tool_link():
    """Bare frame: an authored multi-line message stays one list item; an http
    shape IRI and the single shapes file name the source; triplets:* findings
    link the triplets docs."""
    violations = pandas.DataFrame(
        [[None, None, None, "triplets:invalidSparql", "first line\n  second line", "Warning",
          "http://iec.ch/TC57/CIM100#NameShape", "shacl"]],
        columns=["ID", "KEY", "VALUE", "VIOLATION_TYPE", "MESSAGE", "SEVERITY", "SOURCE_SHAPE",
                 "MESSAGE_SOURCE"])
    violations.attrs["validation"] = {"references": ["shapes.ttl"]}
    markdown = build_sarif(violations)["runs"][0]["tool"]["driver"]["rules"][0]["help"]["markdown"]
    assert markdown.split("\n") == [
        "### What this checks", "- first line second line", "",
        "### Source", "- Shape: http://iec.ch/TC57/CIM100#NameShape", "- File: shapes.ttl",
        "- Constraint: [triplets:invalidSparql](https://github.com/Haigutus/triplets/blob/main/docs/validation.md)"]


def test_unenriched_frame_and_null_id():
    violations = pandas.DataFrame(
        [[None, "IdentifiedObject.name", None, "triplets:invalidSparql",
          "oxigraph rejected the query", "Warning", "urn:shape"]],
        columns=["ID", "KEY", "VALUE", "VIOLATION_TYPE", "MESSAGE", "SEVERITY", "SOURCE_SHAPE"])
    result = build_sarif(violations)["runs"][0]["results"][0]
    assert result["level"] == "warning"
    assert "locations" not in result                     # no ID → no locations
    assert result["message"]["text"].startswith("[engine_message] oxigraph rejected")


def test_rule_title_fallback_for_unnamed_shapes():
    """Unnamed SHACL shapes get "SHACL <attr> <violation type>" as the alert title
    instead of GitHub dumping the raw message text."""
    violations = pandas.DataFrame(
        [["id1", "EnergyConsumer.q", "1", "triplets:lexicalForm", "narrower form",
          "Warning", "n0f320cdb3"]],
        columns=["ID", "KEY", "VALUE", "VIOLATION_TYPE", "MESSAGE", "SEVERITY", "SOURCE_SHAPE"])
    rule = build_sarif(violations)["runs"][0]["tool"]["driver"]["rules"][0]
    assert rule["name"] == "SHACL EnergyConsumer.q triplets:lexicalForm (1×)"


def test_message_fallback_generated():
    violations = pandas.DataFrame(
        [["id1", "Conductor.length", "-4", "sh:minInclusive", None, "Violation", None]],
        columns=["ID", "KEY", "VALUE", "VIOLATION_TYPE", "MESSAGE", "SEVERITY", "SOURCE_SHAPE"])
    document = build_sarif(violations)
    result = document["runs"][0]["results"][0]
    assert "Conductor.length: sh:minInclusive constraint violated" in result["message"]["text"]
    assert document["runs"][0]["tool"]["driver"]["rules"][0]["id"] == "sh:minInclusive"


def test_export_paths_and_memory(violations, tmp_path):
    target = tmp_path / "out.sarif"
    to_sarif(violations, path=target)
    on_disk = json.loads(target.read_text(encoding="utf-8"))

    buffer = to_sarif(violations, export_to_memory=True)
    assert isinstance(buffer, io.BytesIO) and buffer.name == "report.sarif"
    assert json.loads(buffer.read().decode("utf-8")) == on_disk

    as_str = to_sarif(violations, path=str(tmp_path / "out2.sarif"))
    assert Path(as_str).exists()


def test_exporter_runs_enrichment(shapes):
    """Passing the sources to to_sarif enriches internally."""
    data = frame(count=2)
    violations = triplets.validation.shacl.validate(data, shapes, engine="pandas")   # no context
    document = build_sarif(violations)
    assert "logicalLocations" in json.dumps(document)    # works without enrichment too

    buffer = to_sarif(violations, data=data, shapes=shapes, export_to_memory=True)
    document = json.loads(buffer.read().decode("utf-8"))
    rule = document["runs"][0]["tool"]["driver"]["rules"][0]
    assert rule["shortDescription"]["text"] == "SHACL Line completeness (2×)"
    uri = document["runs"][0]["results"][0]["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
    assert uri == "Svedala%20EQ.xml"


def test_accessor(violations):
    buffer = violations.validation.report.to_sarif(export_to_memory=True)
    assert json.loads(buffer.read().decode("utf-8"))["version"] == "2.1.0"
    enriched = violations.validation.report.enrich()
    assert "OBJECT_NAME" in enriched.columns


def test_null_id_rows_keep_stamped_locations():
    """Shape-level rows (null ID) with externally stamped source columns get a
    physicalLocation — GitHub rejects location-less results."""
    violations = pandas.DataFrame(
        [[None, "IdentifiedObject.name", None, "triplets:invalidSparql",
          "query rejected", "Warning", "urn:shape"]],
        columns=["ID", "KEY", "VALUE", "VIOLATION_TYPE", "MESSAGE", "SEVERITY", "SOURCE_SHAPE"])
    violations["SOURCE_URI"] = "shapes/equipment.ttl"
    violations["SOURCE_LINE"] = 42
    location = build_sarif(violations)["runs"][0]["results"][0]["locations"][0]
    assert "logicalLocations" not in location                  # no focus object
    assert location["physicalLocation"]["artifactLocation"]["uri"] == "shapes/equipment.ttl"
    assert location["physicalLocation"]["region"]["startLine"] == 42


def test_tool_findings_fall_back_to_shapes_artifact():
    """A bare tool finding (no ID, no stamps) points at the shapes file from
    the run metadata — whole-file region, so GitHub can display it."""
    violations = pandas.DataFrame(
        [[None, None, None, "triplets:invalidSparql", "m", "Violation", "s"]],
        columns=["ID", "KEY", "VALUE", "VIOLATION_TYPE", "MESSAGE", "SEVERITY", "SOURCE_SHAPE"])
    violations.attrs["validation"] = {"source": ["grid.xml"], "references": ["shapes.ttl"]}
    result = build_sarif(violations)["runs"][0]["results"][0]
    physical = result["locations"][0]["physicalLocation"]
    assert physical["artifactLocation"]["uri"] == "shapes.ttl"   # not the data file
    assert physical["region"] == {"startLine": 1, "endLine": 1}


def test_official_schema_conformance(violations):
    """Every output shape validates against the official OASIS SARIF 2.1.0
    JSON schema (vendored in tests/data)."""
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((Path(__file__).parent / "data" / "sarif-schema-2.1.0.json")
                        .read_text(encoding="utf-8"))
    document = build_sarif(violations)
    assert all("help" in rule for rule in document["runs"][0]["tool"]["driver"]["rules"])
    jsonschema.validate(document, schema)                              # grouped, enriched
    jsonschema.validate(build_sarif(violations, group=False), schema)  # per-violation

    minimal = pandas.DataFrame(                                        # unenriched, null ID
        [[None, "IdentifiedObject.name", None, "triplets:invalidSparql",
          "engine rejected the query", "Warning", None]],
        columns=["ID", "KEY", "VALUE", "VIOLATION_TYPE", "MESSAGE", "SEVERITY", "SOURCE_SHAPE"])
    jsonschema.validate(build_sarif(minimal), schema)

    minimal.attrs["validation"] = {"language": "rdfs", "skipped_shapes": ["X: datatype conflict"],
                                   "skipped_components": ["sh:qualifiedValueShape"]}
    document = build_sarif(minimal)                                    # notifications, no timestamps
    assert document["runs"][0]["invocations"][0]["toolConfigurationNotifications"]
    assert document["runs"][0]["tool"]["driver"]["rules"][0]["properties"]["tags"]
    jsonschema.validate(document, schema)


def _schema_violations():
    """One xsd:minOccurs finding of a schema run."""
    schema = {"EQ": {"ACLineSegment": {"type": "Class", "namespace": "http://iec.ch/TC57/CIM100#",
                                       "parameters": ["IdentifiedObject.name"]},
                     "IdentifiedObject.name": {"type": "Attribute", "xsd:minOccours": "1", "xsd:maxOccours": "1",
                                               "xsd:type": "xsd:string"}}}
    return triplets.validation.schema.validate_structure(frame(1), schema, rdf_map_scope="EQ", engine="pandas")


def test_one_log_for_a_schema_run_and_a_shacl_run(violations, tmp_path):
    """A list of frames is one log with one run per frame, each named by its own language
    and equal to the run of that frame alone."""
    jsonschema = pytest.importorskip("jsonschema")
    schema_violations = _schema_violations()
    document = build_sarif([schema_violations, violations])
    jsonschema.validate(document, json.loads((Path(__file__).parent / "data" / "sarif-schema-2.1.0.json")
                                             .read_text(encoding="utf-8")))
    assert [run["tool"]["driver"]["name"] for run in document["runs"]] == ["triplets-rdfs", "triplets-shacl"]
    assert document["runs"] == [build_sarif(schema_violations)["runs"][0], build_sarif(violations)["runs"][0]]
    assert [rule["id"] for rule in document["runs"][0]["tool"]["driver"]["rules"]] \
        == ["EQ:ACLineSegment.IdentifiedObject.name/xsd:minOccurs"]
    assert document["runs"][0]["properties"]["language"] == "rdfs"
    for run in document["runs"]:                                   # ruleIndex is per run
        for result in run["results"]:
            assert run["tool"]["driver"]["rules"][result["ruleIndex"]]["id"] == result["ruleId"]

    path = to_sarif([schema_violations, violations], data=frame(), path=tmp_path / "both.sarif")
    written = json.loads(Path(path).read_text(encoding="utf-8"))
    assert [run["tool"]["driver"]["name"] for run in written["runs"]] == ["triplets-rdfs", "triplets-shacl"]
    uris = {location["physicalLocation"]["artifactLocation"]["uri"]
            for run in written["runs"] for result in run["results"] for location in result["locations"]}
    assert uris == {quote("Svedala EQ.xml")}                       # data= enriched every frame


def test_frames_of_one_language_are_joined_first(violations):
    """Two frames of one language would be two runs of one tool: ValueError naming the
    language. A tuple is a list of frames; no frame is a log without runs."""
    schema_violations = _schema_violations()
    for frames in ([violations, violations], (schema_violations, violations, schema_violations)):
        with pytest.raises(ValueError, match="(shacl|rdfs).*concat_violations"):
            build_sarif(frames)
    with pytest.raises(ValueError, match="rdfs"):
        to_sarif([schema_violations, schema_violations], export_to_memory=True)
    joined = triplets.validation.report.concat_violations([schema_violations, schema_violations])
    assert [run["tool"]["driver"]["name"] for run in build_sarif((joined, violations))["runs"]] \
        == ["triplets-rdfs", "triplets-shacl"]
    assert build_sarif([])["runs"] == []
    # an empty frame without metadata (a clean run joined with pandas.concat) is no run and no clash
    bare = pandas.DataFrame(columns=schema_violations.columns)
    assert [run["tool"]["driver"]["name"] for run in build_sarif([bare, violations])["runs"]] == ["triplets-shacl"]
    assert build_sarif([bare])["runs"] == []
    clean = schema_violations.iloc[0:0]                               # a clean run with its metadata is a run
    assert [run["tool"]["driver"]["name"] for run in build_sarif([clean, violations])["runs"]] \
        == ["triplets-rdfs", "triplets-shacl"]


def test_language_of_a_frame_without_run_metadata(violations):
    """A frame without run metadata: schema rows alone are an RDFS run, anything else SHACL."""
    def bare(rows):
        rows = rows.copy()
        rows.attrs = {}
        return rows

    run = build_sarif(bare(_schema_violations()))["runs"][0]
    assert run["tool"]["driver"]["name"] == "triplets-rdfs"
    assert run["tool"]["driver"]["rules"][0]["name"].startswith("RDFS ")
    assert "[rdfs_path] IdentifiedObject.name" in run["results"][0]["message"]["text"]
    report = triplets.validation.shacl_report.violations_to_report_graph(bare(_schema_violations()))
    assert "[rdfs_profile] EQ" in {str(term) for term in report.objects()}
    mixed = pandas.concat([_schema_violations(), violations], ignore_index=True)
    assert not mixed.attrs                                          # pandas.concat drops differing attrs
    for rows in (bare(violations), mixed, bare(_schema_violations()).iloc[0:0]):
        assert build_sarif(rows)["runs"][0]["tool"]["driver"]["name"] == "triplets-shacl"


def test_github_code_scanning_requirements(violations):
    """GitHub code-scanning ingestion rules (docs.github.com, 'SARIF support
    for code scanning'): driver.name, a non-empty message.text per result,
    the level vocabulary, unique rule ids resolvable via ruleIndex, and
    repo-relative artifact URIs (absolute paths/URIs cannot be annotated).
    The grouped default also keeps results far under the 25,000-per-run cap."""
    run = build_sarif(violations)["runs"][0]
    assert run["tool"]["driver"]["name"]
    rule_ids = [rule["id"] for rule in run["tool"]["driver"]["rules"]]
    assert len(rule_ids) == len(set(rule_ids))
    assert all(rule["help"]["text"].strip() for rule in run["tool"]["driver"]["rules"])
    assert len(run["results"]) <= 25_000
    for result in run["results"]:
        assert result["message"]["text"].strip()
        assert result["level"] in {"none", "note", "warning", "error"}
        assert rule_ids[result["ruleIndex"]] == result["ruleId"]
        for location in result.get("locations", []):
            uri = location["physicalLocation"]["artifactLocation"]["uri"]
            assert "://" not in uri and not uri.startswith("/")


XML = """<?xml version="1.0" encoding="UTF-8"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
         xmlns:cim="http://iec.ch/TC57/CIM100#">
  <cim:ACLineSegment rdf:ID="_aaaaaaaa-2222-3333-4444-555555555555">
    <cim:IdentifiedObject.name>L1</cim:IdentifiedObject.name>
  </cim:ACLineSegment>
  <cim:ACLineSegment rdf:ID="_bbbbbbbb-2222-3333-4444-555555555555">
    <cim:Conductor.length>7</cim:Conductor.length>
  </cim:ACLineSegment>
</rdf:RDF>
"""
# object definitions on lines 4 and 7; L1's name property on line 5


def test_regions_from_sources(shapes, tmp_path):
    """sources= locates the violating objects in the XML text: the region
    points at the violated property's line, or the object definition."""
    xml = tmp_path / "grid EQ.xml"
    xml.write_text(XML, encoding="utf-8")
    data = pandas.read_RDF([str(xml)])
    violations = triplets.validation.report.enrich(triplets.validation.shacl.validate(data, shapes, engine="pandas"),
                                                   data=data, shapes=shapes)

    run = build_sarif(violations, group=False, sources=[str(xml)])["runs"][0]
    regions = {(result["properties"]["id"], result["properties"]["key"]):
               result["locations"][0]["physicalLocation"] for result in run["results"]}

    # 'a' misses Conductor.length (not in its element) → object definition line
    a_length = regions[("aaaaaaaa-2222-3333-4444-555555555555", "Conductor.length")]
    assert a_length["region"]["startLine"] == 4
    # 'b' misses IdentifiedObject.name → its object definition line
    b_name = regions[("bbbbbbbb-2222-3333-4444-555555555555", "IdentifiedObject.name")]
    assert b_name["region"]["startLine"] == 7
    assert b_name["artifactLocation"]["uri"].endswith("grid%20EQ.xml")


def test_region_points_at_property_line(tmp_path):
    """A value violation lands on the property element's own line."""
    import rdflib
    shape = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix cim: <http://iec.ch/TC57/CIM100#> .
cim:ShortName a sh:NodeShape ; sh:targetClass cim:ACLineSegment ;
    sh:property [ sh:path cim:IdentifiedObject.name ; sh:maxLength 1 ] .
"""
    graph = rdflib.Graph(); graph.parse(data=shape, format="turtle")
    xml = tmp_path / "grid.xml"
    xml.write_text(XML, encoding="utf-8")
    data = pandas.read_RDF([str(xml)])
    violations = triplets.validation.report.enrich(triplets.validation.shacl.validate(data, graph, engine="pandas"),
                                                   data=data, shapes=graph)

    run = build_sarif(violations, sources=[str(xml)])["runs"][0]
    region = run["results"][0]["locations"][0]["physicalLocation"]["region"]
    # whole-line region, explicitly bounded — start-only regions break GitHub;
    # the located line's text rides along as the SARIF-native snippet
    assert region == {"startLine": 5, "endLine": 5,
                      "snippet": {"text": "<cim:IdentifiedObject.name>L1</cim:IdentifiedObject.name>"}}


def test_regions_schema_and_github_shape(shapes, tmp_path):
    """Documents with regions still validate against the official schema."""
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((Path(__file__).parent / "data" / "sarif-schema-2.1.0.json")
                        .read_text(encoding="utf-8"))
    xml = tmp_path / "grid.xml"
    xml.write_text(XML, encoding="utf-8")
    data = pandas.read_RDF([str(xml)])
    violations = triplets.validation.report.enrich(triplets.validation.shacl.validate(data, shapes, engine="pandas"),
                                                   data=data, shapes=shapes)
    jsonschema.validate(build_sarif(violations, sources=[str(xml)]), schema)
    jsonschema.validate(build_sarif(violations, group=False, sources=[str(xml)]), schema)


def test_sources_absent_ids_fall_back(shapes):
    """IDs not found in the sources keep the enrichment-label location."""
    data = frame(count=2)
    violations = triplets.validation.report.enrich(triplets.validation.shacl.validate(data, shapes, engine="pandas"),
                                                   data=data, shapes=shapes)
    run = build_sarif(violations, sources=[])["runs"][0]           # nothing locatable
    location = run["results"][0]["locations"][0]
    assert location["physicalLocation"]["artifactLocation"]["uri"] == "Svedala%20EQ.xml"
    # whole-file convention — GitHub needs region.startLine to display at all
    assert location["physicalLocation"]["region"] == {"startLine": 1, "endLine": 1}


def bare(profiles, language=None, constraint="sh:minCount", **meta):
    """One-rule bare frame, one row per PROFILE cell."""
    violations = pandas.DataFrame(
        [["id1", "IdentifiedObject.name", None, constraint, "m", "Violation", "urn:shape", profile]
         for profile in profiles],
        columns=["ID", "KEY", "VALUE", "VIOLATION_TYPE", "MESSAGE", "SEVERITY", "SOURCE_SHAPE", "PROFILE"])
    if language or meta:
        violations.attrs["validation"] = {**({"language": language} if language else {}), **meta}
    return violations


def test_rule_tags():
    """Tags: language, constraint, each profile of the rule (all rows, first
    seen) — distinct, at most 10 (what GitHub keeps)."""
    tags = lambda violations: build_sarif(violations)["runs"][0]["tool"]["driver"]["rules"][0]["properties"]["tags"]
    assert tags(bare([None])) == ["shacl", "sh:minCount"]                      # bare frame: shacl
    assert tags(bare([["EQ", "OP"], ["OP", "SC"], "SSH", None], language="rdfs",
                     constraint="xsd:minOccurs")) == ["rdfs", "xsd:minOccurs", "EQ", "OP", "SC", "SSH"]
    many = tags(bare([[f"P{index}" for index in range(12)]], language="rdfs"))
    assert many == ["rdfs", "sh:minCount", *(f"P{index}" for index in range(8))]
    assert tags(bare([["rdfs", "EQ"]], language="rdfs")) == ["rdfs", "sh:minCount", "EQ"]   # no duplicates


def test_tool_name_per_language():
    name = lambda violations: build_sarif(violations)["runs"][0]["tool"]["driver"]["name"]
    assert name(bare([None])) == "triplets-shacl"                              # no metadata
    assert name(bare([None], language="shacl")) == "triplets-shacl"
    assert name(bare([None], language="rdfs")) == "triplets-rdfs"


def test_skipped_entries_as_configuration_notifications():
    """One warning notification per skipped shape / component on
    invocations[0], each kind the run has declared with a title in
    tool.driver.notifications; the run property bag keeps the lists; no
    timestamps still gives a valid invocation (executionSuccessful)."""
    meta = {"skipped_shapes": ["A: datatype conflict", "profile XX: no schema"],
            "skipped_components": ["sh:qualifiedValueShape"]}
    run = build_sarif(bare([None], language="rdfs", **meta))["runs"][0]
    assert run["invocations"] == [{"executionSuccessful": True, "toolConfigurationNotifications": [
        {"descriptor": {"id": "triplets/skippedShape"}, "level": "warning",
         "message": {"text": "A: datatype conflict"}},
        {"descriptor": {"id": "triplets/skippedShape"}, "level": "warning",
         "message": {"text": "profile XX: no schema"}},
        {"descriptor": {"id": "triplets/skippedComponent"}, "level": "warning",
         "message": {"text": "sh:qualifiedValueShape"}}]}]
    assert run["properties"] == {"language": "rdfs", **meta}
    assert run["tool"]["driver"]["notifications"] == [
        {"id": "triplets/skippedShape", "shortDescription": {"text": "Shape not evaluated"}},
        {"id": "triplets/skippedComponent", "shortDescription": {"text": "Constraint component not evaluated"}}]

    timed = build_sarif(bare([None], generated_at="2026-01-01T00:00:00+00:00",
                             skipped_shapes=["A"], skipped_components=[]))["runs"][0]["invocations"][0]
    assert list(timed) == ["executionSuccessful", "endTimeUtc", "toolConfigurationNotifications"]
    assert len(timed["toolConfigurationNotifications"]) == 1
    one_kind = build_sarif(bare([None], skipped_shapes=["A"], skipped_components=[]))["runs"][0]
    assert [descriptor["id"] for descriptor in one_kind["tool"]["driver"]["notifications"]] == ["triplets/skippedShape"]
    clean = build_sarif(bare([None], skipped_shapes=[], skipped_components=[]))["runs"][0]
    assert "invocations" not in clean and "notifications" not in clean["tool"]["driver"]


def test_profile_cells_as_tags_and_text():
    """A PROFILE cell is a list, tuple, numpy array or text; nulls and empty
    strings name no profile."""
    import numpy
    from triplets.validation.shacl_report import profile_text

    tags = lambda violations: build_sarif(violations)["runs"][0]["tool"]["driver"]["rules"][0]["properties"]["tags"]
    assert tags(bare([numpy.array(["EQ"], dtype=object), ["OP", None, ""], ("SC",), "SSH", ""])) \
        == ["shacl", "sh:minCount", "EQ", "OP", "SC", "SSH"]
    assert tags(bare(["EQ, OP", " OP,SC ,", "EQ,  SSH"])) == ["shacl", "sh:minCount", "EQ", "OP", "SC", "SSH"]
    assert profile_text(numpy.array(["EQ", "OP"], dtype=object)) == "EQ, OP"
    assert profile_text(numpy.array([], dtype=object)) is None
    assert profile_text(["EQ", None]) == "EQ"
    assert profile_text(["EQ", "OP"]) == profile_text(("EQ", "OP")) == profile_text("EQ, OP") == "EQ, OP"
    assert profile_text(None) is profile_text(float("nan")) is profile_text([]) is profile_text("") is None


def test_tags_equal_after_csv_and_excel_round_trip():
    """A frame written to csv or Excel and read back holds its profiles as text
    ("EQ, OP"): the export gives the tags of the direct export."""
    pytest.importorskip("openpyxl")
    violations = bare([["EQ", "OP"], ["OP", "SC"], None])
    tags = lambda frame: build_sarif(frame)["runs"][0]["tool"]["driver"]["rules"][0]["properties"]["tags"]
    for read_back in (pandas.read_csv(violations.validation.report.to_csv(export_to_memory=True)[0]),
                      pandas.read_excel(violations.validation.report.to_excel(export_to_memory=True),
                                        sheet_name="violations")):
        assert read_back["PROFILE"].tolist()[:2] == ["EQ, OP", "OP, SC"]
        assert tags(read_back) == tags(violations) == ["shacl", "sh:minCount", "EQ", "OP", "SC"]


def file_names(document):
    """Every data file name of a SARIF log: the result locations and the run's source list."""
    run = document["runs"][0]
    return {location["physicalLocation"]["artifactLocation"]["uri"]
            for result in run["results"] for location in result["locations"]} | set(run["properties"]["source"])


def parsed_run(root, parse_path):
    """repo layout under *root* (models/grid.xml, shapes/shapes.ttl) → the file
    parsed by *parse_path* and validated: (data, violations)."""
    (root / "models").mkdir(parents=True)
    (root / "shapes").mkdir()
    (root / "models" / "grid.xml").write_text(XML, encoding="utf-8")
    (root / "shapes" / "shapes.ttl").write_text(SHAPE, encoding="utf-8")
    data = pandas.read_RDF([parse_path])
    return data, data.validation.shacl.validate(str(root / "shapes" / "shapes.ttl"), engine="pandas")


@pytest.mark.parametrize("group", [True, False])
def test_source_root_end_to_end(tmp_path, group):
    """A file parsed by its absolute path, validated, exported with source_root:
    every data file name of the log is the same root-relative name — located
    by sources=, located before the export, or from the label alone. The
    shapes file of a run is a file name without directories and stays one."""
    root = tmp_path / "repo"
    model = str(root / "models" / "grid.xml")
    data, violations = parsed_run(root, model)
    enriched = violations.validation.report.enrich(data=data)
    assert violations.attrs["validation"]["source"] == [model]
    assert set(enriched["INSTANCE_LABEL"]) == {model}

    documents = {
        "sources": build_sarif(enriched, group=group, sources=[model], source_root=root),
        "located": build_sarif(enriched.validation.report.locate(sources=[model]), group=group, source_root=root),
        "label": build_sarif(enriched, group=group, source_root=root),
        "accessor": json.loads(violations.validation.report.to_sarif(data=data, group=group, sources=[model],
                                                                     source_root=root,
                                                                     export_to_memory=True).read()),
    }
    for flow, document in documents.items():
        assert file_names(document) == {"models/grid.xml"}, flow
        assert str(root) not in json.dumps(document), flow
        run = document["runs"][0]
        assert run["properties"]["references"] == ["shapes.ttl"], flow
        assert "File: shapes.ttl" in run["tool"]["driver"]["rules"][0]["help"]["text"], flow
        regions = {location["physicalLocation"]["region"]["startLine"]
                   for result in run["results"] for location in result["locations"]}
        assert regions == ({1} if flow == "label" else {4, 7}), flow
    assert build_sarif(enriched, group=group, sources=[model])["runs"][0]["properties"]["source"] == [model]


def test_source_root_relative_parse_path(tmp_path, monkeypatch, caplog):
    """A file parsed by a relative path keeps that name in every place, also
    with the working directory below the root: no name is joined with it."""
    root = tmp_path / "repo"
    (root / "work").mkdir(parents=True)
    monkeypatch.chdir(root / "work")
    data, violations = parsed_run(root, "../models/grid.xml")
    enriched = violations.validation.report.enrich(data=data)

    with caplog.at_level("WARNING", logger="triplets.validation.locations"):
        documents = [build_sarif(enriched, sources=["../models/grid.xml"], source_root=source_root)
                     for source_root in (root, "..")]
        documents.append(build_sarif(enriched.validation.report.locate(sources=["../models/grid.xml"]),
                                     source_root=root))
        documents.append(build_sarif(enriched, source_root=root))
    for document in documents:
        assert file_names(document) == {"../models/grid.xml"}
    assert not caplog.records                                          # a relative name is not "outside"


def test_source_root_outside_names_one_warning(tmp_path, caplog):
    """A file outside the root keeps its absolute name in every place; one
    warning per export names it once, the same text from both exporters."""
    model = str(tmp_path / "repo" / "models" / "grid.xml")
    data, violations = parsed_run(tmp_path / "repo", model)
    enriched = violations.validation.report.enrich(data=data)
    root = tmp_path / "elsewhere"
    root.mkdir()

    with caplog.at_level("WARNING", logger="triplets.validation.locations"):
        document = build_sarif(enriched, sources=[model], source_root=root)
        enriched.validation.report.to_shacl_report(sources=[model], source_root=root, export_to_memory=True)
    assert file_names(document) == {model}
    assert [record.getMessage() for record in caplog.records] \
        == [f"1 file name(s) outside source_root {root} keep their names: {model}"] * 2


def test_zip_member_has_one_name_in_the_log(tmp_path):
    """A file parsed from a zip is <zip file name>/<member name> in every place of
    the log — located by sources=, from the label alone, the run's source list —
    with source_root too: not the name of the repository file that has the
    member's own name. The run's source is the same on every data flavor."""
    import zipfile
    root = tmp_path / "repo"
    data, _ = parsed_run(root, str(root / "models" / "grid.xml"))          # the repository's own models/grid.xml
    archive = str(root / "grid.zip")
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("models/grid.xml", XML)
    shapes = str(root / "shapes" / "shapes.ttl")
    data = pandas.read_RDF([archive])
    violations = data.validation.shacl.validate(shapes, engine="pandas")
    assert violations.attrs["validation"]["source"] == ["grid.zip/models/grid.xml"]
    enriched = violations.validation.report.enrich(data=data)
    assert set(enriched["INSTANCE_LABEL"]) == {"grid.zip/models/grid.xml"}

    for group in (True, False):
        for sources in (None, [archive]):
            document = build_sarif(enriched, group=group, sources=sources, source_root=root)
            assert file_names(document) == {"grid.zip/models/grid.xml"}
    null_id = build_sarif(enriched.assign(ID=None, INSTANCE_LABEL=None), source_root=root)   # the run's first source
    assert file_names(null_id) == {"grid.zip/models/grid.xml"}

    polars = pytest.importorskip("polars")
    frame = polars.from_pandas(data.astype(str))
    assert frame.validation.shacl.validate(shapes, engine="polars").attrs["validation"]["source"] \
        == ["grid.zip/models/grid.xml"]
    duckdb = pytest.importorskip("duckdb")
    connection = duckdb.connect()
    connection.register("triplets", data.astype(str))
    assert triplets.validation.shacl.validate(connection, shapes, engine="duckdb").attrs["validation"]["source"] \
        == ["grid.zip/models/grid.xml"]


def test_source_root_must_be_a_directory(tmp_path):
    """source_root naming no directory — a path that does not exist, a file —
    raises ValueError in both exports, with or without names to write, naming
    the path as given, before the data or the sources are read (the source
    that does not exist is never opened)."""
    import re
    model = str(tmp_path / "repo" / "models" / "grid.xml")
    data, violations = parsed_run(tmp_path / "repo", model)
    absent = [str(tmp_path / "absent.xml")]
    for source_root in (tmp_path / "absent", model, "absent/../absent"):
        message = re.escape(f"source_root is not a directory: {source_root}")
        for frame in (violations, violations.iloc[:0]):
            with pytest.raises(ValueError, match=message):
                build_sarif(frame, sources=absent, source_root=source_root)
            with pytest.raises(ValueError, match=message):
                frame.validation.report.to_sarif(data=data, sources=absent, source_root=source_root,
                                                 export_to_memory=True)
            with pytest.raises(ValueError, match=message):
                frame.validation.report.to_shacl_report(sources=absent, source_root=source_root, export_to_memory=True)


CIM = "http://iec.ch/TC57/CIM100#"
REFERENCE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns:cim="http://iec.ch/TC57/CIM100#">
  <cim:Bay rdf:ID="_bay1"/>
  <cim:Substation rdf:ID="_sub1">
    <cim:IdentifiedObject.name>Main Sub</cim:IdentifiedObject.name>
  </cim:Substation>
  <cim:Substation rdf:ID="_sub2"/>
  <cim:Breaker rdf:ID="_b2">
    <cim:Equipment.EquipmentContainer rdf:resource="#_sub1"/>
  </cim:Breaker>
  <cim:Breaker rdf:ID="_b3">
    <cim:Equipment.EquipmentContainer rdf:resource="#_sub1"/>
  </cim:Breaker>
  <cim:Breaker rdf:ID="_b4">
    <cim:Equipment.EquipmentContainer rdf:resource="#_ghost"/>
  </cim:Breaker>
  <cim:Breaker rdf:ID="_b5">
    <cim:Equipment.EquipmentContainer rdf:resource="#_sub2"/>
  </cim:Breaker>
</rdf:RDF>
"""
# sub1 defined on line 4, sub2 on line 7; b2, b3 and b5 reference a Substation (not a Bay),
# b4 references ghost (in no file)


def cim_class(name, *parents, parameters=()):
    return {"type": "Class", "namespace": CIM, "inheritance": [CIM + name, *(CIM + p for p in parents)],
            "parameters": list(parameters)}


REFERENCE_SCHEMA = {"EQ": {
    "ProfileMetadata": {"keyword": "EQ"},
    "Breaker": cim_class("Breaker", "Equipment", parameters=["Equipment.EquipmentContainer"]),
    "Bay": cim_class("Bay", "EquipmentContainer"), "Substation": cim_class("Substation"),
    "Equipment.EquipmentContainer": {"type": "Association", "multiplicity": "0..1", "xsd:minOccours": "0",
                                     "xsd:maxOccours": "1", "range": CIM + "EquipmentContainer"}}}


def reference_run(directory):
    """(violations, data, xml path) of REFERENCE_XML written to directory/sub/grid EQ.xml:
    rdfs:range on b2, b3 (→ sub1, named) and b5 (→ sub2, unnamed), triplets:missing on b4 (→ ghost)."""
    (directory / "sub").mkdir(parents=True, exist_ok=True)
    xml = directory / "sub" / "grid EQ.xml"
    xml.write_text(REFERENCE_XML, encoding="utf-8")
    data = pandas.read_RDF([str(xml)])
    violations = triplets.validation.schema.validate_associations(data, REFERENCE_SCHEMA, data["INSTANCE_ID"].unique(),
                                                                  ["EQ"], engine="pandas")
    return violations, data, str(xml)


def references(directory):
    """The reference_run findings, enriched, and the xml path."""
    violations, data, xml = reference_run(directory)
    return triplets.validation.report.enrich(violations, data=data, rdf_map=REFERENCE_SCHEMA), xml


def class_findings(directory, refs, found):
    """(violations, xml path): one sh:class rule, finding i on b<i> referencing refs[i];
    the *found* refs are Substations in the data and in directory/class.xml (definition
    of found[i] on line 3 + i) — enriched with that data."""
    xml = directory / "class.xml"
    xml.write_text("<?xml version=\"1.0\"?>\n<rdf:RDF xmlns:rdf=\"http://www.w3.org/1999/02/22-rdf-syntax-ns#\" "
                   "xmlns:cim=\"http://iec.ch/TC57/CIM100#\">\n"
                   + "".join(f'  <cim:Substation rdf:ID="_{ref}"/>\n' for ref in found) + "</rdf:RDF>\n",
                   encoding="utf-8")
    data = pandas.DataFrame([(ref, "Type", "Substation", "g1") for ref in found],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    violations = pandas.DataFrame(
        [[f"b{index}", "Equipment.EquipmentContainer", ref, "sh:class", "m", "Violation", "urn:shape"]
         for index, ref in enumerate(refs)],
        columns=["ID", "KEY", "VALUE", "VIOLATION_TYPE", "MESSAGE", "SEVERITY", "SOURCE_SHAPE"])
    return triplets.validation.report.enrich(violations, data=data), str(xml)


def by_id(document):
    return {result["properties"]["id"]: result for result in document["runs"][0]["results"]}


def context_message(result):
    return next(line for line in result["message"]["text"].split("\n") if line.startswith("[context_message] "))


def logical(ref, object_type="Substation"):
    """The logical location of a referenced object: Type/id, the id alone without a Type."""
    return [{"fullyQualifiedName": f"{object_type}/{ref}" if object_type else ref, "name": ref, "kind": "object"}]


def test_related_location_per_row(tmp_path):
    """Per row with sources=: the referenced object found in the data and in the
    sources is relatedLocations[0] — id 1, the TARGET as its message (Type and name),
    Type/id as its logical location, its definition line — linked from
    [context_message] by its leading id; source_root applies. A dangling reference
    has no related location, its line no link."""
    violations, xml = references(tmp_path)
    assert violations["TARGET_ID"].fillna("-").tolist() == ["sub1", "sub1", "sub2", "-"]   # b4's ghost: dangling
    results = by_id(build_sarif(violations, group=False, sources=[xml]))
    assert results["b2"]["relatedLocations"] == [
        {"id": 1, "message": {"text": 'referenced object sub1 found — Substation "Main Sub"'},
         "logicalLocations": logical("sub1"),
         "physicalLocation": {"artifactLocation": {"uri": quote(xml, safe="/")},
                              "region": {"startLine": 4, "endLine": 4,
                                         "snippet": {"text": '<cim:Substation rdf:ID="_sub1">'}}}}]
    assert context_message(results["b2"]) == '[context_message] referenced object [sub1](1) found — Substation "Main Sub"'
    assert context_message(results["b5"]) == "[context_message] referenced object [sub2](1) found — Substation"
    assert "relatedLocations" not in results["b4"]
    assert context_message(results["b4"]) == "[context_message] referenced object ghost not found in the data"

    rooted = by_id(build_sarif(violations, group=False, sources=[xml], source_root=tmp_path))
    assert rooted["b2"]["relatedLocations"][0]["physicalLocation"]["artifactLocation"] == {"uri": "sub/grid%20EQ.xml"}
    assert rooted["b5"]["relatedLocations"][0]["physicalLocation"]["region"]["startLine"] == 7


def test_related_location_needs_a_file_position(tmp_path):
    """GitHub code scanning rejects a related location without a physicalLocation: without
    sources=, or with the referenced object in none of them, the log is the one a frame
    without TARGET_ID gives — no relatedLocations, [context_message] the plain TARGET."""
    violations, xml = references(tmp_path)
    for group in (True, False):
        for sources in (None, []):
            document = build_sarif(violations, group=group, sources=sources)
            assert document == build_sarif(violations.drop(columns=["TARGET_ID"]), group=group, sources=sources)
            assert "relatedLocations" not in json.dumps(document)
    results = by_id(build_sarif(violations, group=False))
    assert context_message(results["b2"]) == f"[context_message] {violations['TARGET'].iloc[0]}"


def test_related_locations_grouped(tmp_path):
    """Grouped: one related location per distinct referenced object of the samples
    (b2 and b3 share sub1), ids 1..n; each distinct TARGET line links its own."""
    violations, xml = references(tmp_path)
    results = build_sarif(violations, sources=[xml], source_root=tmp_path)["runs"][0]["results"]
    ranged = next(result for result in results if result["properties"]["violationType"] == "rdfs:range")
    assert [(related["id"], related["logicalLocations"], related["physicalLocation"]["region"]["startLine"])
            for related in ranged["relatedLocations"]] == [(1, logical("sub1"), 4), (2, logical("sub2"), 7)]
    assert context_message(ranged) == ('[context_message] referenced object [sub1](1) found — Substation "Main Sub"; '
                                       'referenced object [sub2](2) found — Substation')
    missing = next(result for result in results if result["properties"]["violationType"] == "triplets:missing")
    assert "relatedLocations" not in missing


def test_related_locations_grouped_mixed_and_many(tmp_path):
    """One group with a dangling and a found reference: only the found one is a related
    location and linked. More than three distinct: three lines shown, each linked, and
    a related location for those three only — every related location is linked."""
    violations, xml = class_findings(tmp_path, ["ghost", "s1"], found=["s1"])
    mixed = build_sarif(violations, sources=[xml])["runs"][0]["results"][0]
    assert [(related["id"], related["logicalLocations"]) for related in mixed["relatedLocations"]] \
        == [(1, logical("s1"))]
    assert context_message(mixed) == ("[context_message] referenced object ghost not found in the data; "
                                      "referenced object [s1](1) found — Substation")

    refs = [f"s{index}" for index in range(5)]
    violations, xml = class_findings(tmp_path, refs, found=refs)
    many = build_sarif(violations, sources=[xml])["runs"][0]["results"][0]
    assert [(related["id"], related["logicalLocations"], related["physicalLocation"]["region"]["startLine"])
            for related in many["relatedLocations"]] == [(index + 1, logical(f"s{index}"), index + 3)
                                                         for index in range(3)]
    assert context_message(many) == ("[context_message] referenced object [s0](1) found — Substation; "
                                     "referenced object [s1](2) found — Substation; "
                                     "referenced object [s2](3) found — Substation; … (5 distinct)")


def test_related_location_through_the_exporter(tmp_path):
    """The public path on a raw frame: to_sarif(data=, rdf_map=, sources=, source_root=)
    enriches and locates inside the exporter."""
    violations, data, xml = reference_run(tmp_path)
    document = json.loads(violations.validation.report.to_sarif(data=data, rdf_map=REFERENCE_SCHEMA, group=False,
                                                                sources=[xml],
                                                                source_root=tmp_path, export_to_memory=True).read())
    related = by_id(document)["b2"]["relatedLocations"]
    assert [(entry["id"], entry["logicalLocations"], entry["physicalLocation"]["artifactLocation"]["uri"],
             entry["physicalLocation"]["region"]["startLine"]) for entry in related] \
        == [(1, logical("sub1"), "sub/grid%20EQ.xml", 4)]
    assert context_message(by_id(document)["b2"]).startswith("[context_message] referenced object [sub1](1) found")


def test_related_location_when_located_before_enriched(tmp_path):
    """A frame located before enrich filled TARGET_ID carries null TARGET_*
    columns: the export locates the referenced objects, and the log is the one
    of a frame enriched first."""
    violations, data, xml = reference_run(tmp_path)
    expected = build_sarif(triplets.validation.report.enrich(violations, data=data, rdf_map=REFERENCE_SCHEMA),
                           group=False, sources=[xml])
    assert by_id(expected)["b2"]["relatedLocations"][0]["physicalLocation"]["region"]["startLine"] == 4

    located = triplets.validation.report.locate(violations, [xml])
    assert located["TARGET_URI"].isna().all()
    enriched = triplets.validation.report.enrich(located, data=data, rdf_map=REFERENCE_SCHEMA)
    assert build_sarif(enriched, group=False, sources=[xml]) == expected

    through_exporter = violations.validation.report.locate(sources=[xml]).validation.report.to_sarif(
        data=data, rdf_map=REFERENCE_SCHEMA, group=False, sources=[xml], export_to_memory=True)
    assert json.loads(through_exporter.read()) == expected


def test_open_file_handle_is_read_again(tmp_path):
    """One open file handle as the source of every pass: locate, then the export
    that locates the referenced objects, then a second export — each reads the
    file from its start, and the log is the one the path gives (the handle's
    name is the path)."""
    violations, data, xml = reference_run(tmp_path)
    expected = build_sarif(triplets.validation.report.enrich(violations, data=data, rdf_map=REFERENCE_SCHEMA),
                           group=False, sources=[xml])
    assert by_id(expected)["b2"]["relatedLocations"][0]["physicalLocation"]["region"]["startLine"] == 4

    with open(xml, "rb") as handle:
        located = violations.validation.report.locate(sources=[handle])
        assert located["SOURCE_LINE"].notna().all()
        through_exporter = located.validation.report.to_sarif(data=data, rdf_map=REFERENCE_SCHEMA, group=False,
                                                              sources=[handle], export_to_memory=True)
        assert json.loads(through_exporter.read()) == expected

        for _ in range(2):                             # two exports of a frame not located
            export = violations.validation.report.to_sarif(data=data, rdf_map=REFERENCE_SCHEMA, group=False,
                                                           sources=[handle], export_to_memory=True)
            assert json.loads(export.read()) == expected


def test_locate_pass_keeps_source_columns_on_the_frame(tmp_path):
    """SOURCE_* columns on the frame are not located again by sources= — hand-stamped
    ones stay, a row stamped as not located keeps its whole-file fallback (b4 is
    on line 16) — while the referenced objects, not located yet, are."""
    violations, xml = references(tmp_path)
    stamped = violations.assign(SOURCE_URI=["custom.xml", "custom.xml", "custom.xml", None],
                                SOURCE_LINE=[99, 99, 99, None], SOURCE_SNIPPET="by hand")
    for frame in (stamped, stamped.assign(TARGET_URI=None, TARGET_LINE=None, TARGET_SNIPPET=None)):
        results = by_id(build_sarif(frame, group=False, sources=[xml]))
        assert results["b2"]["locations"][0]["physicalLocation"] == {
            "artifactLocation": {"uri": "custom.xml"},
            "region": {"startLine": 99, "endLine": 99, "snippet": {"text": "by hand"}}}
        assert results["b4"]["locations"][0]["physicalLocation"]["region"] == {"startLine": 1, "endLine": 1}
        assert results["b2"]["relatedLocations"][0]["physicalLocation"]["region"]["startLine"] == 4

    located = triplets.validation.report.locate(violations, [xml])     # nothing lacks: the sources are not read
    assert build_sarif(located, group=False, sources=[str(tmp_path / "absent.xml")]) \
        == build_sarif(located, group=False)


def test_related_location_needs_a_target_text_and_type_is_optional(tmp_path):
    """A related location is the one the [context_message] line links: a frame carrying
    TARGET_ID and TARGET_URI but no TARGET text (not what enrich writes) has no line
    and no related location. Without TARGET_TYPE the logical location is the id alone."""
    violations, xml = references(tmp_path)
    for group in (True, False):
        document = build_sarif(violations.assign(TARGET=None), group=group, sources=[xml])
        assert "relatedLocations" not in json.dumps(document) and "[context_message]" not in json.dumps(document)
    untyped = by_id(build_sarif(violations.drop(columns=["TARGET_TYPE"]), group=False, sources=[xml]))["b2"]
    assert untyped["relatedLocations"][0]["logicalLocations"] == logical("sub1", object_type=None)
    assert context_message(untyped).startswith("[context_message] referenced object [sub1](1) found")


def test_related_location_id_with_brackets_is_not_linked(tmp_path):
    """An id holding "[", "]" or "\\" would need escaped link text, which GitHub code
    scanning does not read: the related location is written, the line stays the TARGET."""
    ref = "s[1]\\x"
    violations, xml = class_findings(tmp_path, [ref], found=[ref])
    result = build_sarif(violations, group=False, sources=[xml])["runs"][0]["results"][0]
    assert result["relatedLocations"][0]["logicalLocations"] == logical(ref)
    assert result["relatedLocations"][0]["physicalLocation"]["region"]["startLine"] == 3
    assert context_message(result) == f"[context_message] referenced object {ref} found — Substation"


def test_related_locations_schema_conformance(tmp_path):
    """Related locations validate against the official OASIS SARIF 2.1.0 schema."""
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((Path(__file__).parent / "data" / "sarif-schema-2.1.0.json").read_text(encoding="utf-8"))
    violations, xml = references(tmp_path)
    for group in (True, False):
        document = build_sarif(violations, group=group, sources=[xml])
        assert "relatedLocations" in json.dumps(document)
        jsonschema.validate(document, schema)


# ── ruleIds of shapes that share a local name ─────────────────────────────────
SAME_NAME = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix cim: <http://iec.ch/TC57/CIM100#> .
@prefix eq: <http://example.org/eq#> .
@prefix ssh: <http://example.org/ssh#> .
eq:Named-node a sh:NodeShape ; sh:targetClass cim:ACLineSegment ; sh:property eq:Named-property .
eq:Named-property a sh:PropertyShape ; sh:path cim:IdentifiedObject.name ; sh:minCount 1 .
ssh:Named-node a sh:NodeShape ; sh:targetClass cim:ACLineSegment ; sh:property ssh:Named-property .
ssh:Named-property a sh:PropertyShape ; sh:path cim:IdentifiedObject.description ; sh:minCount 1 .
cim:Long-node a sh:NodeShape ; sh:targetClass cim:ACLineSegment ; sh:property cim:Long-property .
cim:Long-property a sh:PropertyShape ; sh:path cim:Conductor.length ; sh:minCount 1 .
"""


def rule_ids(violations):
    """{SOURCE_SHAPE: ruleId} of a one-run log."""
    return {rule["properties"]["sourceShape"]: rule["id"] for rule in build_sarif(violations)["runs"][0]["tool"]["driver"]["rules"]}


def hashed(shape, constraint="sh:minCount"):
    """The ruleId of a named SHACL shape."""
    import hashlib
    return f"{shape.rsplit('#', 1)[1]}-{hashlib.sha1(shape.encode()).hexdigest()[:8]}/{constraint}"


def test_shacl_rule_ids_are_a_function_of_the_shape_iri():
    """<local name>-<8 hex of the SHA-1 of the IRI>/<constraint> for every named shape:
    the same in any row order, with or without findings of a shape of the same local
    name, with or without run metadata, alone or joined with a run of other shape files."""
    import rdflib
    compiled = triplets.validation.shacl.compile(rdflib.Graph().parse(data=SAME_NAME, format="turtle"))
    violations = triplets.validation.shacl.validate(frame(2), compiled, engine="pandas")
    eq, ssh, long = ("http://example.org/eq#Named-property", "http://example.org/ssh#Named-property",
                     "http://iec.ch/TC57/CIM100#Long-property")
    expected = {shape: hashed(shape) for shape in (eq, ssh, long)}
    assert len(set(expected.values())) == 3
    assert rule_ids(violations) == expected
    assert rule_ids(violations.iloc[::-1]) == expected
    only_ssh = violations[violations["SOURCE_SHAPE"] != eq]              # the eq findings are fixed
    assert rule_ids(only_ssh) == {shape: rule for shape, rule in expected.items() if shape != eq}
    bare = pandas.DataFrame(violations)
    bare.attrs = {}
    assert rule_ids(bare) == expected
    # two runs on two shape files that each hold a shape P, joined
    runs = {}
    for namespace in ("http://a.org/s#", "http://b.org/s#"):
        shapes = triplets.validation.shacl.compile(rdflib.Graph().parse(format="turtle", data=f"""
            @prefix sh: <http://www.w3.org/ns/shacl#> . @prefix cim: <http://iec.ch/TC57/CIM100#> .
            <{namespace}N> a sh:NodeShape ; sh:targetClass cim:ACLineSegment ; sh:property <{namespace}P> .
            <{namespace}P> a sh:PropertyShape ; sh:path cim:IdentifiedObject.name ; sh:minCount 1 ."""))
        runs[namespace + "P"] = triplets.validation.shacl.validate(frame(2), shapes, engine="pandas")
    alone = {shape: rule_ids(run)[shape] for shape, run in runs.items()}
    assert alone == {shape: hashed(shape) for shape in runs}
    assert rule_ids(triplets.validation.report.concat_violations(runs.values())) == alone
    assert "anonymous_shapes" not in build_sarif(violations)["runs"][0]["properties"]


def test_schema_rule_id_does_not_follow_the_scope_order():
    """The ruleId sorts the profile names of the scope; a section name with a separator
    is percent-encoded in the shape id; a shape id that only starts like the schema
    namespace is a SHACL shape."""
    schema = {name: {"ACLineSegment": {"type": "Class", "namespace": "http://iec.ch/TC57/CIM100#",
                                       "parameters": ["IdentifiedObject.name"]},
                     "IdentifiedObject.name": {"type": "Attribute", "xsd:minOccours": "1", "xsd:maxOccours": "1",
                                               "xsd:type": "xsd:string"}} for name in ("OP", "EQ#1")}
    ids = set()
    for scope in (["OP", "EQ#1"], ["EQ#1", "OP"]):
        violations = triplets.validation.schema.validate_structure(frame(1), schema, rdf_map_scope=scope,
                                                                   engine="pandas")
        assert set(violations["SOURCE_SHAPE"]) == {
            "urn:triplets:schema:" + ":".join(name.replace("#", "%23") for name in scope) + "#ACLineSegment.IdentifiedObject.name"}
        ids |= set(rule_ids(violations).values())
    assert ids == {"EQ%231:OP:ACLineSegment.IdentifiedObject.name/xsd:minOccurs"}
    runs = [triplets.validation.schema.validate_structure(frame(1), schema, rdf_map_scope=scope, engine="pandas")
            for scope in (["OP", "EQ#1"], ["EQ#1", "OP"])]
    (run,) = build_sarif(triplets.validation.report.concat_violations(runs))["runs"]       # joined: still one rule
    assert [rule["id"] for rule in run["tool"]["driver"]["rules"]] == sorted(ids)
    assert run["results"][0]["occurrenceCount"] == 2
    other = violations.assign(SOURCE_SHAPE="urn:triplets:schemaX#MyShape")
    other.attrs = {}
    run = build_sarif(other)["runs"][0]
    assert run["tool"]["driver"]["name"] == "triplets-shacl" and run["tool"]["driver"]["rules"][0]["id"] == hashed("urn:triplets:schemaX#MyShape", "xsd:minOccurs")


ANONYMOUS = SHAPE + """
[] a sh:NodeShape ; sh:targetClass cim:ACLineSegment ; sh:closed true ; sh:ignoredProperties ( rdf:type ) .
cim:Twice a sh:NodeShape ; sh:targetClass cim:ACLineSegment ;
    sh:property [ sh:path cim:IdentifiedObject.description ; sh:minCount 1 ; sh:severity sh:Warning ] ,
                [ sh:path cim:IdentifiedObject.description ; sh:minCount 1 ; sh:message "second" ] ,
                [ sh:path [ sh:inversePath cim:IdentifiedObject.description ] ; sh:minCount 1 ] .
"""


def test_rule_ids_of_anonymous_shapes_are_the_same_in_every_parse():
    """A blank-node shape has a new label at every parse; its ruleId is made of the named
    shape above it, its path and a digest of its definition, on every engine. Shapes of
    one parent, path and component are rules of their own, each with its level."""
    import rdflib
    data = frame(2)
    data.loc[len(data)] = (data["ID"][0], "IdentifiedObject.aliasName", "a", "g1")
    runs = []
    for engine in ("pandas", "polars", "duckdb", "pyshacl", "pandas"):
        pytest.importorskip(engine)
        compiled = triplets.validation.shacl.compile(rdflib.Graph().parse(
            data="@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> ." + ANONYMOUS, format="turtle"))
        runs.append(triplets.validation.shacl.validate(data, compiled, engine=engine, lexical=False))
    assert not set(runs[0]["SOURCE_SHAPE"]) & set(runs[4]["SOURCE_SHAPE"])        # one engine, two parses: other labels
    documents = [build_sarif(run)["runs"][0] for run in runs]
    levels = [{rule["id"]: rule["defaultConfiguration"]["level"] for rule in document["tool"]["driver"]["rules"]}
              for document in documents]
    assert all(level == levels[0] for level in levels)
    ids = sorted(levels[0])
    patterns = [r"NameShape\.Conductor\.length-[0-9a-f]{8}/sh:minCount", r"NameShape\.IdentifiedObject\.name-[0-9a-f]{8}/sh:minCount",
                *[r"Twice\.IdentifiedObject\.description-[0-9a-f]{8}/sh:minCount"] * 3, r"shape-[0-9a-f]{8}/sh:closed"]
    assert len(ids) == len(patterns) and all(re.fullmatch(pattern, rule) for pattern, rule in zip(patterns, ids))
    twice = [level for rule, level in levels[0].items() if rule.startswith("Twice.")]
    assert sorted(twice) == ["error", "error", "warning"]
    assert sorted(rule_ids(runs[0].iloc[::-1]).values()) == ids
    joined = build_sarif(triplets.validation.report.concat_violations([runs[0], runs[4]]))["runs"][0]
    assert sorted(rule["id"] for rule in joined["tool"]["driver"]["rules"]) == ids      # two parses, one rule each
    assert "anonymous_shapes" not in joined["properties"]
