"""Schema validation (triplets.validation.schema.compile / validate_structure):
cardinality, datatypes and enumerations straight from the export schema, run by
the same vectorized engines as SHACL — presented with vocabulary-accurate
rdfs:/xsd:/schema: types, not fake SHACL.

Semantics under test: every instance is validated on its own against the
profiles the caller scopes, merged into one; nothing reads instance headers."""
import json
import re

import pandas
import pytest

from triplets import validation
from triplets.validation.report import concat_violations, enrich, has_violation

ENGINES = ["pandas", "polars", "duckdb"]
CIM = "http://iec.ch/TC57/CIM100#"
XSD = "http://www.w3.org/2001/XMLSchema#"


@pytest.fixture(params=ENGINES)
def engine(request):
    if request.param != "pandas":
        pytest.importorskip(request.param)
    return request.param


def attribute(low, high, datatype="xsd:string"):
    return {"type": "Attribute", "multiplicity": f"{low}..{high}", "xsd:minOccours": low,
            "xsd:maxOccours": high, "xsd:type": datatype, "description": "An attribute."}


EQ = {
    "ProfileMetadata": {"keyword": "EQ", "versionIRI": "http://example.org/CoreEquipment-EU/3.0"},
    "Breaker": {"type": "Class", "description": "A breaker.", "namespace": CIM,
                "inheritance": [CIM + "Breaker", CIM + "Switch"],
                "parameters": ["IdentifiedObject.mRID", "IdentifiedObject.name", "Switch.retained", "Breaker.kind"]},
    "Switch": {"type": "Class", "namespace": CIM, "inheritance": [CIM + "Switch"],
               "parameters": ["IdentifiedObject.mRID", "Switch.locked"]},
    "IdentifiedObject.mRID": attribute("1", "1"),
    "IdentifiedObject.name": attribute("1", "1"),
    "Switch.retained": attribute("0", "1", "xsd:boolean"),
    "Switch.locked": attribute("1", "1", "xsd:boolean"),
    "Breaker.kind": {"type": "Enumeration", "multiplicity": "0..1", "xsd:minOccours": "0", "xsd:maxOccours": "1",
                     "values": ["BreakerKind.air", "BreakerKind.vacuum"]},
}
OP = {
    "ProfileMetadata": {"keyword": "OP", "versionIRI": "http://example.org/Operation-EU/3.0"},
    "Breaker": {"type": "Class", "namespace": CIM, "inheritance": [CIM + "Breaker", CIM + "Switch"],
                "parameters": ["IdentifiedObject.name", "Breaker.operated"]},
    "IdentifiedObject.name": attribute("0", "1"),
    "Breaker.operated": attribute("1", "1", "xsd:boolean"),
}
SCHEMA = {"EQ": EQ, "OP": OP}
OK = (("IdentifiedObject.mRID", "b"), ("IdentifiedObject.name", "B"))


def frame(rows):
    return pandas.DataFrame(rows, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])


def breaker(object_id, *properties, instance="eq"):
    return [(object_id, "Type", "Breaker", instance)] + [(object_id, key, value, instance)
                                                         for key, value in properties]


def run(rows, engine, rdf_map_scope="EQ", **kwargs):
    return validation.schema.validate_structure(frame(rows), SCHEMA, rdf_map_scope=rdf_map_scope, engine=engine,
                                                **kwargs)


def profiles(violations):
    return {tuple(profile) for profile in violations["PROFILE"]}


def violating(violations, violation_type):
    rows = violations[violations["VIOLATION_TYPE"] == violation_type]
    return set(zip(rows["ID"], rows["VALUE"].where(rows["VALUE"].notna(), None)))


# ── per-check semantics ──────────────────────────────────────────────────────

def test_min_occurs(engine):
    v = run(breaker("b1", *OK) + breaker("b2", ("IdentifiedObject.mRID", "b2")), engine)
    assert violating(v, "xsd:minOccurs") == {("b2", None)}      # name missing


def test_profile_cells_are_independent_lists(engine):
    v = run(breaker("b1") + breaker("b2"), engine)
    assert len(v) > 1 and v["PROFILE"].iloc[0] is not v["PROFILE"].iloc[1]


