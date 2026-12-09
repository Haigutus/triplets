"""Two CIM XML files that share a header ID (the FullModel subject) are two instances.

The 552 serialization requires a unique header ID per file; real data reuses one ID in
two files with different content (a network-code file and a grid-situation file of the
same name). INSTANCE_ID is minted per parse and never derived from the header ID, so
every parser and loader, the exports, schema validation, the header helpers and the
source locations keep the two files apart. The twins below are small synthetic files:
``alpha`` (EQ, valid header) and ``beta`` (SSH, ``Model.scenarioTime`` not a dateTime),
read from memory, from paths and as two members of one zip, in both load orders.

``shacl.validate`` over both instances merges the two header nodes (one IRI is one RDF
node); its findings on the content objects still locate in their own files.
"""
import io
import json
import zipfile

import pandas
import pytest

import triplets
from triplets import cgmes_tools, export, validation
from triplets._header import distribution_labels
from triplets.export_schema import schemas
from triplets.iri import load_rdf_map
from triplets.parser import get_engine as get_parser_engine

from _parity import build_engine, to_pandas

HEADER = "6b3e2c8a-51f0-4c1d-9d2e-7a40c3e1d00b"
# the CGMES 3.0 schema cut to the EQ and SSH entries the twins use: a small compile
KEPT = {"ProfileMetadata", "ProfileNamespaceMap", "FullModel", "Model.scenarioTime", "Model.description",
        "Model.version", "Model.profile", "Model.DependentOn", "Substation", "IdentifiedObject.mRID",
        "IdentifiedObject.name"}
SCHEMA = {section: {name: entry for name, entry in entries.items() if name in KEPT}
          for section, entries in load_rdf_map(schemas.ENTSOE_CGMES_3_0_0_552_ED1).items() if section in ("EQ", "SSH")}
TWINS = {
    "alpha": {"path": "NetworkCode/X.xml", "profile": "http://iec.ch/TC57/ns/CIM/CoreEquipment-EU/3.0",
              "scenario": "2022-06-15T22:30:00Z", "description": "alpha header", "version": "1",
              "object": "aaaa", "name": "Alpha"},
    "beta": {"path": "GridSituation/cimxml/X.xml", "profile": "http://iec.ch/TC57/ns/CIM/SteadyStateHypothesis-EU/3.0",
             "scenario": "not-a-time", "description": "beta header", "version": "2",
             "object": "bbbb", "name": "Beta"},
}
ORDERS = {"alpha-first": ("alpha", "beta"), "beta-first": ("beta", "alpha")}
KINDS = ["memory", "paths", "zip"]


def cimxml(twin):
    spec = TWINS[twin]
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
         xmlns:cim="http://iec.ch/TC57/CIM100#"
         xmlns:md="http://iec.ch/TC57/61970-552/ModelDescription/1#">
  <md:FullModel rdf:about="urn:uuid:{HEADER}">
    <md:Model.scenarioTime>{spec["scenario"]}</md:Model.scenarioTime>
    <md:Model.description>{spec["description"]}</md:Model.description>
    <md:Model.version>{spec["version"]}</md:Model.version>
    <md:Model.profile>{spec["profile"]}</md:Model.profile>
  </md:FullModel>
  <cim:Substation rdf:ID="_{spec["object"]}">
    <cim:IdentifiedObject.mRID>{spec["object"]}</cim:IdentifiedObject.mRID>
    <cim:IdentifiedObject.name>{spec["name"]}</cim:IdentifiedObject.name>
  </cim:Substation>
</rdf:RDF>
""".encode()


def header_rows(twin):
    spec = TWINS[twin]
    return {("Type", "FullModel"), ("Model.scenarioTime", spec["scenario"]),
            ("Model.description", spec["description"]), ("Model.version", spec["version"]),
            ("Model.profile", spec["profile"])}


def named(name, content):
    file = io.BytesIO(content)
    file.name = name
    return file


class Pair:
    """The twins as one kind of source, in one load order: ``inputs()`` gives fresh
    parser inputs, ``label`` the Distribution label and ``uri`` the located file name
    of each twin."""

    def __init__(self, kind, order, tmp_path):
        self.kind, self.order = kind, ORDERS[order]
        if kind == "paths":
            for twin in self.order:
                path = tmp_path / TWINS[twin]["path"]
                path.parent.mkdir(parents=True)
                path.write_bytes(cimxml(twin))
            self.label = {twin: str(tmp_path / TWINS[twin]["path"]) for twin in TWINS}
            self.uri = dict(self.label)
        else:
            self.label = {twin: TWINS[twin]["path"] for twin in TWINS}
            self.uri = {twin: f"twins.zip/{TWINS[twin]['path']}" if kind == "zip" else TWINS[twin]["path"]
                        for twin in TWINS}

    def _one(self, twin):
        return self.label[twin] if self.kind == "paths" else named(TWINS[twin]["path"], cimxml(twin))

    def inputs(self):
        if self.kind != "zip":
            return [self._one(twin) for twin in self.order]
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as zipped:
            for twin in self.order:
                zipped.writestr(TWINS[twin]["path"], cimxml(twin))
        archive.name = "twins.zip"
        archive.seek(0)
        return [archive]

    def instances(self, data):
        """{twin: INSTANCE_ID} by the Distribution label of each parsed file."""
        labels = distribution_labels(pandas_frame(data))
        twin_of = {label: twin for twin, label in self.label.items()}
        found = {twin_of[label]: str(instance) for label, instance in zip(labels["VALUE"], labels["INSTANCE_ID"])
                 if label in twin_of}
        assert len(found) == 2 and len(set(found.values())) == 2, found
        return found


def pandas_frame(data):
    """Any flavor's triplets (a DuckDB connection: its triplets table) or result as pandas."""
    if type(data).__name__ == "DuckDBPyConnection":
        return data.execute("SELECT * FROM triplets").df()
    return to_pandas(data)