def test_max_occurs(engine):
    rows = breaker("b1", *OK, ("IdentifiedObject.name", "B-again"))
    v = run(rows, engine)
    assert violating(v, "xsd:maxOccurs") == {("b1", None)}
    v = enrich(v, data=frame(rows))
    assert v.loc[v["VIOLATION_TYPE"] == "xsd:maxOccurs", "TARGET"].iloc[0] == "found 2 values: 'B', 'B-again'"


def test_max_occurs_counts_elements(engine):
    """XSD counts elements: a property written twice with the same value in one
    instance breaks 1..1 (SHACL counts the one value node)."""
    rows = breaker("b1", *OK, ("IdentifiedObject.name", "B"))
    v = run(rows, engine)
    assert violating(v, "xsd:maxOccurs") == {("b1", None)}
    v = enrich(v, data=frame(rows))
    assert v.loc[v["VIOLATION_TYPE"] == "xsd:maxOccurs", "TARGET"].iloc[0] == "found 2 values: 'B', 'B'"


def test_null_value_is_no_element(engine):
    """A row without a VALUE counts as no element: name missing, not twice."""
    v = run(breaker("b1", ("IdentifiedObject.mRID", "b1"), ("IdentifiedObject.name", None))
            + breaker("b2", *OK, ("IdentifiedObject.name", None)), engine)
    assert violating(v, "xsd:minOccurs") == {("b1", None)} and violating(v, "xsd:maxOccurs") == set()


def test_null_value_is_not_checked(engine):
    """A row without a VALUE has no value to check against the datatype or the enumeration."""
    v = run(breaker("b1", *OK, ("Switch.retained", None), ("Breaker.kind", None)), engine)
    assert v.empty


def test_datatype_lexical_two_levels(engine):
    rows = (breaker("b1", *OK, ("Switch.retained", "maybe"))     # invalid boolean
            + breaker("b2", ("IdentifiedObject.mRID", "b2"), ("IdentifiedObject.name", "B2"),
                      ("Switch.retained", "1")))                 # valid, non-canonical
    v = run(rows, engine)
    assert violating(v, "xsd:type") == {("b1", "maybe")}
    assert violating(v, "triplets:lexicalForm") == {("b2", "1")}
    assert (v.loc[v["VIOLATION_TYPE"] == "triplets:lexicalForm", "SEVERITY"] == "Warning").all()


@pytest.mark.parametrize("severity", ["Warning", "Info"])
def test_severity(engine, severity):
    """severity= sets every finding's SEVERITY; triplets:lexicalForm stays Warning."""
    v = run(breaker("b1", ("Switch.retained", "1")), engine, severity=severity)   # mRID, name missing
    lexical = v["VIOLATION_TYPE"] == "triplets:lexicalForm"
    assert lexical.any() and (v.loc[lexical, "SEVERITY"] == "Warning").all()
    assert set(v.loc[~lexical, "SEVERITY"]) == {severity} and not has_violation(v)


def test_severity_must_be_a_shacl_severity():
    with pytest.raises(ValueError, match="severity"):
        validation.schema.compile(SCHEMA, "EQ", severity="Error")


def test_enumeration_membership(engine):
    v = run(breaker("b1", *OK, ("Breaker.kind", "BreakerKind.oil")), engine)
    assert violating(v, "rdfs:range") == {("b1", "BreakerKind.oil")}
    assert v.loc[v["VIOLATION_TYPE"] == "rdfs:range", "EXPECTED"].iloc[0] == "one of: BreakerKind.air, BreakerKind.vacuum"


def test_rules_of_several_classes_in_one_run(engine):
    """Breaker and Switch both define IdentifiedObject.mRID: each object is judged by its own
    class's cardinality, datatype and enumeration rules only."""
    switch = lambda object_id, *properties: [(object_id, "Type", "Switch", "eq")] + [   # noqa: E731
        (object_id, key, value, "eq") for key, value in properties]
    rows = (breaker("b1", *OK, ("Breaker.kind", "BreakerKind.air"), ("Switch.retained", "maybe"))
            + breaker("b2", ("IdentifiedObject.mRID", "b2"), ("IdentifiedObject.name", "B2"), ("Breaker.kind", "oil"))
            + switch("s1", ("Switch.locked", "x"))
            + switch("s2", ("IdentifiedObject.mRID", "s2"), ("IdentifiedObject.mRID", "s2"), ("Switch.locked", "true")))
    v = run(rows, engine)
    assert violating(v, "xsd:minOccurs") == {("s1", None)}
    assert violating(v, "xsd:maxOccurs") == {("s2", None)}
    assert violating(v, "xsd:type") == {("b1", "maybe"), ("s1", "x")}
    assert violating(v, "rdfs:range") == {("b2", "oil")}


def test_undefined_keys_reported_only_on_request(engine):
    """schema:domainIncludes, not rdfs:domain — external properties attach to
    classes non-exclusively (the APL rdfs:domain/domainIncludes convention)."""
    rows = breaker("b1", *OK, ("Breaker.madeUp", "x"))
    assert violating(run(rows, engine), "schema:domainIncludes") == set()
    v = run(rows, engine, report_undefined_keys=True)
    assert set(v.loc[v["VIOLATION_TYPE"] == "schema:domainIncludes", "ID"]) == {"b1"}


def test_class_rules_do_not_widen_to_subclasses(engine):
    """Switch's own rules (Switch.locked 1..1, its closed key list) never reach a Breaker."""
    v = run(breaker("b1", *OK), engine, report_undefined_keys=True)
    assert len(v) == 0


# ── scope: instances and merged profiles ─────────────────────────────────────

def test_each_instance_counts_its_own_rows(engine):
    """EQ and SSH both serialize mRID: the union carries two rows per object, each
    instance's run counts one — no xsd:maxOccurs false positive; a missing row is
    found in the instance that lacks it."""
    rows = breaker("b1", *OK, instance="eq") + breaker("b1", ("IdentifiedObject.mRID", "b1"), instance="ssh")
    assert violating(run(rows, engine), "xsd:maxOccurs") == set()
    v = run(rows, engine)
    assert set(zip(v["ID"], v["VIOLATION_TYPE"])) == {("b1", "xsd:minOccurs")}   # ssh: no name
    assert len(run(rows, engine, data_scope=["eq"])) == 0


def test_listed_profiles_are_merged(engine):
    """EQ + OP: parameter lists unite (OP's Breaker.operated is required too), the
    cardinality is the most relaxed (name 0..1) and PROFILE lists the profiles."""
    v = run(breaker("b1", ("IdentifiedObject.mRID", "b1")), engine, rdf_map_scope=["EQ", "OP"])
    assert set(zip(v["KEY"], v["VIOLATION_TYPE"])) == {("Breaker.operated", "xsd:minOccurs")}
    assert profiles(v) == {("EQ", "OP")}
    assert any(entry.startswith("IdentifiedObject.name: cardinality relaxed")
               for entry in v.attrs["validation"]["relaxed_constraints"])
    assert v.attrs["validation"]["skipped_shapes"] == []


@pytest.mark.parametrize("other, conflict", [("xsd:integer", True), (XSD + "boolean", False)])
def test_datatype_conflict_is_not_checked(engine, other, conflict):
    """Types compare expanded: the full IRI of xsd:boolean is the same type, still checked."""
    schema = {"EQ": EQ, "XX": {"Switch.retained": attribute("0", "1", other)}}
    v = validation.schema.validate_structure(frame(breaker("b1", *OK, ("Switch.retained", "maybe"))), schema,
                                   rdf_map_scope=["EQ", "XX"], engine=engine)
    assert violating(v, "xsd:type") == (set() if conflict else {("b1", "maybe")})
    assert any("Switch.retained: datatype conflict" in entry
               for entry in v.attrs["validation"]["skipped_shapes"]) == conflict


FLOAT = {"type": "CIMDatatype", "xsd:type": "xsd:float", "namespace": CIM}


def typed(entries, *properties):
    """Breaker b1 against EQ with *entries* replaced / added; cim bound at the root."""
    schema = {"ProfileNamespaceMap": {"cim": CIM}, "EQ": {**EQ, **entries}}
    return frame(breaker("b1", *properties)), schema