def available(get_engine, name):
    try:
        get_engine(name)
        return True
    except ImportError:                  # not built / dependency missing
        return False


PARSERS = [name for name in ("python_lxml_pandas", "python_lxml_arrow", "cython_pugixml_arrow")
           if available(get_parser_engine, name)]
CIMXML_ENGINES = [name for name in ("python_lxml", "cython_pugixml") if available(export.get_cimxml_engine, name)]
ENGINES = ["pandas", "polars", "duckdb"]


@pytest.fixture(params=[(kind, order) for kind in KINDS for order in ORDERS], ids=lambda param: "-".join(param))
def pair(request, tmp_path):
    return Pair(*request.param, tmp_path)


@pytest.fixture(params=ORDERS)
def path_pair(request, tmp_path):
    return Pair("paths", request.param, tmp_path)


@pytest.fixture(params=ENGINES)
def engine(request):
    if request.param != "pandas":
        pytest.importorskip(request.param)
    return request.param


def parsed(pair):
    return triplets.parse(pair.inputs(), engine="python_lxml_pandas")


def flavored(pair, engine):
    """(the twins in the *engine* flavor, {twin: INSTANCE_ID})."""
    data = parsed(pair)
    return build_engine(engine, data), pair.instances(data)


# ── loaders: one instance per file, each with its own rows ──────────────────

def load(loader, inputs):
    if loader == "load_RDF_to_dataframe":
        from triplets.rdf_parser import load_RDF_to_dataframe
        with pytest.warns(DeprecationWarning):
            return load_RDF_to_dataframe(inputs)
    if loader.startswith("duckdb-"):
        duckdb = pytest.importorskip("duckdb")
        connection = duckdb.connect()
        connection.read_rdf(inputs, engine=loader.removeprefix("duckdb-"))
        return connection
    engine, return_type = loader.rsplit("-", 1)
    if return_type == "polars":
        pytest.importorskip("polars")
    return triplets.parse(inputs, engine=engine, return_type=return_type)


LOADERS = ([f"{engine}-{return_type}" for engine in PARSERS for return_type in ("pandas", "arrow", "polars")]
           + ["load_RDF_to_dataframe"] + [f"duckdb-{engine}" for engine in PARSERS if engine.endswith("_arrow")])


@pytest.mark.parametrize("loader", LOADERS)
def test_each_file_is_its_own_instance(pair, loader):
    """Two INSTANCE_IDs; each holds its own header rows, its own content object and
    its own Distribution label / fileName / container — nothing of the twin."""
    data = pandas_frame(load(loader, pair.inputs())).astype({"INSTANCE_ID": str})
    instances = pair.instances(data)
    for twin, instance in instances.items():
        rows = data[data["INSTANCE_ID"] == instance]
        header = rows[rows["ID"] == HEADER]
        assert set(zip(header["KEY"], header["VALUE"])) == header_rows(twin)
        assert set(rows.loc[rows["VALUE"] == "Substation", "ID"]) == {TWINS[twin]["object"]}
        metadata = rows[rows["KEY"].isin(["label", "fileName", "belongsToContainer"])]
        expected = {("label", pair.label[twin]), ("fileName", "X.xml")}
        if pair.kind == "zip":
            expected.add(("belongsToContainer", "twins.zip"))
        assert set(zip(metadata["KEY"], metadata["VALUE"])) == expected


# ── exports: each instance writes its own header and content ────────────────

@pytest.mark.parametrize("flavor", ["pandas", "polars"])
@pytest.mark.parametrize("cimxml_engine", CIMXML_ENGINES)
def test_cimxml_export_per_instance(pair, cimxml_engine, flavor):
    """Every exported file reads back as its own header and content object (beta's
    Substation is no SSH class: written as undefined)."""
    data = build_engine(flavor, parsed(pair))
    files = export.export_to_cimxml(data, rdf_map=SCHEMA, export_type="xml_per_instance", export_undefined=True,
                                    export_to_memory=True, engine=cimxml_engine)
    assert sorted(file.name for file in files) == sorted(pair.label.values())
    twin_of = {label: twin for twin, label in pair.label.items()}
    for file in files:
        twin = twin_of[file.name]
        back = triplets.parse([named("export.xml", file.getvalue())], engine="python_lxml_pandas")
        header = back[back["ID"] == HEADER]
        assert set(zip(header["KEY"], header["VALUE"])) == header_rows(twin)
        assert set(back.loc[back["VALUE"] == "Substation", "ID"]) == {TWINS[twin]["object"]}