@pytest.mark.parametrize("retained, support", [
    (attribute("0", "1", "xsd:float"), {}),
    (attribute("0", "1", XSD + "float"), {}),
    (attribute("0", "1", "cim:ActivePower"), {"ActivePower": FLOAT}),                       # the IRI's local name
    ({**attribute("0", "1", CIM + "ActivePower"), "dataType": "Power"}, {"Power": FLOAT}),  # dataType names it
    ({**attribute("0", "1", "cim:ActivePower"), "dataType": "Missing"}, {"ActivePower": FLOAT}),
])
def test_datatype_checked_by_xsd_base_type(engine, retained, support):
    data, schema = typed({"Switch.retained": retained, **support}, *OK, ("Switch.retained", "not-a-number"))
    v = validation.schema.validate_structure(data, schema, rdf_map_scope="EQ", engine=engine)
    assert violating(v, "xsd:type") == {("b1", "not-a-number")}
    assert v.attrs["validation"]["skipped_shapes"] == []


@pytest.mark.parametrize("datatype, skipped", [
    ("cim:ActivePower", ["IdentifiedObject.mRID: datatype cim:ActivePower has no xsd base type — not checked"]),
    ("rdf:langString", []),                                                    # a plain literal: nothing to check
])
def test_datatype_without_xsd_base_is_not_checked(engine, datatype, skipped):
    """mRID is a parameter of Breaker and Switch: at most one note per key."""
    data, schema = typed({"IdentifiedObject.mRID": attribute("1", "1", datatype)},
                         ("IdentifiedObject.mRID", "not-a-number"), ("IdentifiedObject.name", "B"))
    v = validation.schema.validate_structure(data, schema, rdf_map_scope="EQ", engine=engine)
    assert len(v) == 0 and v.attrs["validation"]["skipped_shapes"] == skipped
    ir = validation.schema.compile(schema, "EQ").ir
    assert "IdentifiedObject.mRID" not in set(ir.loc[ir["component"] == "sh:datatype", "path"])


def test_datatype_unbound_prefix_raises():
    with pytest.raises(ValueError, match="prefix 'foo' is not bound"):
        validation.schema.compile(typed({"Switch.retained": attribute("0", "1", "foo:ActivePower")})[1], "EQ")


@pytest.mark.parametrize("retained, message", [
    ({**attribute("0", "1", "xsd:float"), "language": "en"}, "language 'en' with xsd:type 'xsd:float'"),
    ({**attribute("0", "1"), "language": "en_GB"}, "language 'en_GB' is not a BCP 47 language tag"),
    ({**attribute("0", "1"), "language": "en"}, None),
])
def test_language_tagged_key(retained, message):
    """A tagged key raises as the export does; a valid tag gets no datatype rule and no note."""
    schema = typed({"Switch.retained": retained})[1]
    if message:
        with pytest.raises(ValueError, match=re.escape(f"Switch.retained: {message}")):
            validation.schema.compile(schema, "EQ")
        return
    compiled = validation.schema.compile(schema, "EQ")
    assert "Switch.retained" not in set(compiled.ir.loc[compiled.ir["component"] == "sh:datatype", "path"])
    assert compiled.stats["skipped_shapes"] == []


def test_scope_by_profile_iri():
    by_iri = run(breaker("b1"), "pandas", rdf_map_scope=["http://example.org/CoreEquipment-EU/3.0"])
    assert profiles(by_iri) == {("EQ",)} and len(by_iri) == len(run(breaker("b1"), "pandas"))


def test_scope_errors():
    with pytest.raises(ValueError, match="unknown rdf_map_scope profile"):
        run(breaker("b1"), "pandas", rdf_map_scope=["NOPE"])
    with pytest.raises(ValueError, match="selects no Class entries"):
        run(breaker("b1"), "pandas", rdf_map_scope=None)       # a sectioned bundle has no root entries


def test_root_entries_schema(engine):
    """An unsectioned schema is its own root scope: PROFILE stays empty."""
    v = validation.schema.validate_structure(frame(breaker("b1", ("IdentifiedObject.mRID", "b1"))), EQ, engine=engine)
    assert violating(v, "xsd:minOccurs") == {("b1", None)}
    assert v["PROFILE"].isna().all()


# ── compiled shapes, metadata, reports ───────────────────────────────────────

def test_schema_compile_is_one_cached_shapes_object():
    compiled = validation.schema.compile(SCHEMA, ["EQ", "OP"])
    assert compiled is validation.schema.compile(SCHEMA, ["EQ", "OP"])
    assert compiled is not validation.schema.compile(SCHEMA, ["EQ"])
    assert compiled is not validation.schema.compile(SCHEMA, ["EQ", "OP"], report_undefined_keys=True)
    warning = validation.schema.compile(SCHEMA, ["EQ", "OP"], severity="Warning")
    assert compiled is not warning and set(warning.ir["severity"]) == {"Warning"}
    assert compiled.language == "rdfs" and compiled.graph is None
    assert compiled.stats["node_shapes"] == 2                  # Breaker and Switch carry constraints
    assert compiled.ir["shape_id"].str.startswith("urn:triplets:schema:EQ:OP#").all()


def test_run_metadata(engine):
    v = run(breaker("b1", *OK), engine)
    meta = v.attrs["validation"]
    assert meta["language"] == "rdfs" and meta["engine"] == engine
    assert meta["profiles"] == ["EQ"]
    assert meta["references"] == ["rdf_map"] and meta["source_shapes"] == {}


def test_schema_file_name_is_the_callers(tmp_path):
    """references names the file this call was given, never the one that filled
    the compile cache — through schema.validate and through a direct compile;
    the content has one compiled_hash under any name, so a concat counts its
    shapes once."""
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    for path in (first, second):
        path.write_text(json.dumps(SCHEMA))
    data = frame(breaker("b1", *OK))
    for rdf_map, name in ((first, "first.json"), (SCHEMA, "rdf_map"), (str(second), "second.json")):
        meta = validation.schema.validate_structure(data, rdf_map, rdf_map_scope="EQ",
                                                    engine="pandas").attrs["validation"]
        assert meta["references"] == [name]
        assert meta["compiled_hash"] == validation.schema.compile(SCHEMA, "EQ").hash   # one loaded dict, one compile
    runs = [validation.shacl.validate(data, validation.schema.compile(rdf_map, "EQ"), engine="pandas")
            for rdf_map in (second, first, SCHEMA)]
    metas = [run.attrs["validation"] for run in runs]
    assert [meta["references"] for meta in metas] == [["second.json"], ["first.json"], ["rdf_map"]]
    assert {meta["compiled_hash"] for meta in metas} == {validation.schema.compile(SCHEMA, "EQ").hash}
    merged = concat_violations(runs).attrs["validation"]
    assert merged["references"] == ["second.json", "first.json", "rdf_map"]
    assert (merged["node_shapes"], merged["constraints"]) == (metas[0]["node_shapes"], metas[0]["constraints"])


def test_reports_carry_rdfs_tags_and_profile(engine):
    """Both formats present the rdfs family with the profile named in the
    heading and in the error itself."""
    import rdflib
    from triplets.validation.sarif import build_sarif

    v = run(breaker("b1", ("IdentifiedObject.mRID", "b1")), engine)
    run_sarif = build_sarif(v)["runs"][0]
    text = run_sarif["results"][0]["message"]["text"]
    assert "[engine_message] " in text and "[rdfs_expected] " in text
    assert "[rdfs_profile] EQ" in text and "[shacl" not in text
    names = {rule["name"] for rule in run_sarif["tool"]["driver"]["rules"]}
    assert "RDFS EQ Breaker IdentifiedObject.name (1×)" in names

    graph = rdflib.Graph().parse(
        data=v.validation.report.to_shacl_report(export_to_memory=True).getvalue(), format="turtle")
    sh = rdflib.Namespace("http://www.w3.org/ns/shacl#")
    assert "[rdfs_profile] EQ" in {str(m) for m in graph.objects(None, sh.resultMessage)}
    assert "http://www.w3.org/2001/XMLSchema#minOccurs" in {
        str(c) for c in graph.objects(None, sh.sourceConstraintComponent)}
    csv_text = v.validation.report.to_csv(export_to_memory=True)[0].getvalue().decode()
    assert ",EQ" in csv_text and "['EQ']" not in csv_text      # the list is formatted for display


def test_sarif_tool_name_and_tags(engine):
    """A schema run is its own SARIF tool (triplets-rdfs); each rule is tagged
    with the language, the constraint and every profile of the scope."""
    from triplets.validation.sarif import build_sarif

    v = run(breaker("b1", ("IdentifiedObject.mRID", "b1")), engine, rdf_map_scope=["EQ", "OP"])
    driver = build_sarif(v)["runs"][0]["tool"]["driver"]
    assert driver["name"] == "triplets-rdfs"
    tags = {rule["properties"]["constraint"]: rule["properties"]["tags"] for rule in driver["rules"]}
    assert tags["xsd:minOccurs"] == ["rdfs", "xsd:minOccurs", "EQ", "OP"]