@pytest.mark.parametrize("nquads_engine", ["pandas", "polars"])
def test_nquads_export_per_instance(pair, nquads_engine):
    """One named graph per instance; read back, each graph holds its own file's rows."""
    if nquads_engine == "polars":
        pytest.importorskip("polars")
    data = parsed(pair)
    instances = pair.instances(data)
    buffer = export.export_to_nquads(data, export_to_memory=True, engine=nquads_engine)
    back = triplets.read_nquads(buffer).astype({"INSTANCE_ID": str})
    assert set(back["INSTANCE_ID"]) == set(instances.values())
    original = data.astype({"INSTANCE_ID": str})

    def own(frame, twin):
        rows = frame[(frame["INSTANCE_ID"] == instances[twin]) & frame["ID"].isin([HEADER, TWINS[twin]["object"]])]
        return set(zip(rows["ID"], rows["KEY"], rows["VALUE"]))

    for twin in TWINS:
        assert own(back, twin) == own(original, twin)
        assert {(key, value) for identifier, key, value in own(back, twin) if identifier == HEADER} == header_rows(twin)


# ── schema validation: per instance ─────────────────────────────────────────

def header_findings(violations):
    rows = violations[violations["ID"] == HEADER]
    return sorted(zip(rows["KEY"], rows["VALUE"], rows["VIOLATION_TYPE"]))


BAD_HEADER = [("Model.scenarioTime", "not-a-time", "xsd:type")]


def test_schema_validate_per_instance(path_pair, engine):
    """The header property invalid in beta only is found in beta's run only, and once
    over both, on beta's INSTANCE_ID: each instance counts its own header rows (no
    maxOccurs from the twin)."""
    data, instances = flavored(path_pair, engine)

    def run(scope=None):
        return validation.schema.validate_structure(data, SCHEMA, data_scope=scope, rdf_map_scope="EQ", engine=engine)

    assert header_findings(run([instances["alpha"]])) == []
    assert header_findings(run([instances["beta"]])) == BAD_HEADER
    both = run()
    assert header_findings(both) == BAD_HEADER
    assert list(both.loc[both["ID"] == HEADER, "INSTANCE_ID"]) == [instances["beta"]]


def test_validate_by_header_per_instance(path_pair, engine):
    """Each twin is validated against the profile its own header declares."""
    data, instances = flavored(path_pair, engine)
    violations = cgmes_tools.validate_by_header(data, SCHEMA, engine=engine)
    rows = violations[violations["ID"] == HEADER]
    assert header_findings(violations) == BAD_HEADER and list(rows["PROFILE"].iloc[0]) == ["SSH"]
    assert list(rows["INSTANCE_ID"]) == [instances["beta"]]
    scoped = cgmes_tools.validate_by_header(data, SCHEMA, data_scope=[instances["alpha"]], engine=engine)
    assert header_findings(scoped) == []


DANGLING = "deadbeef-0000-4000-8000-000000000000"


def test_schema_references_per_instance(path_pair, engine):
    """beta's header depends on a part nobody loaded: schema.validate_associations and
    validate_by_header report it once, on beta's INSTANCE_ID and file —
    alpha's run does not see beta's association on the shared ID."""
    beta = cimxml("beta").replace(b"<md:Model.version>",
                                  f'<md:Model.DependentOn rdf:resource="urn:uuid:{DANGLING}"/>\n    '
                                  "<md:Model.version>".encode())
    inputs = [named(path_pair.label[twin], beta if twin == "beta" else cimxml(twin)) for twin in path_pair.order]
    data = triplets.parse(inputs, engine="python_lxml_pandas")
    instances = path_pair.instances(data)
    data = build_engine(engine, data)
    expected = [(HEADER, "Model.DependentOn", DANGLING, "triplets:missing", instances["beta"])]
    for violations in (validation.schema.validate_associations(data, SCHEMA, rdf_map_scope="SSH", engine=engine),
                       cgmes_tools.validate_by_header(data, SCHEMA, engine=engine)):
        missing = violations[violations["VIOLATION_TYPE"] == "triplets:missing"]
        assert list(zip(missing["ID"], missing["KEY"], missing["VALUE"], missing["VIOLATION_TYPE"],
                        missing["INSTANCE_ID"])) == expected
        assert list(validation.report.enrich(missing, data=data)["INSTANCE_LABEL"]) == [path_pair.label["beta"]]


def test_scoped_finding_enriches_and_locates_in_its_file(path_pair, engine):
    """beta's run, enriched with its scope and located in its file, names beta's
    INSTANCE_ID, file and line — in the frame and in the SARIF log."""
    data, instances = flavored(path_pair, engine)
    scope = [instances["beta"]]
    violations = validation.schema.validate_structure(data, SCHEMA, data_scope=scope, rdf_map_scope="EQ", engine=engine)
    violations = violations[violations["ID"] == HEADER]
    enriched = validation.report.enrich(violations, data=data, data_scope=scope)
    assert list(enriched["INSTANCE_ID"].astype(str)) == scope
    assert list(enriched["INSTANCE_LABEL"]) == [path_pair.uri["beta"]]
    located = validation.report.locate(enriched, path_pair.inputs())
    assert list(located["SOURCE_URI"]) == [path_pair.uri["beta"]]
    assert "not-a-time" in located["SOURCE_SNIPPET"].iloc[0]
    log = json.loads(validation.report.to_sarif(violations, data=data, data_scope=scope, group=False,
                                                sources=path_pair.inputs(), export_to_memory=True).getvalue())
    [result] = log["runs"][0]["results"]
    assert result["locations"][0]["physicalLocation"]["artifactLocation"]["uri"] == path_pair.uri["beta"]