def test_sarif_rule_id_keeps_the_scope():
    """ruleId = scope, shape local name, constraint: the same class and key under two scopes
    are two stable rules, whatever their order; no scope, no prefix."""
    from triplets.validation.sarif import build_sarif

    rows = breaker("b1")
    scoped = [run(rows, "pandas", rdf_map_scope=scope) for scope in (["EQ"], ["EQ", "OP"])]
    expected = {"EQ:Breaker.IdentifiedObject.mRID/xsd:minOccurs", "EQ:OP:Breaker.IdentifiedObject.mRID/xsd:minOccurs"}
    for frames in (scoped, scoped[::-1]):
        both = pandas.concat(frames, ignore_index=True)
        both.attrs = frames[0].attrs
        ids = {rule["id"] for rule in build_sarif(both)["runs"][0]["tool"]["driver"]["rules"]}
        assert expected <= ids and not any(rule_id.endswith("-2") for rule_id in ids)
    flat = validation.schema.validate_structure(frame(rows), SCHEMA["EQ"], engine="pandas")
    assert "Breaker.IdentifiedObject.mRID/xsd:minOccurs" in {
        rule["id"] for rule in build_sarif(flat)["runs"][0]["tool"]["driver"]["rules"]}


def test_info_severity_reaches_the_reports():
    """Info → SARIF note (schema-valid document) and sh:resultSeverity sh:Info."""
    import json
    from pathlib import Path

    jsonschema = pytest.importorskip("jsonschema")
    rdflib = pytest.importorskip("rdflib")
    from triplets.validation.sarif import build_sarif
    from triplets.validation.shacl_report import violations_to_report_graph

    v = run(breaker("b1"), "pandas", severity="Info")
    document = build_sarif(v)
    jsonschema.validate(document, json.loads((Path(__file__).parent / "data" / "sarif-schema-2.1.0.json")
                                             .read_text(encoding="utf-8")))
    run_sarif = document["runs"][0]
    assert {result["level"] for result in run_sarif["results"]} == {"note"}
    assert {rule["defaultConfiguration"]["level"] for rule in run_sarif["tool"]["driver"]["rules"]} == {"note"}
    sh = rdflib.Namespace("http://www.w3.org/ns/shacl#")
    assert set(violations_to_report_graph(v).objects(None, sh.resultSeverity)) == {sh.Info}


def test_undefined_key_type_roundtrips_through_report():
    pytest.importorskip("rdflib")
    import rdflib
    from triplets.validation.shacl_report import report_to_violations, violations_to_report_graph

    v = run(breaker("b1", *OK, ("Breaker.madeUp", "x")), "pandas", report_undefined_keys=True)
    graph = violations_to_report_graph(v)
    components = {str(c) for c in graph.objects(
        None, rdflib.Namespace("http://www.w3.org/ns/shacl#").sourceConstraintComponent)}
    assert "https://schema.org/domainIncludes" in components            # real schema.org IRI
    assert "schema:domainIncludes" in set(report_to_violations(graph)["VIOLATION_TYPE"])


def test_report_roundtrip_restores_rdfs_types():
    pytest.importorskip("rdflib")
    from triplets.validation.shacl_report import report_to_violations, violations_to_report_graph

    v = run(breaker("b1", ("IdentifiedObject.mRID", "b1")), "pandas")
    back = report_to_violations(violations_to_report_graph(v))
    assert set(back["VIOLATION_TYPE"]) == set(v["VIOLATION_TYPE"])     # xsd:minOccurs survives


def test_sarif_title_grouping_is_per_profile_property():
    """Alert rules group per (profile, class, property) — a title never covers
    another property's or profile's findings."""
    from triplets.validation.sarif import build_sarif

    rows = breaker("b1") + breaker("b2")                              # nameless, mRID-less
    v = enrich(run(rows, "pandas"), data=frame(rows), rdf_map=SCHEMA)
    names = {rule["name"] for rule in build_sarif(v)["runs"][0]["tool"]["driver"]["rules"]}
    assert {"RDFS EQ Breaker IdentifiedObject.name (2×)", "RDFS EQ Breaker IdentifiedObject.mRID (2×)"} <= names


def test_sarif_rule_help():
    """Schema rule help: profile and the xsd term; the attribute and class
    descriptions only when enriched with the rdf_map; no shapes file for a dict."""
    from triplets.validation.sarif import build_sarif

    rows = breaker("b1", ("IdentifiedObject.mRID", "b1"))
    rule_help = build_sarif(run(rows, "pandas"))["runs"][0]["tool"]["driver"]["rules"][0]["help"]
    assert "- Profile: EQ" in rule_help["markdown"]
    assert "- Constraint: [xsd:minOccurs](http://www.w3.org/2001/XMLSchema#minOccurs)" in rule_help["markdown"]
    assert "Schema context" not in rule_help["text"] and "File:" not in rule_help["text"]

    enriched = enrich(run(rows, "pandas"), data=frame(rows), rdf_map=SCHEMA)
    markdown = build_sarif(enriched)["runs"][0]["tool"]["driver"]["rules"][0]["help"]["markdown"]
    assert "### Schema context\n- An attribute. [1..1]\n- Class: A breaker." in markdown

    rows = breaker("b1", *OK, ("Breaker.kind", "BreakerKind.oil"))      # enum entry: no description
    enriched = enrich(run(rows, "pandas"), data=frame(rows), rdf_map=SCHEMA)
    markdown = build_sarif(enriched)["runs"][0]["tool"]["driver"]["rules"][0]["help"]["markdown"]
    assert "### Schema context\n- [0..1]\n- Class: A breaker." in markdown


def test_pyshacl_engine_refused():
    pytest.importorskip("pyshacl")
    with pytest.raises(ValueError, match="pyshacl engine cannot run"):
        run(breaker("b1"), "pyshacl")


def test_duckdb_connection_with_configured_table():
    """Instance discovery and the describe helpers resolve the connection's
    configured table/schema like the duckdb engine — not a hardcoded name."""
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect(table="grid", schema="cim")
    con.execute("CREATE SCHEMA cim")
    con.register("_src", frame(breaker("b1")))
    con.execute("CREATE TABLE cim.grid AS SELECT * FROM _src")
    v = validation.schema.validate_structure(con, SCHEMA, rdf_map_scope="EQ", engine="duckdb")
    assert ("b1", None) in violating(v, "xsd:minOccurs")


def test_accessor():
    v = frame(breaker("b1")).validation.schema.validate_structure(SCHEMA, rdf_map_scope="EQ")
    assert ("b1", None) in violating(v, "xsd:minOccurs")


@pytest.mark.performance
def test_real_schema_engines_agree():
    """Svedala EQ (declares CoreEquipment) against the CGMES 3.0 EQ profile — engines agree."""
    from pathlib import Path

    from _parity import SVEDALA_DIR, SKIP_REASON
    from triplets.export_schema import schemas

    eq = SVEDALA_DIR / "20220615T2230Z__Svedala_EQ_1.xml"
    if not Path(eq).exists():
        pytest.skip(SKIP_REASON)
    data = pandas.read_RDF([str(eq)])
    results = {}
    for engine in ENGINES:
        if engine != "pandas":
            pytest.importorskip(engine)
        v = validation.schema.validate_structure(data, schemas.ENTSOE_CGMES_3_0_0_552_ED1, rdf_map_scope=["EQ"],
                                                 engine=engine)
        assert profiles(v) <= {("EQ",)}
        results[engine] = set(zip(v["ID"], v["KEY"].astype(str), v["VIOLATION_TYPE"]))
    assert results["pandas"] == results["polars"] == results["duckdb"]


def test_lazyframe_input_is_the_collected_frame(engine):
    """A polars LazyFrame validates as the DataFrame it collects to (#292): the structure and
    the association runs."""
    polars = pytest.importorskip("polars")
    data = polars.from_pandas(frame(breaker("b1", ("IdentifiedObject.mRID", "b1")) + breaker("b2", *OK)))
    for check in (validation.schema.validate, validation.schema.validate_structure,
                  validation.schema.validate_associations):
        violations = check(data.lazy(), SCHEMA, rdf_map_scope="EQ", engine=engine)
        pandas.testing.assert_frame_equal(violations, check(data, SCHEMA, rdf_map_scope="EQ", engine=engine))
    assert violating(validation.schema.validate(data.lazy(), SCHEMA, rdf_map_scope="EQ", engine=engine),
                     "xsd:minOccurs") == {("b1", None)}      # name missing