def enriched_header_finding(pair_, engine):
    """(data, {twin: INSTANCE_ID}, the header finding of schema.validate over both twins, enriched)."""
    data, instances = flavored(pair_, engine)
    violations = validation.schema.validate_structure(data, SCHEMA, rdf_map_scope="EQ", engine=engine)
    return data, instances, validation.report.enrich(violations[violations["ID"] == HEADER], data=data)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("order", ORDERS)
def test_enrich_names_the_instance_of_the_finding(kind, order, tmp_path, engine):
    """Over both twins, the header finding is enriched with beta's INSTANCE_ID and file."""
    pair_ = Pair(kind, order, tmp_path)
    _, instances, enriched = enriched_header_finding(pair_, engine)
    assert list(enriched["INSTANCE_ID"].astype(str)) == [instances["beta"]]
    assert list(enriched["INSTANCE_LABEL"]) == [pair_.uri["beta"]]


def test_enrich_without_data_keeps_the_instance(path_pair):
    """enrich with only an rdf_map (no data) keeps each schema finding's INSTANCE_ID."""
    data, instances = flavored(path_pair, "pandas")
    violations = validation.schema.validate_structure(data, SCHEMA, rdf_map_scope="EQ")
    enriched = validation.report.enrich(violations, rdf_map=SCHEMA)
    assert list(enriched["INSTANCE_ID"]) == list(violations["INSTANCE_ID"])
    assert list(enriched.loc[enriched["ID"] == HEADER, "INSTANCE_ID"]) == [instances["beta"]]


OTHER = b"""<?xml version="1.0" encoding="UTF-8"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns:cim="http://iec.ch/TC57/CIM100#">
  <cim:Substation rdf:ID="_cccc"><cim:IdentifiedObject.name>Other</cim:IdentifiedObject.name></cim:Substation>
</rdf:RDF>
"""

DESCRIPTION = b"""<?xml version="1.0" encoding="UTF-8"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns:cim="http://iec.ch/TC57/CIM100#">
  <rdf:Description rdf:about="#_aaaa"><cim:IdentifiedObject.description>d</cim:IdentifiedObject.description></rdf:Description>
</rdf:RDF>
"""


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("flavor", [*ENGINES, "pandas-category"])
def test_enrich_object_type_and_name_are_the_instance_values(order, flavor):
    """beta's object takes alpha's ID as a Bay named Beta: a finding on it is described
    by its own instance's Type and name. A finding from an instance not stating them,
    stating the object as rdf:Description, or without an INSTANCE_ID reads the
    first-loaded twin's."""
    beta = cimxml("beta").replace(b"_bbbb", b"_aaaa").replace(b"cim:Substation", b"cim:Bay")
    files = {"alpha": named("alpha.xml", cimxml("alpha")), "beta": named("beta.xml", beta)}
    data = triplets.parse([files[twin] for twin in ORDERS[order]]
                          + [named("other.xml", OTHER), named("description.xml", DESCRIPTION)],
                          engine="python_lxml_pandas")
    labels = distribution_labels(data)
    instance = dict(zip(labels["VALUE"], labels["INSTANCE_ID"]))
    rows = pandas.DataFrame({"ID": "aaaa", "KEY": "IdentifiedObject.description", "VALUE": None,
                             "VIOLATION_TYPE": "sh:minCount", "MESSAGE": None, "SEVERITY": "Violation",
                             "SOURCE_SHAPE": None,
                             "INSTANCE_ID": [instance["alpha.xml"], instance["beta.xml"], instance["other.xml"],
                                             instance["description.xml"], None]})
    if flavor == "pandas-category":
        data = data.astype("category")
    elif flavor != "pandas":
        pytest.importorskip(flavor)
        data = build_engine(flavor, data)
    enriched = validation.report.enrich(rows, data=data)
    first = {"alpha": ("Substation", "Alpha"), "beta": ("Bay", "Beta")}[ORDERS[order][0]]
    assert list(zip(enriched["OBJECT_TYPE"], enriched["OBJECT_NAME"])) == [
        ("Substation", "Alpha"), ("Bay", "Beta"), first, first, first]


def test_enrich_second_call_adds_what_the_first_could_not(path_pair):
    """enrich with the data, then with the rdf_map, equals one call with both — the
    class description of the second call reads the OBJECT_TYPE of the first. With the
    rdf_map first, the data call adds every column but that one."""
    data, _ = flavored(path_pair, "pandas")
    violations = validation.schema.validate_structure(data, SCHEMA, rdf_map_scope="EQ")
    both = validation.report.enrich(violations, data=data, rdf_map=SCHEMA)
    assert both["INSTANCE_LABEL"].notna().all() and both["CLASS_DESCRIPTION"].notna().all()
    def cells(frame):                    # one null: the calls leave NA or NaN in empty cells
        return frame.astype(object).where(frame.notna(), None)

    pandas.testing.assert_frame_equal(cells(validation.report.enrich(validation.report.enrich(violations, data=data),
                                                                     rdf_map=SCHEMA)),
                                      cells(both))
    reversed_ = validation.report.enrich(validation.report.enrich(violations, rdf_map=SCHEMA), data=data)
    pandas.testing.assert_frame_equal(cells(reversed_.drop(columns="CLASS_DESCRIPTION")),
                                      cells(both.drop(columns="CLASS_DESCRIPTION")))


MAX_DESCRIPTION = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix md: <http://iec.ch/TC57/61970-552/ModelDescription/1#> .
md:FullModelShape a sh:NodeShape ; sh:targetClass md:FullModel ;
    sh:property [ sh:path md:Model.description ; sh:maxCount 1 ] .
"""


def test_enrich_twice_equals_enrich_once(path_pair, engine):
    """SHACL over both twins merges the two headers: two descriptions break maxCount 1
    on the shared ID, and enrich lists both values. Enriching the result again keeps
    every filled cell."""
    rdflib = pytest.importorskip("rdflib")
    data, _ = flavored(path_pair, engine)
    shapes = rdflib.Graph().parse(data=MAX_DESCRIPTION, format="turtle")
    once = validation.report.enrich(validation.shacl.validate(data, shapes, engine=engine), data=data)
    values = ", ".join(repr(TWINS[twin]["description"]) for twin in path_pair.order)
    assert list(once["TARGET"]) == [f"found 2 values: {values}"]
    pandas.testing.assert_frame_equal(validation.report.enrich(once, data=data), once, check_dtype=False)


def test_enrich_found_values_are_the_instance_values(path_pair):
    """beta writes Model.description twice: the maxOccurs finding lists beta's two values."""
    twice = cimxml("beta").replace(b"<md:Model.version>",
                                   b"<md:Model.description>beta again</md:Model.description>\n    <md:Model.version>")
    inputs = [named(TWINS[twin]["path"], twice if twin == "beta" else cimxml(twin)) for twin in path_pair.order]
    data = triplets.parse(inputs, engine="python_lxml_pandas")
    violations = validation.schema.validate_structure(data, SCHEMA, rdf_map_scope="EQ")
    enriched = validation.report.enrich(violations[violations["ID"] == HEADER], data=data)
    found = enriched.loc[enriched["VIOLATION_TYPE"] == "xsd:maxOccurs", "TARGET"]
    assert list(found) == ["found 2 values: 'beta header', 'beta again'"]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("order", ORDERS)
def test_locate_finds_the_file_of_the_finding(kind, order, tmp_path):
    """Over both twins, the enriched header finding is located at beta's scenarioTime line."""
    pair_ = Pair(kind, order, tmp_path)
    _, _, enriched = enriched_header_finding(pair_, "pandas")
    located = validation.report.locate(enriched, pair_.inputs())
    assert list(located["SOURCE_URI"]) == [pair_.uri["beta"]]
    assert "not-a-time" in located["SOURCE_SNIPPET"].iloc[0]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("order", ORDERS)
def test_locate_without_enrich_falls_back_to_the_first_definition(kind, order, tmp_path):
    """A schema finding not enriched names no file (INSTANCE_ID only): it is located at
    the first definition in read order, the first-loaded twin's header."""
    pair_ = Pair(kind, order, tmp_path)
    data, _ = flavored(pair_, "pandas")
    violations = validation.schema.validate_structure(data, SCHEMA, rdf_map_scope="EQ")
    located = validation.report.locate(violations[violations["ID"] == HEADER], pair_.inputs())
    assert list(located["SOURCE_URI"]) == [pair_.uri[pair_.order[0]]]


@pytest.mark.parametrize("order", ORDERS)
def test_label_naming_no_source_falls_back_to_the_first_definition(order, tmp_path):
    """An INSTANCE_LABEL that names none of the sources: locate and the SARIF log place
    the finding at the first definition in read order, the first-loaded twin's header."""
    pair_ = Pair("paths", order, tmp_path)
    _, _, enriched = enriched_header_finding(pair_, "pandas")
    enriched = enriched.assign(INSTANCE_LABEL="not-a-source.xml")
    located = validation.report.locate(enriched, pair_.inputs())
    assert list(located["SOURCE_URI"]) == [pair_.uri[pair_.order[0]]]
    log = json.loads(validation.report.to_sarif(enriched, sources=pair_.inputs(), group=False,
                                                export_to_memory=True).getvalue())
    [result] = log["runs"][0]["results"]
    assert result["locations"][0]["physicalLocation"]["artifactLocation"]["uri"] == pair_.uri[pair_.order[0]]


@pytest.mark.parametrize("order", ORDERS)
def test_sarif_names_the_file_of_the_finding(order, tmp_path):
    """Over both twins, without sources the SARIF result of the header finding names
    beta's file (the instance file of the enrichment)."""
    pair_ = Pair("paths", order, tmp_path)
    data, _ = flavored(pair_, "pandas")
    violations = validation.schema.validate_structure(data, SCHEMA, rdf_map_scope="EQ")
    log = json.loads(validation.report.to_sarif(violations[violations["ID"] == HEADER], data=data,
                                                group=False, export_to_memory=True).getvalue())
    [result] = log["runs"][0]["results"]
    assert result["locations"][0]["physicalLocation"]["artifactLocation"]["uri"] == pair_.uri["beta"]


@pytest.mark.parametrize("order", ORDERS)
def test_sarif_puts_the_finding_in_its_file(order, tmp_path):
    """Over both twins, with data and sources the SARIF result of the header finding
    points at beta's scenarioTime line."""
    pair_ = Pair("paths", order, tmp_path)
    data, _ = flavored(pair_, "pandas")
    violations = validation.schema.validate_structure(data, SCHEMA, rdf_map_scope="EQ")
    log = json.loads(validation.report.to_sarif(violations[violations["ID"] == HEADER], data=data,
                                                sources=pair_.inputs(), group=False, export_to_memory=True).getvalue())
    [result] = log["runs"][0]["results"]
    location = result["locations"][0]["physicalLocation"]
    assert location["artifactLocation"]["uri"] == pair_.uri["beta"]
    assert "not-a-time" in location["region"]["snippet"]["text"]


@pytest.mark.parametrize("order", ORDERS)
def test_sarif_completes_a_frame_enriched_without_data(order, tmp_path, engine):
    """A finding enriched with only the rdf_map names no file; to_sarif with data
    and sources fills it in and points at beta's scenarioTime line."""
    pair_ = Pair("paths", order, tmp_path)
    data, _ = flavored(pair_, engine)
    violations = validation.schema.validate_structure(data, SCHEMA, rdf_map_scope="EQ", engine=engine)
    enriched = validation.report.enrich(violations[violations["ID"] == HEADER], rdf_map=SCHEMA)
    assert enriched["INSTANCE_LABEL"].isna().all()
    log = json.loads(validation.report.to_sarif(enriched, data=data, sources=pair_.inputs(), group=False,
                                                export_to_memory=True).getvalue())
    [result] = log["runs"][0]["results"]
    location = result["locations"][0]["physicalLocation"]
    assert location["artifactLocation"]["uri"] == pair_.uri["beta"]
    assert "not-a-time" in location["region"]["snippet"]["text"]


@pytest.mark.parametrize("order", ORDERS)
def test_grouped_sarif_locates_both_invalid_twins(order, tmp_path):
    """Both twins' scenarioTime invalid: the grouped SARIF result counts two occurrences
    and has one location per twin, each on its own file's line."""
    pair_ = Pair("paths", order, tmp_path)
    bad = cimxml("alpha").replace(TWINS["alpha"]["scenario"].encode(), b"alpha-bad")
    (tmp_path / TWINS["alpha"]["path"]).write_bytes(bad)
    data, _ = flavored(pair_, "pandas")
    violations = validation.schema.validate_structure(data, SCHEMA, rdf_map_scope="EQ")
    log = json.loads(validation.report.to_sarif(violations[violations["ID"] == HEADER], data=data,
                                                sources=pair_.inputs(), export_to_memory=True).getvalue())
    [result] = log["runs"][0]["results"]
    assert result["occurrenceCount"] == 2
    assert sorted((location["physicalLocation"]["artifactLocation"]["uri"],
                   location["physicalLocation"]["region"]["snippet"]["text"]) for location in result["locations"]) \
        == sorted([(pair_.uri["alpha"], "<md:Model.scenarioTime>alpha-bad</md:Model.scenarioTime>"),
                   (pair_.uri["beta"], "<md:Model.scenarioTime>not-a-time</md:Model.scenarioTime>")])


SHAPES = """
@prefix sh:  <http://www.w3.org/ns/shacl#> .
@prefix cim: <http://iec.ch/TC57/CIM100#> .
@prefix md: <http://iec.ch/TC57/61970-552/ModelDescription/1#> .
cim:SubstationShape a sh:NodeShape ; sh:targetClass cim:Substation ;
    sh:property [ sh:path cim:IdentifiedObject.description ; sh:minCount 1 ] .
md:FullModelShape a sh:NodeShape ; sh:targetClass md:FullModel ;
    sh:property [ sh:path md:Model.description ; sh:pattern "^alpha" ] .
"""


def test_shacl_findings_locate_in_their_own_files(pair, engine):
    """shacl.validate over both twins merges their header (the shared ID): its finding on
    beta's description is enriched with beta's instance and located at beta's line; each
    content object's finding goes to its own file."""
    rdflib = pytest.importorskip("rdflib")
    data, instances = flavored(pair, engine)
    shapes = rdflib.Graph().parse(data=SHAPES, format="turtle")
    violations = validation.shacl.validate(data, shapes, engine=engine)
    enriched = validation.report.enrich(violations, data=data)
    located = validation.report.locate(enriched, pair.inputs())
    owner = {TWINS[twin]["object"]: twin for twin in TWINS} | {HEADER: "beta"}
    assert sorted(located["ID"]) == sorted(owner)
    for object_id, instance, uri in zip(located["ID"], located["INSTANCE_ID"].astype(str), located["SOURCE_URI"]):
        assert (instance, uri) == (instances[owner[object_id]], pair.uri[owner[object_id]])
    header = located[located["ID"] == HEADER]
    assert list(header["SOURCE_SNIPPET"]) == ["<md:Model.description>beta header</md:Model.description>"]


# ── header helpers ──────────────────────────────────────────────────────────

def test_declared_profiles(pair, engine):
    data, instances = flavored(pair, engine)
    declared = cgmes_tools.declared_profiles(data, SCHEMA)
    assert declared == {instances["alpha"]: ["EQ"], instances["beta"]: ["SSH"]}


def test_get_loaded_profiles(pair, engine):
    """One declaration per twin, on its own INSTANCE_ID with its own label."""
    data, instances = flavored(pair, engine)
    profiles = pandas_frame(cgmes_tools.get_loaded_profiles(data))
    assert sorted(zip(profiles["INSTANCE_ID"].astype(str), profiles["label"], profiles["HEADER_ID"],
                      profiles["VALUE"])) == sorted(
        (instances[twin], pair.label[twin], HEADER, TWINS[twin]["profile"]) for twin in TWINS)


DATASET = f"""<?xml version="1.0" encoding="UTF-8"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns:dcat="http://www.w3.org/ns/dcat#">
  <dcat:Dataset rdf:about="urn:uuid:{HEADER}">
    <dcat:keyword>SSH</dcat:keyword>
  </dcat:Dataset>
</rdf:RDF>
""".encode()


@pytest.mark.parametrize("order", ORDERS)
def test_get_loaded_profiles_header_class_per_instance(order, engine):
    """A FullModel and a dcat:Dataset sharing one ID: each declaration names its own
    instance's header class."""
    files = {"alpha": named("full.xml", cimxml("alpha")), "beta": named("dataset.xml", DATASET)}
    data = triplets.parse([files[twin] for twin in ORDERS[order]], engine="python_lxml_pandas")
    profiles = pandas_frame(cgmes_tools.get_loaded_profiles(build_engine(engine, data)))
    assert sorted(zip(profiles["label"], profiles["HEADER"], profiles["KEY"])) == [
        ("dataset.xml", "Dataset", "keyword"), ("full.xml", "FullModel", "Model.profile")]


def test_dependency_on_a_shared_header_id_resolves_to_both_twins(path_pair, engine):
    """A part that depends on the shared ID cannot tell the twins apart: one edge to
    each, and its model holds both."""
    dependent = (cimxml("alpha").replace(HEADER.encode(), b"c0ffee00-0000-4000-8000-000000000001")
                 .replace(b"<md:Model.description>alpha header</md:Model.description>",
                          f'<md:Model.DependentOn rdf:resource="urn:uuid:{HEADER}"/>'.encode()))
    data = triplets.parse([*path_pair.inputs(), named("dependent.xml", dependent)], engine="python_lxml_pandas")
    instances = path_pair.instances(data)
    data = build_engine(engine, data)
    relations = pandas_frame(cgmes_tools.get_model_relations(data))
    assert set(relations["ID_TO"]) == {HEADER}
    assert sorted(relations["INSTANCE_ID_TO"].astype(str)) == sorted(instances.values())
    [model] = cgmes_tools.get_loaded_models(data).values()
    assert set(instances.values()) < set(pandas_frame(model)["INSTANCE_ID"].astype(str))


def test_get_loaded_model_parts_lists_both_twins(path_pair, engine):
    """One row per header instance, each with its own values."""
    data, instances = flavored(path_pair, engine)
    parts = pandas_frame(cgmes_tools.get_loaded_model_parts(data))
    assert sorted(zip(parts["INSTANCE_ID"].astype(str), parts["Model.description"])) == sorted(
        (instances[twin], TWINS[twin]["description"]) for twin in TWINS)


def test_get_loaded_models_one_model_per_twin(path_pair, engine):
    """Each twin is a root of its own: models are keyed by INSTANCE_ID."""
    data, instances = flavored(path_pair, engine)
    models = cgmes_tools.get_loaded_models(data)
    assert sorted(sorted(set(pandas_frame(parts)["INSTANCE_ID"].astype(str))) for parts in models.values()) == \
        sorted([instance] for instance in instances.values())


def depending_on_the_shared_id(twin):
    return cimxml(twin).replace(b"<md:Model.version>",
                                f'<md:Model.DependentOn rdf:resource="urn:uuid:{HEADER}"/>\n    '
                                "<md:Model.version>".encode())


@pytest.mark.parametrize("dependents", [("alpha",), ("alpha", "beta")], ids=["alpha", "both"])
def test_twin_depending_on_the_shared_id_is_a_root(path_pair, engine, dependents):
    """A twin's header naming the shared ID depends on no twin — also when both twins
    name it: each twin is the root of its own model."""
    inputs = [named(path_pair.label[twin], depending_on_the_shared_id(twin) if twin in dependents else cimxml(twin))
              for twin in path_pair.order]
    data = triplets.parse(inputs, engine="python_lxml_pandas")
    instances = path_pair.instances(data)
    models = cgmes_tools.get_loaded_models(build_engine(engine, data))
    assert sorted(models) == sorted(instances.values())
    assert all(set(pandas_frame(parts)["INSTANCE_ID"].astype(str)) == {instance} for instance, parts in models.items())


CGMES_NAMES = {"alpha": "20220615T2230Z_1D_ALPHA_EQ_001.xml", "beta": "20220616T0030Z_2D_BETA_SSH_002.xml"}


@pytest.mark.parametrize("flavor", ["pandas", "polars"])
def test_filename_metadata_round_trip_per_instance(flavor):
    """update_FullModel_from_filename stamps each twin's header from its own file name,
    update_filename_from_FullModel rebuilds each label from its own header."""
    data = triplets.parse([named(CGMES_NAMES[twin], cimxml(twin)) for twin in TWINS], engine="python_lxml_pandas")
    data = build_engine(flavor, data)
    updated = cgmes_tools.update_FullModel_from_filename(data, update=True)
    frame = pandas_frame(updated).astype({"INSTANCE_ID": str})
    label = dict(zip(distribution_labels(frame)["INSTANCE_ID"].astype(str), distribution_labels(frame)["VALUE"]))
    header = frame[(frame["ID"] == HEADER) & frame["KEY"].isin(["Model.modelingEntity", "Model.messageType"])]
    assert sorted((label[instance], key, value) for instance, key, value in
                  zip(header["INSTANCE_ID"], header["KEY"], header["VALUE"])) == sorted(
        [(CGMES_NAMES["alpha"], "Model.messageType", "EQ"), (CGMES_NAMES["alpha"], "Model.modelingEntity", "ALPHA"),
         (CGMES_NAMES["beta"], "Model.messageType", "SSH"), (CGMES_NAMES["beta"], "Model.modelingEntity", "BETA")])
    renamed = distribution_labels(pandas_frame(cgmes_tools.update_filename_from_FullModel(updated)))
    assert dict(zip(renamed["INSTANCE_ID"].astype(str), renamed["VALUE"])) == label


@pytest.mark.parametrize("flavor", ["pandas", "polars"])
def test_get_metadata_from_FullModel_reads_the_first_header(path_pair, flavor):
    """Over several instances the metadata is the first-loaded header's, as it is for
    files with distinct header IDs."""
    data = build_engine(flavor, parsed(path_pair))
    metadata = cgmes_tools.get_metadata_from_FullModel(data)
    assert set(metadata.items()) == header_rows(path_pair.order[0]) - {("Type", "FullModel")}


@pytest.mark.parametrize("flavor", ["pandas", "polars"])
def test_get_metadata_from_FullModel_per_instance(pair, flavor):
    """Read from one instance's rows, the header metadata is that twin's."""
    data = parsed(pair).astype({"INSTANCE_ID": str})
    for twin, instance in pair.instances(data).items():
        one = build_engine(flavor, data[data["INSTANCE_ID"] == instance].reset_index(drop=True))
        metadata = cgmes_tools.get_metadata_from_FullModel(one)
        assert set(metadata.items()) == header_rows(twin) - {("Type", "FullModel")}


def _persistent_id_recipe(index):
    """Python block *index* of docs/parsers.md "Persistent IDs for a use case" (0: the short
    header-ID form, 1: the recipe per rule), without its paths line."""
    from pathlib import Path
    text = (Path(__file__).parent.parent / "docs" / "parsers.md").read_text()
    section = text.split("### Persistent IDs for a use case", 1)[1].split("\n## ", 1)[0]
    block = section.split("```python\n")[index + 1].split("```", 1)[0]
    lines = block.splitlines()
    assert any(line.startswith("paths = ") for line in lines)
    return "\n".join(line for line in lines if not line.startswith("paths = "))


def _run_recipe(sources, index=1):
    namespace = {"paths": sources}
    exec(_persistent_id_recipe(index), namespace)
    return namespace


def test_persistent_id_short_form():
    """The short docs form: files with their own header IDs take them as INSTANCE_ID;
    the twins, sharing one, stop at the check."""
    other = "0d4f7a52-93b1-4e2c-8a6f-5c1e2b3d4f60"
    unique = _run_recipe([named("alpha.xml", cimxml("alpha")),
                          named("beta.xml", cimxml("beta").replace(HEADER.encode(), other.encode()))], index=0)
    assert set(unique["data"]["INSTANCE_ID"]) == {HEADER, other}
    with pytest.raises(AssertionError, match="header IDs are reused"):
        _run_recipe([named("alpha.xml", cimxml("alpha")), named("beta.xml", cimxml("beta"))], index=0)


def test_persistent_id_recipe_per_rule():
    """The docs recipe on the twins: the header ID collides; the header hash, the content
    hash and the label give each twin its own ID, the same on every parse."""
    def sources():
        return [named("alpha.xml", cimxml("alpha")), named("beta.xml", cimxml("beta"))]
    first, second = _run_recipe(sources()), _run_recipe(sources())
    assert list(first["by_header_id"].values()) == [HEADER, HEADER]
    for rule in ("by_header", "by_content", "by_label"):
        assert len(set(first[rule].values())) == 2, rule
        assert sorted(first[rule].values()) == sorted(second[rule].values()), rule
    assert set(first["data"]["INSTANCE_ID"]) == set(first["by_content"].values())


def test_persistent_id_recipe_refuses_a_shared_id():
    """Two files with one content get one content hash: the recipe's check stops."""
    with pytest.raises(ValueError, match="one INSTANCE_ID"):
        _run_recipe([named("a.xml", cimxml("alpha")), named("copy/a.xml", cimxml("alpha"))])
