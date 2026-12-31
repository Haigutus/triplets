"""The IRI contract — one case table per rule, every flavor held to the scalar definition.

Scalar ``triplets.iri`` is the readable rule. Each table below is the contract;
the pandas (object + arrow strings), polars and duckdb flavors are run over the
same rows through one adapter each. The cython parser is checked on a parse
fixture; the qlever C++ ingest in ``test_sparql_qlever_ingest.py``.
"""
import json
import math
import re
from pathlib import Path

import pandas
import pytest

import triplets
from triplets import iri
from triplets.export_schema import schemas
from triplets.iri import CIM_NS, RDF_TYPE, TRIPLETS_NS, XSD_NS, iri_duckdb, iri_pandas

CIM16 = "http://iec.ch/TC57/2013/CIM-schema-cim16#"
NC = "https://cim4.eu/ns/nc#"
UUID = "0f7a1c4e-3b2d-4c5a-9e8f-1a2b3c4d5e6f"

# Two profiles, one name declared in both (first wins), one non-dict section (skipped).
RDF_MAP = {
    "EQ": {
        "Breaker": {"type": "Class", "namespace": CIM16},
        "ACLineSegment.r": {"type": "Attribute", "xsd:type": "xsd:float", "namespace": CIM16},
        "IdentifiedObject.name": {"type": "Attribute", "xsd:type": "xsd:string", "namespace": CIM16},
        "IdentifiedObject.mRID": {"type": "Attribute", "xsd:type": "xsd:string", "namespace": CIM16},
        "Model.modelingAuthoritySet": {"type": "Attribute", "xsd:type": "xsd:anyURI", "namespace": CIM16},
        "Diagram.orientation": {"type": "Enumeration", "xsd:type": "xsd:anyURI", "namespace": CIM16},
        "OrientationKind.negative": {"type": "EnumerationValue", "namespace": CIM16},
        "Terminal.ConductingEquipment": {"type": "Association", "xsd:type": "xsd:anyURI", "namespace": CIM16},
        "NcClass": {"type": "Class", "namespace": NC},
        "Float": {"type": "Primitive", "xsd:type": "xsd:float", "namespace": CIM16},   # not a KEY: no value type, no datatype
        "Legacy.untyped": {"xsd:type": "xsd:float", "namespace": CIM16},               # no entry type: an undefined KEY
        "SvPowerFlow.p": {"type": "Attribute", "xsd:type": "cim:ActivePower", "namespace": CIM16},
        "SvVoltage.v": {"type": "Attribute", "xsd:type": CIM16 + "Voltage", "namespace": CIM16},
        "IdentifiedObject.description": {"type": "Attribute", "xsd:type": XSD_NS + "string", "namespace": CIM16},
        "Model.description": {"type": "Attribute", "xsd:type": "", "namespace": CIM16},     # LangString in a bundle
        "Model.label": {"type": "Attribute", "xsd:type": "rdf:langString", "namespace": CIM16},
    },
    "SSH": {"Breaker": {"type": "Class", "namespace": NC}},
    "ProfileNamespaceMap": {"cim": CIM16},
}
NAMESPACES = iri.namespaces(RDF_MAP)
VALUE_TYPES = iri.value_types(RDF_MAP)
DATATYPES = iri.datatypes(RDF_MAP)
MAPS = dict(namespaces=NAMESPACES, value_types=VALUE_TYPES, datatypes=DATATYPES)


# ── flat maps ──────────────────────────────────────────────────────────────────

def test_namespaces_first_profile_wins():
    assert NAMESPACES == {"Breaker": CIM16, "ACLineSegment.r": CIM16, "IdentifiedObject.name": CIM16,
                          "IdentifiedObject.mRID": CIM16, "Model.modelingAuthoritySet": CIM16,
                          "Diagram.orientation": CIM16, "OrientationKind.negative": CIM16,
                          "Terminal.ConductingEquipment": CIM16, "NcClass": NC, "Float": CIM16,
                          "Legacy.untyped": CIM16, "SvPowerFlow.p": CIM16, "SvVoltage.v": CIM16,
                          "IdentifiedObject.description": CIM16, "Model.description": CIM16, "Model.label": CIM16}


def test_key_types_carry_type_and_source_lists():
    """``type`` plus whichever of ``stereotype`` / ``rdf:type`` the entry has; first profile wins;
    an entry without ``type`` is left out."""
    schema = {"EQ": {"DateTimeStamp": {"type": "Primitive", "stereotype": ["Primitive", "eumd"],
                                       "rdf:type": ["rdfs:Class"], "xsd:type": "xsd:dateTimeStamp"},
                     "Terminal.ConductingEquipment": {"type": "Association", "rdf:type": ["rdf:Property"]},
                     "Legacy.untyped": {"stereotype": ["attribute"], "xsd:type": "xsd:float"}},
              "SSH": {"DateTimeStamp": {"type": "CIMDatatype"}}}
    assert iri.key_types(schema) == {
        "DateTimeStamp": {"type": "Primitive", "stereotype": ["Primitive", "eumd"], "rdf:type": ["rdfs:Class"]},
        "Terminal.ConductingEquipment": {"type": "Association", "rdf:type": ["rdf:Property"]}}


def test_key_types_hand_made_schema_gives_type_only():
    key_types = iri.key_types(RDF_MAP)
    assert key_types["Terminal.ConductingEquipment"] == {"type": "Association"}
    assert key_types["Breaker"] == {"type": "Class"}
    assert "Legacy.untyped" not in key_types


@pytest.mark.parametrize("name", [name for name in dir(schemas) if name.startswith("ENTSOE_")])
def test_key_types_bundled_schema_datatype(name):
    assert iri.key_types(getattr(schemas, name))["DateTimeStamp"] == \
        {"type": "Primitive", "stereotype": ["Primitive", "eumd"], "rdf:type": ["rdfs:Class"]}


def test_datatypes_attributes_only_string_is_none():
    """Annotation for Attribute literals: any prefixed name or IRI, anyURI included (it is a literal
    datatype); string and langString → None, prefixed or in full; ``""`` → absent. Association /
    Enumeration entries carry xsd:anyURI too but are not literals."""
    assert DATATYPES == {"ACLineSegment.r": XSD_NS + "float", "IdentifiedObject.name": None,
                         "IdentifiedObject.mRID": None, "Model.modelingAuthoritySet": XSD_NS + "anyURI",
                         "SvPowerFlow.p": CIM16 + "ActivePower", "SvVoltage.v": CIM16 + "Voltage",
                         "IdentifiedObject.description": None, "Model.label": None}


def test_prefixes_first_binding_wins_and_built_ins_fill_gaps():
    schema = {"EQ": {"ProfileNamespaceMap": {"cim": CIM16, "xsd": "http://example.org/xsd#"}},
              "SSH": {"ProfileNamespaceMap": {"cim": CIM_NS, "nc": NC}},
              "ProfileNamespaceMap": {"dcterms": "http://purl.org/dc/terms/"}}
    assert iri.prefixes(schema) == {"dcterms": "http://purl.org/dc/terms/", "cim": CIM16, "nc": NC,
                                    "xsd": "http://example.org/xsd#",          # the schema's own binding
                                    "rdf": iri.RDF_NS, "rdfs": iri.RDFS_NS}
    assert iri.prefixes(None) == {"xsd": XSD_NS, "rdf": iri.RDF_NS, "rdfs": iri.RDFS_NS}


@pytest.mark.parametrize("text, message", [("foo:ActivePower", "'foo:ActivePower' — prefix 'foo' is not bound"),
                                           ("float", "'float' has no prefix")])
def test_datatypes_unresolvable_type_raises(text, message):
    schema = {"SV": {"SvPowerFlow.p": {"type": "Attribute", "xsd:type": text}}}
    with pytest.raises(ValueError, match=f"SvPowerFlow.p: xsd:type {message}"):
        iri.datatypes(schema)


def test_datatypes_checks_every_definition_of_a_key():
    """A wrong type in another profile than the one that decides raises too."""
    schema = {"EQ": {"SvPowerFlow.p": {"type": "Attribute", "xsd:type": "xsd:float"}},
              "SV": {"SvPowerFlow.p": {"type": "Attribute", "xsd:type": "float"}}}
    with pytest.raises(ValueError, match="'float' has no prefix"):
        iri.datatypes(schema)


@pytest.mark.parametrize("path", sorted((Path(triplets.__file__).parent / "export_schema").glob("*.json")),
                         ids=lambda path: path.stem)
def test_bundled_schema_datatypes_are_xsd(path):
    """Every bundle writes xsd:* only and resolves without declaring ``xsd`` (NC 2.5.0 does not)."""
    built = iri.datatypes(path)
    assert built and all(datatype.startswith(XSD_NS) for datatype in built.values() if datatype)
    # only the rdf:LangString Attributes are tagged: the NC DatasetMetadata header ones
    assert iri.languages(path) == ({"description": "en", "versionNotes": "en"} if "_NC_" in path.stem else {})


def test_value_types_by_entry_type_only():
    assert VALUE_TYPES == {"ACLineSegment.r": "literal", "IdentifiedObject.name": "literal",
                           "IdentifiedObject.mRID": "literal", "Model.modelingAuthoritySet": "literal",
                           "Diagram.orientation": "enum", "Terminal.ConductingEquipment": "reference",
                           "SvPowerFlow.p": "literal", "SvVoltage.v": "literal",
                           "IdentifiedObject.description": "literal", "Model.description": "literal",
                           "Model.label": "literal"}


def test_flat_maps_without_schema_are_empty():
    assert (iri.namespaces(None), iri.key_types(None), iri.datatypes(None), iri.value_types(None)) == ({}, {}, {}, {})


@pytest.mark.parametrize("build", [iri.namespaces, iri.key_types, iri.value_types, iri.value_prefixes,
                                   iri.class_id_prefixes, iri._reference_value_prefixes])
def test_maps_take_the_entries_in_place_of_the_schema(build):
    """A caller of several maps reads the schema once."""
    schema = iri.load_rdf_map(schemas.ENTSOE_CGMES_3_0_0_552_ED1)
    schema["EQ"]["Substation"]["attrib"]["value_prefix"] = "http://example.org/"
    schema["EQ"]["Equipment.EquipmentContainer"]["attrib"]["value_prefix"] = "http://example.org/"
    assert build(iri.rdf_map_entries(schema)) == build(schema) != {}


def test_flat_maps_from_shipped_schema_path():
    path = "triplets/export_schema/ENTSOE_CGMES_2.4.15_552_ED1.json"
    rdf_map = iri.load_rdf_map(path)
    assert iri.value_types(rdf_map)["Diagram.DiagramStyle"] == "reference"
    assert iri.value_types(rdf_map)["Diagram.orientation"] == "enum"
    assert iri.datatypes(rdf_map)["ACLineSegment.r"] == XSD_NS + "float"
    assert "Diagram.DiagramStyle" not in iri.datatypes(rdf_map)          # Association: never a datatype
    assert iri.namespaces(rdf_map)["OrientationKind.negative"] == CIM16
    assert "Equipment" not in iri.namespaces(rdf_map)          # abstract: no entry → undefined_namespace at use


def test_flat_schema_gives_the_same_maps_as_sectioned():
    """A root dict with a ``type`` string is an entry, one without is a section."""
    typed = {name: entry for name, entry in RDF_MAP["EQ"].items() if "type" in entry}   # at the root, untyped reads as a section
    flat = {**typed, "ProfileNamespaceMap": {"cim": CIM16}}
    sectioned = {"EQ": typed, "ProfileNamespaceMap": {"cim": CIM16}}
    for build in (iri.namespaces, iri.value_types, iri.datatypes, iri.key_types):
        assert build(flat) == build(sectioned) != {}


def test_mixed_schema_root_entry_wins():
    mixed = {"SSH": {"Breaker": {"type": "Association", "namespace": NC}},
             "Breaker": {"type": "Attribute", "namespace": CIM16}}
    assert iri.namespaces(mixed) == {"Breaker": CIM16}
    assert iri.value_types(mixed) == {"Breaker": "literal"}


def test_nquads_with_flat_schema_writes_schema_namespaces():
    flat = iri.load_rdf_map(schemas.ENTSOE_CGMES_3_0_0_552_ED2)["EQ"]
    data = pandas.DataFrame([("b1", "Type", "Breaker", "i"), ("b1", "Switch.normalOpen", "true", "i")],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    lines = data.export_to_nquads(rdf_map=flat, export_to_memory=True).read().decode().splitlines()
    assert f"<urn:uuid:b1> <{RDF_TYPE}> <{CIM_NS}Breaker> <urn:uuid:i> ." in lines
    assert f'<urn:uuid:b1> <{CIM_NS}Switch.normalOpen> "true"^^<{XSD_NS}boolean> <urn:uuid:i> .' in lines
    assert not any(TRIPLETS_NS in line for line in lines)


# A bundle with one attribute retyped to its CIM datatype: the type is the schema's choice,
# written as is by every RDF exporter.
EQ_PROFILE = "http://iec.ch/TC57/ns/CIM/CoreEquipment-EU/3.0"
LINE = "11111111-1111-1111-1111-111111111111"
RESISTANCE = CIM_NS + "Resistance"


def custom_type_schema():
    schema = iri.load_rdf_map(schemas.ENTSOE_CGMES_3_0_0_552_ED2)
    schema["EQ"]["ACLineSegment.r"]["xsd:type"] = "cim:Resistance"
    return schema


def custom_type_frame():
    return pandas.DataFrame([("i", "Type", "FullModel", "i"), ("i", "Model.profile", EQ_PROFILE, "i"),
                             (LINE, "Type", "ACLineSegment", "i"), (LINE, "ACLineSegment.r", "1.5", "i")],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])


@pytest.mark.parametrize("engine", ["pandas", "polars"])
def test_nquads_custom_datatype_round_trip(engine):
    pytest.importorskip(engine)
    buffer = triplets.export.export_to_nquads(custom_type_frame(), rdf_map=custom_type_schema(), engine=engine,
                                              export_to_memory=True)
    assert f'<urn:uuid:{LINE}> <{CIM_NS}ACLineSegment.r> "1.5"^^<{RESISTANCE}> <urn:uuid:i> .' \
        in buffer.read().decode().splitlines()
    buffer.seek(0)
    read = pandas.read_nquads(buffer)
    assert read.query("KEY == 'ACLineSegment.r'").VALUE.tolist() == ["1.5"]


@pytest.mark.parametrize("engine", ["python_lxml", "cython_pugixml"])
def test_cimxml_writes_custom_datatype(engine):
    if engine == "cython_pugixml":
        pytest.importorskip("triplets.export.cimxml_cython_pugixml")
    kwargs = dict(rdf_map=custom_type_schema(), engine=engine, datatypes=True,
                  export_type="xml_per_instance", export_to_memory=True)
    frame = custom_type_frame()
    out = frame.export_to_cimxml(**kwargs)[0]
    assert f'rdf:datatype="{RESISTANCE}">1.5<' in out.getvalue().decode()
    # no profile resolved: the KEY is written as undefined, still typed (the map spans every profile)
    undefined = frame[frame.KEY != "Model.profile"].export_to_cimxml(export_undefined=True, **kwargs)[0]
    assert f'<triplets:ACLineSegment.r rdf:datatype="{RESISTANCE}">1.5<' in undefined.getvalue().decode()



# ── fixed language tag (schema ``language``) ───────────────────────────────────

@pytest.mark.parametrize("declared", ["", "xsd:string", XSD_NS + "string", "rdf:langString"])
def test_languages_tag_plain_literal_types(declared):
    """``language`` on an untyped or plain-literal Attribute → the tag; it is never also a datatype."""
    schema = {"EQ": {"IdentifiedObject.description": {"type": "Attribute", "xsd:type": declared, "language": "en-GB"},
                     "IdentifiedObject.name": {"type": "Attribute", "xsd:type": "xsd:string"},
                     "Legacy.tagged": {"language": "en"}}}                    # no entry type: not a KEY
    assert iri.languages(schema) == {"IdentifiedObject.description": "en-GB"}
    assert iri.datatypes(schema).get("IdentifiedObject.description") is None


FLOAT_ATTRIBUTE = {"type": "Attribute", "xsd:type": "xsd:float"}


@pytest.mark.parametrize("schema, message", [
    ({"EQ": {"ACLineSegment.r": {**FLOAT_ATTRIBUTE, "language": "en"}}}, "language 'en' with xsd:type 'xsd:float'"),
    # the KEY's type is its first entry's, as datatypes() resolves it — not the tagging entry's own
    ({"EQ": {"ACLineSegment.r": FLOAT_ATTRIBUTE}, "SSH": {"ACLineSegment.r": {"type": "Attribute", "language": "en"}}},
     "language 'en' with xsd:type 'xsd:float'"),
    ({"EQ": {"ACLineSegment.r": {"type": "Attribute", "language": "en_GB"}}},
     "language 'en_GB' is not a BCP 47 language tag")])
def test_languages_invalid_raises(schema, message):
    """In every reader of the tags: the map itself, the N-Quads writers and qlever, the CIM XML writers."""
    from triplets.export.cimxml_utils import key_maps
    from triplets.export.nquads_utils import term_maps
    for build in (iri.languages, term_maps, key_maps):
        with pytest.raises(ValueError, match=re.escape(f"ACLineSegment.r: {message}")):
            build(schema)


DESCRIPTION = "IdentifiedObject.description"


def language_schema():
    schema = iri.load_rdf_map(schemas.ENTSOE_CGMES_3_0_0_552_ED2)
    schema["EQ"][DESCRIPTION]["language"] = "en"
    return schema


def language_frame():
    return pandas.concat([custom_type_frame(), pandas.DataFrame([(LINE, DESCRIPTION, "english", "i")],
                                                                columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])],
                         ignore_index=True)


def test_make_object_language():
    maps = dict(value_types={DESCRIPTION: "literal"}, languages={DESCRIPTION: "en"})
    from triplets.export.nquads_utils import make_object
    assert make_object(DESCRIPTION, 'say "hi"', **maps) == '"say \\"hi\\""@en'


@pytest.mark.parametrize("engine", ["pandas", "polars"])
def test_nquads_language_round_trip(engine):
    """``"text"@tag`` with no ``^^``; read_nquads keeps the value and drops the tag."""
    pytest.importorskip(engine)
    buffer = triplets.export.export_to_nquads(language_frame(), rdf_map=language_schema(), engine=engine,
                                              export_to_memory=True)
    lines = buffer.read().decode().splitlines()
    assert f'<urn:uuid:{LINE}> <{CIM_NS}{DESCRIPTION}> "english"@en <urn:uuid:i> .' in lines
    assert f'<urn:uuid:{LINE}> <{CIM_NS}ACLineSegment.r> "1.5"^^<{XSD_NS}float> <urn:uuid:i> .' in lines
    buffer.seek(0)
    assert pandas.read_nquads(buffer).query(f"KEY == '{DESCRIPTION}'").VALUE.tolist() == ["english"]


@pytest.mark.parametrize("datatypes", [False, True])
@pytest.mark.parametrize("engine", ["python_lxml", "cython_pugixml"])
def test_cimxml_writes_language(engine, datatypes):
    """``xml:lang`` on the literal element (no ``rdf:datatype`` there), whatever ``datatypes`` says;
    with ``datatypes=True`` rdflib reads the ED2 output as the graph of the N-Quads export."""
    if engine == "cython_pugixml":
        pytest.importorskip("triplets.export.cimxml_cython_pugixml")
    rdflib = pytest.importorskip("rdflib")
    from rdflib.compare import isomorphic
    frame, schema = language_frame(), language_schema()
    kwargs = dict(rdf_map=schema, engine=engine, datatypes=datatypes, export_type="xml_per_instance",
                  export_to_memory=True)
    out = frame.export_to_cimxml(**kwargs)[0]
    assert f'<cim:{DESCRIPTION} xml:lang="en">english</cim:{DESCRIPTION}>' in out.getvalue().decode()
    assert pandas.read_RDF([out]).query(f"KEY == '{DESCRIPTION}'").VALUE.tolist() == ["english"]   # tag dropped
    if datatypes:
        dataset = rdflib.Dataset()
        dataset.parse(triplets.export.export_to_nquads(frame, rdf_map=schema, export_undefined=False,
                                                       export_to_memory=True), format="nquads")
        expected = rdflib.Graph()
        for subject, predicate, value, _ in dataset.quads((None, None, None, None)):
            expected.add((subject, predicate, value))
        assert rdflib.Literal("english", lang="en") in set(expected.objects())
        assert isomorphic(rdflib.Graph().parse(data=out.getvalue(), format="xml"), expected)
    # no profile resolved: the KEY is written as undefined, still tagged (the map spans every profile)
    undefined = frame[frame.KEY != "Model.profile"].export_to_cimxml(export_undefined=True, **kwargs)[0]
    assert f'<triplets:{DESCRIPTION} xml:lang="en">english<' in undefined.getvalue().decode()


NC_HEADER_SCHEMAS = [schemas.ENTSOE_NC_2_5_0_552_ED1, schemas.ENTSOE_NC_2_5_0_552_ED2,
                     schemas.ENTSOE_NC_2_4_1_552_ED2]
DATASET = "b2d1215a-a124-4b6e-9df5-85ecdce9793b"


def nc_header_frame():
    return pandas.DataFrame([(DATASET, "Type", "Dataset", DATASET), (DATASET, "keyword", "CO", DATASET),
                             (DATASET, "description", "Contingencies of Belgovia.", DATASET),
                             (DATASET, "versionNotes", "Initial version.", DATASET)],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])


@pytest.mark.parametrize("schema", NC_HEADER_SCHEMAS, ids=lambda path: Path(path).stem)
@pytest.mark.parametrize("engine", ["python_lxml", "cython_pugixml"])
def test_cimxml_nc_header_language(engine, schema):
    """A shipped NC bundle writes the LangString header attributes as the NC files carry them
    (``<dcterms:description xml:lang="en">`` in relicapgrid's Belgovia_SIS.xml)."""
    if engine == "cython_pugixml":
        pytest.importorskip("triplets.export.cimxml_cython_pugixml")
    out = nc_header_frame().export_to_cimxml(rdf_map=schema, engine=engine, export_type="xml_per_instance",
                                             export_to_memory=True)[0].getvalue().decode()
    assert '<dcterms:description xml:lang="en">Contingencies of Belgovia.</dcterms:description>' in out
    assert '<adms:versionNotes xml:lang="en">Initial version.</adms:versionNotes>' in out


@pytest.mark.parametrize("schema", NC_HEADER_SCHEMAS, ids=lambda path: Path(path).stem)
@pytest.mark.parametrize("engine", ["pandas", "polars", "streaming"])
def test_nquads_nc_header_language(engine, schema):
    """The same header attributes as ``"text"@en`` in N-Quads, the stream of batches included."""
    frame = nc_header_frame()
    if engine == "streaming":
        pyarrow = pytest.importorskip("pyarrow")
        pytest.importorskip("polars")
        table = pyarrow.Table.from_pandas(frame, preserve_index=False)
        frame = pyarrow.RecordBatchReader.from_batches(table.schema, table.to_batches())
        engine = "polars"
    pytest.importorskip(engine)
    lines = triplets.export.export_to_nquads(frame, rdf_map=schema, engine=engine,
                                             export_to_memory=True).read().decode().splitlines()
    graph = f"<urn:uuid:{DATASET}>"
    assert f'{graph} <http://purl.org/dc/terms/description> "Contingencies of Belgovia."@en {graph} .' in lines
    assert f'{graph} <http://www.w3.org/ns/adms#versionNotes> "Initial version."@en {graph} .' in lines

# ── local (schema-free), one row per rule ──────────────────────────────────────

LOCAL_CASES = [
    ("local_id", None, None),
    ("local_id", "urn:uuid:" + UUID, UUID),
    ("local_id", "#_" + UUID, UUID),
    ("local_id", "_" + UUID, UUID),
    ("local_id", "urn:uuid:_x", "_x"),                       # exactly one prefix
    ("local_id", "#__x", "_x"),
    ("local_id", "#x", "x"),                                 # rdf:resource="#x" references rdf:ID="x"
    ("local_id", "#", "#"),                                  # the document itself: nothing follows the "#"
    ("local_id", "##c", "#c"),
    ("local_id", "http://example.org/ns#g", "http://example.org/ns#g"),
    ("local_id", "plain", "plain"),
    ("local_value", None, None),
    ("local_value", "#_" + UUID, UUID),
    ("local_value", "urn:uuid:" + UUID, UUID),
    ("local_value", "http://iec.ch/TC57/CIM100#SwitchKind.breaker", "SwitchKind.breaker"),
    ("local_value", "https://cim4.eu/ns/nc#Kind.value", "Kind.value"),
    ("local_value", "http://a#b#c", "c"),                     # last '#'
    ("local_value", "http://example.org/path/only", "http://example.org/path/only"),   # never '/'
    ("local_value", "http://iec.ch/TC57/CIM100#", "http://iec.ch/TC57/CIM100#"),     # namespace: no name
    ("local_value", "http://a#b/", "http://a#b/"),
    ("local_value", "http://a#b#", "http://a#b#"),
    ("local_value", "urn:example:thing", "urn:example:thing"),
    ("local_value", "Breaker", "Breaker"),
    ("local_key", None, None),
    ("local_key", RDF_TYPE, "Type"),
    ("local_key", "http://iec.ch/TC57/CIM100#ACLineSegment.r", "ACLineSegment.r"),
    ("local_key", "urn:example:pred", "pred"),                       # URN: after its last ":"
    ("local_key", "http://purl.org/dc/terms/issued", "issued"),       # "/" namespace: the XML element local name
    ("local_key", "https://schema.org/name", "name"),
    ("local_key", "http://a/b#c", "c"),
    ("local_key", "_ACLineSegment.r", "_ACLineSegment.r"),   # a KEY is not an ID
    ("is_iri", None, False),
    ("is_iri", "http://a", True),
    ("is_iri", "https://a", True),
    ("is_iri", "urn:uuid:a", True),
    ("is_iri", "abc", False),
    ("is_iri", "urn", False),
    ("absolute_id", None, None),
    ("absolute_id", UUID, "urn:uuid:" + UUID),
    ("absolute_id", "_x", "urn:uuid:_x"),
    ("absolute_id", "http://example.org/ns#g", "http://example.org/ns#g"),
    ("absolute_id", "urn:example:g", "urn:example:g"),
    ("absolute_id", "just some text", "urn:uuid:just%20some%20text"),     # stays an IRI: encoded, never a literal
    ("absolute_id", "http://x/a b", "http://x/a%20b"),
    ("encode_iri", None, None),
    ("encode_iri", "a b\t<c>\"{d}|^`\\", "a%20b%09%3Cc%3E%22%7Bd%7D%7C%5E%60%5C"),
    ("encode_iri", "urn:uuid:" + UUID, "urn:uuid:" + UUID),
    ("encode_iri", "http://x/a%20b#c", "http://x/a%20b#c"),               # existing escapes pass untouched
    ("decode_iri", None, None),
    ("decode_iri", "urn:uuid:just%20some%20text", "urn:uuid:just some text"),
    ("decode_iri", "a%3Cb%3E%5C", "a<b>\\"),
    ("decode_iri", "a%41%2F", "a%41%2F"),                                 # only the escapes encode_iri writes
]

SPLIT_CASES = [
    (None, (None, None)),
    ("http://iec.ch/TC57/CIM100#Breaker", ("http://iec.ch/TC57/CIM100#", "Breaker")),
    ("http://purl.org/dc/terms/issued", ("http://purl.org/dc/terms/", "issued")),
    ("https://example.org/vocab/Thing", ("https://example.org/vocab/", "Thing")),
    ("http://a#b#c", ("http://a#b#", "c")),
    ("http://a/b#c", ("http://a/b#", "c")),
    ("#Equipment", ("#", "Equipment")),
    ("urn:uuid:" + UUID, ("urn:uuid:", UUID)),
    ("urn:example:Thing", ("urn:example:", "Thing")),
    ("Breaker", ("", "Breaker")),
]


@pytest.mark.parametrize("text,expected", SPLIT_CASES)
def test_scalar_split_iri(text, expected):
    """The one split: lossless, namespace ends at its delimiter."""
    assert iri.split_iri(text) == expected
    if text is not None:
        assert "".join(expected) == text


@pytest.mark.parametrize("flavor", ["pandas-object", "pandas-arrow", "polars"])
def test_flavor_split_iri_matches_scalar(flavor):
    texts = [t for t, _ in SPLIT_CASES if t is not None]
    expected = [e for t, e in SPLIT_CASES if t is not None]
    if flavor == "polars":
        polars = pytest.importorskip("polars")
        from triplets.iri import iri_polars
        namespace, local = iri_polars.split_iri("x")
        out = polars.DataFrame({"x": texts}).select(namespace.alias("n"), local.alias("l"))
        got = list(zip(out["n"].to_list(), out["l"].to_list()))
    else:
        dtype = object if flavor == "pandas-object" else pandas.ArrowDtype(pytest.importorskip("pyarrow").string())
        namespace, local = iri_pandas.split_iri(pandas.Series(texts, dtype=dtype))
        got = list(zip(namespace.tolist(), local.tolist()))
    assert got == expected


def test_local_key_type_key():
    """rdf:type → the caller's type_key ("Type" is the CIM typed-node KEY)."""
    assert iri.local_key(RDF_TYPE) == iri.TYPE_KEY == "Type"
    assert iri.local_key(RDF_TYPE, type_key="type") == "type"


# (iri, kind, expected) — kind decides name vs node; None guesses without a schema
VALUE_KIND_CASES = [
    (None, None, None),
    ("http://iec.ch/TC57/CIM100#Breaker", "class", "Breaker"),
    ("https://example.org/vocab/Dataset", "class", "Dataset"),                 # "/" class: a name
    ("http://iec.ch/TC57/CIM100#SwitchKind.breaker", "enum", "SwitchKind.breaker"),
    ("http://ex.org/m#b", "reference", "http://ex.org/m#b"),                   # node: namespace not restorable
    ("urn:uuid:" + UUID, "reference", UUID),
    ("#_" + UUID, "reference", UUID),
    ("#plain", "reference", "plain"),
    ("http://ex.org/m#b", None, "b"),                                          # guess: http + "#" → a name
    ("http://example.org/profile/EQ/3.0", None, "http://example.org/profile/EQ/3.0"),   # guess: "/" only → whole
    ("urn:example:thing", None, "urn:example:thing"),
    ("urn:uuid:" + UUID, None, UUID),
    ("http://iec.ch/TC57/CIM100#", None, "http://iec.ch/TC57/CIM100#"),              # guess: namespace → whole
]


@pytest.mark.parametrize("text,kind,expected", VALUE_KIND_CASES)
def test_scalar_local_value_kind(text, kind, expected):
    assert iri.local_value(text, kind) == expected


@pytest.mark.parametrize("flavor", ["pandas-object", "pandas-arrow", "polars"])
def test_flavor_local_value_kind_matches_scalar(flavor):
    """Per-row kinds — same answers as the scalar rule."""
    texts = [t for t, _, _ in VALUE_KIND_CASES]
    kinds = [k for _, k, _ in VALUE_KIND_CASES]
    expected = [e for _, _, e in VALUE_KIND_CASES]
    if flavor == "polars":
        polars = pytest.importorskip("polars")
        from triplets.iri import iri_polars
        frame = polars.DataFrame({"x": texts, "k": kinds}, schema={"x": polars.Utf8, "k": polars.Utf8})
        got = frame.select(iri_polars.local_value("x", polars.col("k")).alias("y"))["y"].to_list()
    else:
        dtype = object if flavor == "pandas-object" else pandas.ArrowDtype(pytest.importorskip("pyarrow").string())
        got = [_norm(v) for v in iri_pandas.local_value(pandas.Series(texts, dtype=dtype), pandas.Series(kinds, dtype=object)).tolist()]
    assert got == expected


# (function, input, with map?, expected) — undefined names take TRIPLETS_NS, with or without a map
NAME_CASES = [
    ("absolute_name", "Breaker", True, CIM16 + "Breaker"),
    ("absolute_name", "Breaker", False, TRIPLETS_NS + "Breaker"),           # no map: every name is undefined
    ("absolute_name", "NcClass", True, NC + "NcClass"),
    ("absolute_name", "Equipment", True, TRIPLETS_NS + "Equipment"),        # not a schema entry
    ("absolute_name", "http://x#Y", True, "http://x#Y"),
    ("absolute_name", "urn:example:Y", True, "urn:example:Y"),
    ("absolute_name", None, True, None),
    ("absolute_name", "Kind.a b", True, TRIPLETS_NS + "Kind.a%20b"),
    ("absolute_key", "Type", True, RDF_TYPE),
    ("absolute_key", "ACLineSegment.r", True, CIM16 + "ACLineSegment.r"),
    ("absolute_key", "ACLineSegment.r", False, TRIPLETS_NS + "ACLineSegment.r"),
    ("absolute_key", "Custom.foo", True, TRIPLETS_NS + "Custom.foo"),
    ("absolute_key", "http://x#p", True, "http://x#p"),
]

# (function, input, with map?, undefined_namespace, expected) — the caller's namespace wins
UNDEFINED_NS_CASES = [
    ("absolute_name", "Equipment", True, CIM_NS, CIM_NS + "Equipment"),
    ("absolute_name", "Breaker", False, CIM_NS, CIM_NS + "Breaker"),
    ("absolute_name", "Breaker", True, "http://acme#", CIM16 + "Breaker"),    # declared: the map wins
    ("absolute_key", "Custom.foo", True, "http://acme#", "http://acme#Custom.foo"),
]

# (key, value, maps?, expected kind, expected payload) — the schema entry type decides, never the text shape
VALUE_CASES = [
    ("Type", "Breaker", True, "iri", CIM16 + "Breaker"),
    ("Type", "Breaker", False, "iri", TRIPLETS_NS + "Breaker"),
    ("Type", "Equipment", True, "iri", TRIPLETS_NS + "Equipment"),                    # class not in the schema
    ("Type", "http://x#Y", True, "iri", "http://x#Y"),
    ("Diagram.orientation", "OrientationKind.negative", True, "iri", CIM16 + "OrientationKind.negative"),
    ("Diagram.orientation", "https://cim4.eu/ns/nc#Kind.x", True, "iri", "https://cim4.eu/ns/nc#Kind.x"),   # absolute enum value
    ("Diagram.orientation", "Nope.value", True, "iri", TRIPLETS_NS + "Nope.value"),   # enum value not in the schema
    ("Terminal.ConductingEquipment", UUID, True, "iri", "urn:uuid:" + UUID),           # reference by schema…
    ("Terminal.ConductingEquipment", UUID.upper(), True, "iri", "urn:uuid:" + UUID.upper()),
    ("Terminal.ConductingEquipment", "_abc", True, "iri", "urn:uuid:_abc"),
    ("Terminal.ConductingEquipment", "urn:uuid:" + UUID, True, "iri", "urn:uuid:" + UUID),
    ("Terminal.ConductingEquipment", "http://example.org/thing", True, "iri", "http://example.org/thing"),
    ("Terminal.ConductingEquipment", "just some text", True, "iri", "urn:uuid:just%20some%20text"),
    ("Diagram.orientation", "Nope.a b", True, "iri", TRIPLETS_NS + "Nope.a%20b"),
    ("Model.modelingAuthoritySet", "http://tso.example/a b", True, "literal", XSD_NS + "anyURI"),   # anyURI text: a literal, verbatim
    ("ACLineSegment.r", "1.5", True, "literal", XSD_NS + "float"),
    ("IdentifiedObject.mRID", UUID, True, "literal", None),                           # attribute: UUID look is irrelevant
    ("IdentifiedObject.name", "https://cim4.eu/ns/nc#Thing", True, "literal", None),  # attribute: IRI look is irrelevant
    ("Model.modelingAuthoritySet", "http://tso.example", True, "literal", XSD_NS + "anyURI"),
    ("Model.modelingAuthoritySet", "not a uri", True, "literal", XSD_NS + "anyURI"),
    ("Legacy.untyped", "1.5", True, "literal", None),                                 # no entry type → undefined KEY
    # undefined KEY (or no schema at all): the text shape decides
    ("X.y", "https://example.org/thing", True, "iri", "https://example.org/thing"),
    ("X.y", UUID, True, "iri", "urn:uuid:" + UUID),
    ("X.y", UUID.upper(), True, "literal", None),                                     # canonical lowercase only
    ("X.y", "plain text", True, "literal", None),
    ("Diagram.orientation", "OrientationKind.negative", False, "literal", None),
    ("Terminal.ConductingEquipment", UUID, False, "iri", "urn:uuid:" + UUID),
    ("Terminal.ConductingEquipment", UUID.upper(), False, "literal", None),
    ("ACLineSegment.r", "1.5", False, "literal", None),
    ("X.y", None, True, "literal", None),
    ("Type", None, True, "literal", None),                                            # a null VALUE is no term
    ("Diagram.orientation", None, True, "literal", None),
    ("Terminal.ConductingEquipment", None, True, "literal", None),
    ("ACLineSegment.r", None, True, "literal", None),
]

# (key, value, defined?) with the map — the rows export_undefined=False keeps
DEFINED_CASES = [
    ("Type", "Breaker", True),
    ("Type", "Equipment", False),
    ("ACLineSegment.r", "1.5", True),
    ("Diagram.orientation", "OrientationKind.negative", True),
    ("Diagram.orientation", "https://cim4.eu/ns/nc#Kind.x", True),                   # absolute enum value passes
    ("Diagram.orientation", "Nope.value", False),
    ("Terminal.ConductingEquipment", "anything", True),
    ("Legacy.untyped", "1.5", False),
    ("X.y", "1.5", False),
]

# (key, node kind the schema fixes) — the exporters' rule; None = decide by value form
# ── flavors: one adapter each, all held to the scalar rule ─────────────────────

def _norm(value):
    return None if value is None or value is pandas.NA or (isinstance(value, float) and math.isnan(value)) else value


def _pandas(dtype):
    def apply(name, inputs, **maps):
        series = pandas.Series(inputs, dtype=dtype)
        return [_norm(v) for v in getattr(iri_pandas, name)(series, **maps).tolist()]

    def apply_value(keys, values, **maps):
        kind, payload = iri_pandas.absolute_value(pandas.Series(keys, dtype=dtype), pandas.Series(values, dtype=dtype), **maps)
        return list(zip(kind.tolist(), [_norm(v) for v in payload.tolist()]))
    return apply, apply_value


def _polars():
    polars = pytest.importorskip("polars")
    from triplets.iri import iri_polars

    def apply(name, inputs, **maps):
        frame = polars.DataFrame({"x": inputs}, schema={"x": polars.Utf8})
        return frame.select(getattr(iri_polars, name)("x", **maps).alias("y"))["y"].to_list()

    def apply_value(keys, values, **maps):
        frame = polars.DataFrame({"KEY": keys, "VALUE": values}, schema={"KEY": polars.Utf8, "VALUE": polars.Utf8})
        kind, payload = iri_polars.absolute_value("KEY", "VALUE", **maps)
        out = frame.select(kind.alias("k"), payload.alias("p"))
        return list(zip(out["k"].to_list(), out["p"].to_list()))
    return apply, apply_value


def _duckdb():
    duckdb = pytest.importorskip("duckdb")

    def apply(name, inputs, **maps):
        frame = pandas.DataFrame({"x": pandas.Series(inputs, dtype=object)})   # noqa: F841 — duckdb sees it by name
        return [row[0] for row in duckdb.sql(f"SELECT {getattr(iri_duckdb, name)('x')} AS y FROM frame").fetchall()]
    return apply, None


FLAVORS = {
    "pandas-object": lambda: _pandas(object),
    "pandas-arrow": lambda: _pandas(pandas.ArrowDtype(pytest.importorskip("pyarrow").string())),
    "polars": _polars,
    "duckdb": _duckdb,
}


def _rows(cases, name):
    return [case[1:] for case in cases if case[0] == name]


@pytest.mark.parametrize("name,text,expected", LOCAL_CASES)
def test_scalar_local(name, text, expected):
    assert getattr(iri, name)(text) == expected


# iri_duckdb holds only the names the duckdb SHACL engine uses
@pytest.mark.parametrize("flavor,name", [(flavor, name) for name in sorted({case[0] for case in LOCAL_CASES})
                                         for flavor in FLAVORS if flavor != "duckdb" or hasattr(iri_duckdb, name)])
def test_flavor_local_matches_scalar(flavor, name):
    apply, _ = FLAVORS[flavor]()
    rows = _rows(LOCAL_CASES, name)
    assert apply(name, [text for text, _ in rows]) == [expected for _, expected in rows]


@pytest.mark.parametrize("name,text,with_namespaces,expected", NAME_CASES)
def test_scalar_absolute_name(name, text, with_namespaces, expected):
    assert getattr(iri, name)(text, NAMESPACES if with_namespaces else None) == expected


@pytest.mark.parametrize("name,text,with_namespaces,undefined_namespace,expected", UNDEFINED_NS_CASES)
def test_scalar_undefined_namespace(name, text, with_namespaces, undefined_namespace, expected):
    assert getattr(iri, name)(text, NAMESPACES if with_namespaces else None, undefined_namespace) == expected


@pytest.mark.parametrize("flavor", ["pandas-object", "pandas-arrow", "polars"])
def test_flavor_undefined_namespace_matches_scalar(flavor):
    apply, _ = FLAVORS[flavor]()
    for name, text, with_namespaces, undefined_namespace, expected in UNDEFINED_NS_CASES:
        namespaces = NAMESPACES if with_namespaces else None
        assert apply(name, [text], namespaces=namespaces, undefined_namespace=undefined_namespace) == [expected]


@pytest.mark.parametrize("flavor", ["pandas-object", "pandas-arrow", "polars"])
@pytest.mark.parametrize("name", ["absolute_name", "absolute_key"])
@pytest.mark.parametrize("with_namespaces", [True, False], ids=["schema", "no-schema"])
def test_flavor_absolute_name_matches_scalar(flavor, name, with_namespaces):
    apply, _ = FLAVORS[flavor]()
    rows = [(t, e) for t, w, e in _rows(NAME_CASES, name) if w == with_namespaces]
    namespaces = NAMESPACES if with_namespaces else None
    assert apply(name, [t for t, _ in rows], namespaces=namespaces) == [e for _, e in rows]


@pytest.mark.parametrize("key,value,with_maps,kind,payload", VALUE_CASES)
def test_scalar_absolute_value(key, value, with_maps, kind, payload):
    assert iri.absolute_value(key, value, **(MAPS if with_maps else {})) == (kind, payload)


@pytest.mark.parametrize("kind, value, expected", [
    ("class", "Breaker", ("iri", CIM_NS + "Breaker")),                # a name: its IRI
    ("enum", "SwitchKind.open", ("iri", CIM_NS + "SwitchKind.open")),
    ("reference", "b1", ("iri", "urn:uuid:b1")),                       # a node
    ("reference", "http://example.org/x#y", ("iri", "http://example.org/x#y")),
    ("literal", "urn:uuid:b1", ("literal", None)),                     # a literal whatever it reads as
    (None, "urn:uuid:b1", ("iri", "urn:uuid:b1")),                     # no kind, no KEY: the text rule
])
def test_scalar_absolute_value_by_kind(kind, value, expected):
    """kind= is the term kind in place of the KEY's schema entry (an Attribute KEY given here)."""
    value_types, namespaces = {"IdentifiedObject.name": "literal"}, {"Breaker": CIM_NS, "SwitchKind.open": CIM_NS}
    assert iri.absolute_value("IdentifiedObject.name" if kind else None, value, namespaces, value_types,
                              kind=kind) == expected


@pytest.mark.parametrize("name, kind", [("Breaker", "class"), ("SwitchKind.open", "enum"), ("ACLineSegment", "class")])
def test_name_kind(name, kind):
    """An IRI held as its local name: the CIM Enumeration.value form is an enum, any other name a class."""
    assert iri.name_kind(name) == kind


@pytest.mark.parametrize("flavor", ["pandas-object", "pandas-arrow", "polars"])
@pytest.mark.parametrize("with_maps", [True, False], ids=["schema", "no-schema"])
def test_flavor_absolute_value_matches_scalar(flavor, with_maps):
    _, apply_value = FLAVORS[flavor]()
    rows = [(k, v, kind, p) for k, v, w, kind, p in VALUE_CASES if w == with_maps]
    got = apply_value([k for k, *_ in rows], [v for _, v, *_ in rows], **(MAPS if with_maps else {}))
    assert got == [(kind, p) for _, _, kind, p in rows]


@pytest.mark.parametrize("key,value,expected", DEFINED_CASES)
def test_scalar_defined(key, value, expected):
    assert iri.defined(key, value, NAMESPACES, VALUE_TYPES) is expected
    assert iri.defined(key, value) is False                                # no schema: nothing is defined


@pytest.mark.parametrize("flavor", ["pandas-object", "pandas-arrow", "polars"])
def test_flavor_defined_matches_scalar(flavor):
    keys, values = [k for k, _, _ in DEFINED_CASES], [v for _, v, _ in DEFINED_CASES]
    expected = [e for _, _, e in DEFINED_CASES]
    if flavor == "polars":
        polars = pytest.importorskip("polars")
        from triplets.iri import iri_polars
        frame = polars.DataFrame({"KEY": keys, "VALUE": values})
        assert frame.select(iri_polars.defined("KEY", "VALUE", NAMESPACES, VALUE_TYPES).alias("d"))["d"].to_list() == expected
    else:
        dtype = object if flavor == "pandas-object" else pandas.ArrowDtype(pytest.importorskip("pyarrow").string())
        got = iri_pandas.defined(pandas.Series(keys, dtype=dtype), pandas.Series(values, dtype=dtype), NAMESPACES, VALUE_TYPES)
        assert got.tolist() == expected


# ── value_prefix: the namespace an Association / Enumeration gives its values ──

EMT = "http://opensource.ieee.org/emtiop01v01#"
CIM100 = "http://iec.ch/TC57/CIM100#"
RESOURCE = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}resource"
PREFIX_MAP = {
    # an enumeration whose values the schema does not list: the prefix is their namespace
    "Limit.direction": {"type": "Enumeration", "namespace": EMT, "values": [],
                        "attrib": {"attribute": RESOURCE, "value_prefix": EMT}},
    # a reference to a property by name (NC PropertyReference): "" resolves the name in the schema
    "Alteration.PropertyReference": {"type": "Association", "namespace": NC,
                                     "attrib": {"attribute": RESOURCE, "value_prefix": ""}},
    "Switch.open": {"type": "Attribute", "namespace": CIM100},
    # CIM XML ID forms: N-Quads writes every reference as urn:uuid:
    "Terminal.ConnectivityNode": {"type": "Association", "namespace": CIM100,
                                  "attrib": {"attribute": RESOURCE, "value_prefix": "#_"}},
    "Terminal.ConductingEquipment": {"type": "Association", "namespace": CIM100,
                                     "attrib": {"attribute": RESOURCE, "value_prefix": "urn:uuid:"}},
    "Terminal.TopologicalNode": {"type": "Association", "namespace": CIM100,             # no value_prefix: as before
                                 "attrib": {"attribute": RESOURCE}},
    "Diagram.orientation": {"type": "Enumeration", "namespace": CIM16,                    # "": the enumeration rule
                            "attrib": {"attribute": RESOURCE, "value_prefix": ""}},
    "OrientationKind.negative": {"type": "EnumerationValue", "namespace": CIM16},
    "Breaker": {"type": "Class", "namespace": CIM16, "attrib": {"attribute": "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about", "value_prefix": "urn:uuid:"}},
}
PREFIX_MAPS = dict(namespaces=iri.namespaces(PREFIX_MAP), value_types=iri.value_types(PREFIX_MAP),
                   value_prefixes=iri.value_prefixes(PREFIX_MAP))

# (key, value, kind, payload)
PREFIX_VALUE_CASES = [
    ("Limit.direction", "LimitKind.high", "iri", EMT + "LimitKind.high"),
    ("Limit.direction", "LimitKind.a b", "iri", EMT + "LimitKind.a%20b"),
    ("Limit.direction", "http://x#K.v", "iri", "http://x#K.v"),                       # absolute: as is
    ("Alteration.PropertyReference", "Switch.open", "iri", CIM100 + "Switch.open"),
    ("Alteration.PropertyReference", "Nope.x", "iri", TRIPLETS_NS + "Nope.x"),        # name not in the schema
    ("Alteration.PropertyReference", CIM100 + "Switch.locked", "iri", CIM100 + "Switch.locked"),
    ("Terminal.ConnectivityNode", UUID, "iri", "urn:uuid:" + UUID),
    ("Terminal.ConductingEquipment", UUID, "iri", "urn:uuid:" + UUID),
    ("Terminal.TopologicalNode", UUID, "iri", "urn:uuid:" + UUID),
    ("Diagram.orientation", "OrientationKind.negative", "iri", CIM16 + "OrientationKind.negative"),
    ("Type", "Breaker", "iri", CIM16 + "Breaker"),
    ("Limit.direction", None, "literal", None),
]

# (key, value, defined?)
PREFIX_DEFINED_CASES = [
    ("Limit.direction", "LimitKind.high", True),                  # the prefix accounts for any value
    ("Alteration.PropertyReference", "Switch.open", True),
    ("Alteration.PropertyReference", "Nope.x", False),            # as an undeclared enumeration value
    ("Alteration.PropertyReference", CIM100 + "Switch.locked", True),
    ("Terminal.ConnectivityNode", "anything", True),
    ("Diagram.orientation", "Nope.value", False),
]


def test_value_prefixes_namespace_or_named_association_only():
    """An absolute prefix, or "" on an Association; ID forms, an Enumeration's "" and a missing
    value_prefix are left out."""
    assert iri.value_prefixes(PREFIX_MAP) == {"Limit.direction": EMT, "Alteration.PropertyReference": ""}
    assert iri.value_prefixes(None) == {}


@pytest.mark.parametrize("path", sorted((Path(triplets.__file__).parent / "export_schema").glob("*.json")),
                         ids=lambda path: path.stem)
def test_bundled_schemas_value_prefix_only_on_property_references(path):
    """The bundles list every enumeration value and give references an ID form, except the NC
    PropertyReference keys: their values are CIM property names."""
    expected = {f"{name}.PropertyReference": "" for name in
                ("FunctionOutputVariable", "GridStateAlteration", "PinEquipment", "StaticPropertyRange")}
    assert iri.value_prefixes(iri.load_rdf_map(str(path))) == (expected if "_NC_" in path.name else {})


@pytest.mark.parametrize("key,value,kind,payload", PREFIX_VALUE_CASES)
def test_scalar_absolute_value_value_prefix(key, value, kind, payload):
    assert iri.absolute_value(key, value, **PREFIX_MAPS) == (kind, payload)


@pytest.mark.parametrize("flavor", ["pandas-object", "pandas-arrow", "polars"])
def test_flavor_absolute_value_value_prefix_matches_scalar(flavor):
    _, apply_value = FLAVORS[flavor]()
    got = apply_value([k for k, *_ in PREFIX_VALUE_CASES], [v for _, v, *_ in PREFIX_VALUE_CASES], **PREFIX_MAPS)
    assert got == [(kind, payload) for _, _, kind, payload in PREFIX_VALUE_CASES]


@pytest.mark.parametrize("key,value,expected", PREFIX_DEFINED_CASES)
def test_scalar_defined_value_prefix(key, value, expected):
    maps = PREFIX_MAPS
    assert iri.defined(key, value, maps["namespaces"], maps["value_types"], maps["value_prefixes"]) is expected


@pytest.mark.parametrize("flavor", ["pandas-object", "pandas-arrow", "polars"])
def test_flavor_defined_value_prefix_matches_scalar(flavor):
    keys, values = [k for k, _, _ in PREFIX_DEFINED_CASES], [v for _, v, _ in PREFIX_DEFINED_CASES]
    maps = (PREFIX_MAPS["namespaces"], PREFIX_MAPS["value_types"], PREFIX_MAPS["value_prefixes"])
    expected = [e for _, _, e in PREFIX_DEFINED_CASES]
    if flavor == "polars":
        polars = pytest.importorskip("polars")
        from triplets.iri import iri_polars
        frame = polars.DataFrame({"KEY": keys, "VALUE": values})
        assert frame.select(iri_polars.defined("KEY", "VALUE", *maps).alias("d"))["d"].to_list() == expected
    else:
        dtype = object if flavor == "pandas-object" else pandas.ArrowDtype(pytest.importorskip("pyarrow").string())
        got = iri_pandas.defined(pandas.Series(keys, dtype=dtype), pandas.Series(values, dtype=dtype), *maps)
        assert got.tolist() == expected


def prefix_frame():
    return pandas.DataFrame([(UUID, "Type", "Breaker", "i"), (UUID, "Limit.direction", "LimitKind.high", "i"),
                             (UUID, "Alteration.PropertyReference", "Switch.open", "i"),
                             (UUID, "Alteration.PropertyReference", "Nope.x", "i"),
                             (UUID, "Terminal.ConductingEquipment", UUID, "i")],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])


@pytest.mark.parametrize("export_undefined", [True, False], ids=["undefined", "defined-only"])
@pytest.mark.parametrize("engine", ["pandas", "polars"])
def test_nquads_value_prefix_matches_cimxml(engine, export_undefined):
    """N-Quads writes the value IRIs the CIM XML export writes, and keeps the same rows."""
    rdflib = pytest.importorskip("rdflib")
    pytest.importorskip(engine)
    frame = prefix_frame()
    xml = frame.export_to_cimxml(rdf_map=PREFIX_MAP, export_type="xml_per_instance", export_to_memory=True,
                                 export_undefined=export_undefined)[0]
    from_xml = {(str(p), str(o)) for _, p, o in rdflib.Graph().parse(data=xml.getvalue(), format="xml")}
    buffer = triplets.export.export_to_nquads(frame, rdf_map=PREFIX_MAP, engine=engine, export_to_memory=True,
                                              export_undefined=export_undefined)
    dataset = rdflib.Dataset()
    dataset.parse(data=buffer.getvalue(), format="nquads")
    from_nquads = {(str(p), str(o)) for _, p, o, _ in dataset.quads()}
    assert from_nquads == from_xml
    assert (EMT + "Limit.direction", EMT + "LimitKind.high") in from_nquads
    assert (NC + "Alteration.PropertyReference", CIM100 + "Switch.open") in from_nquads
    assert ((NC + "Alteration.PropertyReference", TRIPLETS_NS + "Nope.x") in from_nquads) is export_undefined


@pytest.mark.parametrize("export_undefined", [True, False])
def test_nquads_value_prefix_read_back(export_undefined):
    """read_nquads (no schema) gives back the frame the export wrote: the schema goes
    on at export, the names come back on import."""
    frame = prefix_frame()
    buffer = frame.export_to_nquads(rdf_map=PREFIX_MAP, export_to_memory=True, export_undefined=export_undefined)
    rows = lambda data: sorted(map(tuple, data[["ID", "KEY", "VALUE"]].astype(str).values.tolist()))
    written = frame if export_undefined else frame[frame["VALUE"] != "Nope.x"]
    assert rows(pandas.read_nquads(buffer)) == rows(written)


# ── ID prefix: absolute_ids gives a table the IRIs of a parsed file ────────────

SKOS = "http://www.w3.org/2004/02/skos/core#"
EXAMPLE = "http://example.org/"
OTHER = "http://other.example/"
ABOUT = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about"
ID_PREFIX_MAP = {
    "Concept": {"type": "Class", "namespace": SKOS, "attrib": {"attribute": ABOUT, "value_prefix": EXAMPLE}},
    "ConceptScheme": {"type": "Class", "namespace": SKOS, "attrib": {"attribute": ABOUT, "value_prefix": EXAMPLE}},
    "Other": {"type": "Class", "namespace": SKOS, "attrib": {"attribute": ABOUT, "value_prefix": OTHER}},
    "Breaker": {"type": "Class", "namespace": CIM16, "attrib": {"attribute": ABOUT, "value_prefix": "urn:uuid:"}},
    "inScheme": {"type": "Association", "namespace": SKOS, "attrib": {"attribute": RESOURCE, "value_prefix": EXAMPLE}},
    "other": {"type": "Association", "namespace": SKOS, "attrib": {"attribute": RESOURCE, "value_prefix": OTHER}},
    "related": {"type": "Association", "namespace": SKOS},
    "prefLabel": {"type": "Attribute", "namespace": SKOS},
}
# (bare row, the row absolute_ids gives)
ID_PREFIX_CASES = [
    (("x", "Type", "Other", "i1"), (EXAMPLE + "x", "Type", "Other", "i1")),   # two classes: the smallest prefix
    (("x", "Type", "Concept", "i1"), (EXAMPLE + "x", "Type", "Concept", "i1")),
    (("x", "inScheme", "S", "i1"), (EXAMPLE + "x", "inScheme", EXAMPLE + "S", "i1")),
    (("x", "inScheme", EXAMPLE + "S2", "i1"), (EXAMPLE + "x", "inScheme", EXAMPLE + "S2", "i1")),   # absolute: as it is
    (("x", "other", "Y", "i1"), (EXAMPLE + "x", "other", OTHER + "Y", "i1")),
    (("x", "related", "S", "i1"), (EXAMPLE + "x", "related", "S", "i1")),     # no value_prefix: stays bare
    (("x", "prefLabel", "S", "i1"), (EXAMPLE + "x", "prefLabel", "S", "i1")),  # a literal
    (("S", "Type", "ConceptScheme", "i1"), (EXAMPLE + "S", "Type", "ConceptScheme", "i1")),
    (("S", "inScheme", "", "i1"), (EXAMPLE + "S", "inScheme", EXAMPLE, "i1")),   # empty VALUE
    (("a b", "Type", "Concept", "i1"), (EXAMPLE + "a b", "Type", "Concept", "i1")),   # no escaping: the serializers add it
    (("a b", "inScheme", "a b", "i1"), (EXAMPLE + "a b", "inScheme", EXAMPLE + "a b", "i1")),
    (("", "Type", "Concept", "i1"), (EXAMPLE, "Type", "Concept", "i1")),       # empty ID
    ((EXAMPLE + "Abs", "Type", "Concept", "i1"), (EXAMPLE + "Abs", "Type", "Concept", "i1")),
    ((EXAMPLE + "Abs", "inScheme", "S", "i1"), (EXAMPLE + "Abs", "inScheme", EXAMPLE + "S", "i1")),
    (("b1", "Type", "Breaker", "i1"), ("b1", "Type", "Breaker", "i1")),        # urn:uuid: is the CIM XML ID form
    (("c d", "prefLabel", "C", "i1"), ("c d", "prefLabel", "C", "i1")),        # no Type row: stays bare
]
NULL_CASES = [((None, "Type", "Concept", "i1"), (None, "Type", "Concept", "i1")),
              (("x", "inScheme", None, "i1"), (EXAMPLE + "x", "inScheme", None, "i1"))]


def triplets_frame(rows):
    return pandas.DataFrame(rows, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])


BARE = triplets_frame([bare for bare, _ in ID_PREFIX_CASES])
ABSOLUTE = triplets_frame([absolute for _, absolute in ID_PREFIX_CASES])


def triplet_rows(data, columns=("ID", "KEY", "VALUE")):
    return sorted(map(tuple, data[list(columns)].astype(object).where(data[list(columns)].notna(), None)
                      .values.tolist()), key=str)


def as_flavor(frame, flavor):
    """*frame* as *flavor*: a pandas dtype, polars, a polars LazyFrame, pyarrow or a DuckDB connection."""
    if flavor == "pandas-object":
        return frame.astype(object)
    if flavor == "pandas-arrow":
        return frame.astype(pandas.ArrowDtype(pytest.importorskip("pyarrow").string()))
    if flavor == "pandas-category":
        return frame.astype("category")
    if flavor in ("polars", "polars-lazy"):
        data = pytest.importorskip("polars").from_pandas(frame)
        return data.lazy() if flavor == "polars-lazy" else data
    if flavor == "pyarrow":
        return pytest.importorskip("pyarrow").Table.from_pandas(frame, preserve_index=False)
    connection = pytest.importorskip("duckdb").connect()
    connection.register("rows", frame)
    connection.execute("CREATE TABLE triplets AS SELECT * FROM rows")
    connection.unregister("rows")
    return connection


def as_pandas(data):
    """Any flavor absolute_ids gives (a DuckDB relation too) → pandas."""
    module = type(data).__module__
    if module.startswith("polars"):
        return (data.collect() if hasattr(data, "collect") else data).to_pandas()
    if module.startswith("pyarrow"):
        return data.to_pandas()
    if module.startswith(("duckdb", "_duckdb")):
        return data.df()
    return data


ABSOLUTE_IDS_FLAVORS = ["pandas-object", "pandas-arrow", "pandas-category", "polars", "polars-lazy", "pyarrow", "duckdb"]


def test_class_id_prefixes_absolute_class_prefixes_only():
    """An absolute rdf:about prefix of a Class; the CIM XML ID forms are left out."""
    assert iri.class_id_prefixes(ID_PREFIX_MAP) == {"Concept": EXAMPLE, "ConceptScheme": EXAMPLE, "Other": OTHER}
    assert iri.class_id_prefixes(None) == {}


@pytest.mark.parametrize("path", sorted((Path(triplets.__file__).parent / "export_schema").glob("*.json")),
                         ids=lambda path: path.stem)
def test_bundled_schemas_have_no_id_prefix(path):
    """No bundled schema has a class ID prefix or an absolute reference value_prefix: absolute_ids
    gives back its input without reading it."""
    rdf_map = iri.load_rdf_map(str(path))
    assert iri.class_id_prefixes(rdf_map) == {}
    assert iri._reference_value_prefixes(rdf_map) == {}
    unread = object()
    assert iri.absolute_ids(unread, rdf_map) is unread
    assert iri.absolute_ids(unread, str(path)) is unread


@pytest.mark.parametrize("flavor", ABSOLUTE_IDS_FLAVORS)
def test_absolute_ids_case_table(flavor):
    """Each flavor gives the case table's rows, in its own flavor (a DuckDB connection: a relation
    over its table, nothing written), the dtypes kept; the input is not changed."""
    frame = triplets_frame([bare for bare, _ in ID_PREFIX_CASES + NULL_CASES])
    data = as_flavor(frame, flavor)
    result = iri.absolute_ids(data, ID_PREFIX_MAP)
    assert triplet_rows(as_pandas(result), ABSOLUTE.columns) == triplet_rows(
        triplets_frame([absolute for _, absolute in ID_PREFIX_CASES + NULL_CASES]), ABSOLUTE.columns)
    if flavor == "duckdb":
        assert triplet_rows(data.execute("FROM triplets").df(), BARE.columns) == triplet_rows(frame, BARE.columns)
        assert data.execute("SELECT count(*) FROM duckdb_views() WHERE NOT internal").fetchone() == (0,)
        return
    assert type(result) is type(data)
    assert triplet_rows(as_pandas(data), BARE.columns) == triplet_rows(frame, BARE.columns)
    if flavor.startswith("pandas"):
        assert result.dtypes.astype(str).to_dict() == data.dtypes.astype(str).to_dict()


@pytest.mark.parametrize("flavor", ABSOLUTE_IDS_FLAVORS[:-1])
def test_absolute_ids_idempotent(flavor):
    once = iri.absolute_ids(as_flavor(BARE, flavor), ID_PREFIX_MAP)
    assert triplet_rows(as_pandas(iri.absolute_ids(once, ID_PREFIX_MAP))) == triplet_rows(as_pandas(once))


@pytest.mark.parametrize("flavor", ABSOLUTE_IDS_FLAVORS)
def test_absolute_ids_row_order(flavor):
    """The smallest prefix, whatever the order of an ID's Type rows."""
    reversed_rows = BARE.iloc[::-1].reset_index(drop=True)
    assert triplet_rows(as_pandas(iri.absolute_ids(as_flavor(reversed_rows, flavor), ID_PREFIX_MAP))) == \
        triplet_rows(ABSOLUTE)


@pytest.mark.parametrize("rows", [[("a", "Type", "Concept", "i1"), ("o", "Type", "Other", "i1")], []],
                         ids=["every-class-prefixed", "no-rows"])
def test_absolute_ids_pandas_category_mapped_one_to_one(rows):
    """A category VALUE whose classes all have an ID prefix maps to a Categorical, which has no min."""
    frame = triplets_frame(rows)
    result = iri.absolute_ids(frame.astype("category"), ID_PREFIX_MAP)
    assert triplet_rows(result) == triplet_rows(iri.absolute_ids(frame.astype(object), ID_PREFIX_MAP))
    assert (result.dtypes == "category").all()


@pytest.mark.parametrize("schema_name, ID", [("Concept", EXAMPLE + "a"), ("inScheme", "a")])
def test_absolute_ids_parsed_pandas_with_one_kind_of_prefix(schema_name, ID):
    """A frame as the parsers give it, KEY as an arrow dictionary, with a schema that has only a class ID
    prefix, or only a reference value_prefix."""
    pyarrow = pytest.importorskip("pyarrow")
    text, dictionary = pandas.ArrowDtype(pyarrow.string()), pandas.ArrowDtype(pyarrow.dictionary(pyarrow.int32(), pyarrow.string()))
    frame = triplets_frame([("a", "Type", "Concept", "i1"), ("a", "inScheme", "s", "i1")]).astype(
        {"ID": text, "KEY": dictionary, "VALUE": text, "INSTANCE_ID": dictionary})
    result = iri.absolute_ids(frame, {schema_name: ID_PREFIX_MAP[schema_name]})
    reference = EXAMPLE + "s" if schema_name == "inScheme" else "s"
    assert triplet_rows(result) == triplet_rows(triplets_frame([(ID, "Type", "Concept", "i1"), (ID, "inScheme", reference, "i1")]))
    assert (result.dtypes == frame.dtypes).all()


def test_absolute_ids_pandas_non_string_cells_join_as_text():
    """An int ID column and an int VALUE in an object column take the prefix as their text, and
    export as the same text would."""
    frame = triplets_frame([(1, "Type", "Concept", "i1"), (1, "inScheme", 7, "i1"), (1, "prefLabel", 8, "i1")])
    assert triplet_rows(iri.absolute_ids(frame, ID_PREFIX_MAP)) == sorted(
        [(EXAMPLE + "1", "Type", "Concept"), (EXAMPLE + "1", "inScheme", EXAMPLE + "7"),
         (EXAMPLE + "1", "prefLabel", 8)], key=str)
    assert export_nquads(frame, "pandas") == export_nquads(frame.astype(str), "pandas")


def test_absolute_ids_polars_enum_becomes_string():
    """An Enum cannot hold the new IRIs: a rewritten Enum column is a String; a Categorical keeps its dtype."""
    polars = pytest.importorskip("polars")
    data = polars.from_pandas(BARE).with_columns(
        *(polars.col(name).cast(polars.Enum(sorted(set(BARE[name])))) for name in ("ID", "VALUE")),
        polars.col("KEY").cast(polars.Categorical))
    result = iri.absolute_ids(data, ID_PREFIX_MAP)
    assert triplet_rows(result.to_pandas()) == triplet_rows(ABSOLUTE)
    assert (result.schema["ID"], result.schema["VALUE"], result.schema["KEY"]) == (
        polars.String, polars.String, polars.Categorical)


def test_absolute_ids_pyarrow_null_columns_unchanged():
    """A table without a prefixed row (no rows, a null-typed column) is the input itself: a null
    column cannot take strings back; the export and qlever's ingest run the step on it."""
    pyarrow = pytest.importorskip("pyarrow")
    empty = pyarrow.Table.from_pandas(triplets_frame([]), preserve_index=False)
    nulls = pyarrow.table({"ID": ["x", "x"], "KEY": ["Type", "inScheme"], "VALUE": pyarrow.nulls(2),
                           "INSTANCE_ID": ["i1", "i1"]})
    assert pyarrow.types.is_null(empty.schema.field("ID").type)
    assert iri.absolute_ids(empty, ID_PREFIX_MAP) is empty
    assert iri.absolute_ids(nulls, ID_PREFIX_MAP) is nulls
    assert triplets.export.export_to_nquads(empty, rdf_map=ID_PREFIX_MAP, export_to_memory=True).getvalue() == b""


@pytest.mark.parametrize("text", ["string", "large_string"])
def test_absolute_ids_pyarrow_chunks_kept(text):
    """Chunk by chunk in the column's own string type: chunks are never combined, so a column over
    2 GiB in several chunks has no 32-bit offset overflow."""
    pyarrow = pytest.importorskip("pyarrow")
    schema = pyarrow.schema([(name, getattr(pyarrow, text)()) for name in BARE.columns])
    chunk = pyarrow.Table.from_pandas(BARE, preserve_index=False).cast(schema)
    table = pyarrow.concat_tables([chunk, chunk])
    result = iri.absolute_ids(table, ID_PREFIX_MAP)
    assert result.schema == schema
    assert result["ID"].num_chunks == result["VALUE"].num_chunks == 2
    assert triplet_rows(result.to_pandas()) == triplet_rows(pandas.concat([ABSOLUTE, ABSOLUTE]))


def test_absolute_ids_duckdb_keeps_the_table_order():
    """The relation keeps the table's row order (the join alone does not, on a table of some
    size); the N-Quads stream builds it with ordered=False, which drops the sort."""
    duckdb = pytest.importorskip("duckdb")
    rows = 200_000
    frame = triplets_frame({"ID": [f"id{row % (rows // 2)}" for row in range(rows)], "KEY": ["Type", "inScheme"] * (rows // 2),
                            "VALUE": ["Concept", "S"] * (rows // 2), "INSTANCE_ID": [f"i{row}" for row in range(rows)]})
    connection = duckdb.connect(config={"threads": 4})
    connection.register("rows", frame)
    connection.execute("CREATE TABLE triplets AS SELECT * FROM rows")
    assert iri.absolute_ids(connection, ID_PREFIX_MAP).df()["INSTANCE_ID"].tolist() == frame["INSTANCE_ID"].tolist()
    assert "ORDER" not in connection.execute(
        "EXPLAIN " + iri_duckdb.absolute_ids("triplets", iri.class_id_prefixes(ID_PREFIX_MAP),
                                             iri._reference_value_prefixes(ID_PREFIX_MAP), ordered=False)).fetchall()[0][1].upper()


@pytest.mark.parametrize("dtype", ["pandas-object", "pandas-arrow", "pandas-category"])
def test_absolute_ids_pandas_repeated_index(dtype):
    """Rows are rewritten by position: an index that repeats labels (a concat) changes nothing."""
    result = iri.absolute_ids(as_flavor(pandas.concat([BARE, BARE]), dtype), ID_PREFIX_MAP)
    assert triplet_rows(result) == triplet_rows(pandas.concat([ABSOLUTE, ABSOLUTE]))
    assert result.index.tolist() == [*BARE.index, *BARE.index]


@pytest.mark.parametrize("positional", [False, True], ids=["keyword", "positional"])
def test_duckdb_stream_export_reads_a_path_rdf_map_once(positional, tmp_path, monkeypatch):
    """The DuckDB N-Quads stream reads an rdf_map path once, for the step and the export alike."""
    pytest.importorskip("polars")
    path = tmp_path / "rdf_map.json"
    path.write_text(json.dumps(ID_PREFIX_MAP))
    connection = as_flavor(BARE, "duckdb")
    loads = []
    monkeypatch.setattr(json, "load", lambda file, load=json.load: loads.append(file.name) or load(file))
    arguments = ((None, str(path), "polars", True), {}) if positional else (
        (), {"rdf_map": str(path), "engine": "polars", "export_to_memory": True})
    written = connection.triplets.export_to_nquads(*arguments[0], **arguments[1]).getvalue().decode()
    assert sorted(written.splitlines()) == export_nquads(BARE, "duckdb-stream")
    assert loads == [str(path)]


def test_class_and_value_prefixes_first_entry_of_a_name():
    """The first section's entry of a name decides, as the profile merge of a validation scope
    takes it: a later section's prefix is not borrowed."""
    rdf_map = {"P2": {"Concept": {"type": "Class", "namespace": SKOS},
                      "inScheme": {"type": "Association", "namespace": SKOS}},
               "P1": ID_PREFIX_MAP}
    assert iri.class_id_prefixes(rdf_map) == {"ConceptScheme": EXAMPLE, "Other": OTHER}
    assert "inScheme" not in iri.value_prefixes(rdf_map) and iri.value_prefixes(rdf_map)["other"] == OTHER


NQUADS_INPUTS = ["pandas", "polars", "polars-lazy", "pyarrow", "duckdb-stream", "duckdb-pandas"]


def export_nquads(frame, flavor, rdf_map=ID_PREFIX_MAP):
    """The N-Quads lines of *frame* exported from *flavor* (``duckdb-stream``: the connection's
    record-batch stream, ``duckdb-pandas``: its whole-table export)."""
    if flavor.startswith("duckdb"):
        connection = as_flavor(frame, "duckdb")
        engine = "polars" if flavor == "duckdb-stream" else "pandas"
        buffer = connection.triplets.export_to_nquads(rdf_map=rdf_map, engine=engine, export_to_memory=True)
    else:
        data = as_flavor(frame, "pandas-object" if flavor == "pandas" else flavor)
        buffer = triplets.export.export_to_nquads(data, rdf_map=rdf_map, export_to_memory=True,
                                                  engine="pandas" if flavor == "pandas" else "polars")
    return sorted(buffer.getvalue().decode().splitlines())


@pytest.mark.parametrize("flavor", NQUADS_INPUTS)
def test_nquads_bare_and_absolute_write_the_same(flavor):
    """A bare table writes what its absolute_ids table writes, from every input; an ID of a
    prefixed class is the ID prefix + ID in every row, a reference without value_prefix
    ``urn:uuid:``."""
    written = export_nquads(ABSOLUTE, "pandas")
    assert export_nquads(BARE, flavor) == export_nquads(ABSOLUTE, flavor) == written
    assert f"<{EXAMPLE}x> <{SKOS}inScheme> <{EXAMPLE}S> <urn:uuid:i1> ." in written
    assert f"<{EXAMPLE}x> <{SKOS}related> <urn:uuid:S> <urn:uuid:i1> ." in written
    assert f"<{EXAMPLE}a%20b> <{SKOS}inScheme> <{EXAMPLE}a%20b> <urn:uuid:i1> ." in written


@pytest.mark.parametrize("flavor", ["pandas", "polars", "duckdb-stream"])
def test_nquads_id_prefix_column_has_no_effect(flavor):
    """A data column named ID_PREFIX is data: the export reads only ID, KEY, VALUE, INSTANCE_ID."""
    assert export_nquads(BARE.assign(ID_PREFIX="http://poison.example/"), flavor) == export_nquads(BARE, flavor)


def test_nquads_record_batch_reader_writes_rows_as_given():
    """A batch may not hold the Type row of its IDs: a RecordBatchReader is written as given."""
    pyarrow = pytest.importorskip("pyarrow")
    pytest.importorskip("polars")
    table = pyarrow.Table.from_pandas(BARE, preserve_index=False)
    buffer = triplets.export.export_to_nquads(pyarrow.RecordBatchReader.from_batches(table.schema, table.to_batches()),
                                              rdf_map=ID_PREFIX_MAP, engine="polars", export_to_memory=True)
    assert f"<urn:uuid:x> <{SKOS}inScheme> <{EXAMPLE}S> <urn:uuid:i1> ." in buffer.getvalue().decode()


# CIM XML writes an element per class of an ID (two classes with two ID prefixes: two IRIs), and
# none for an ID without a Type row
ONE_CLASS = triplets_frame([bare for bare, _ in ID_PREFIX_CASES if bare[2] != "Other" and bare[0] != "c d"])


def test_nquads_states_the_cimxml_triples():
    """The N-Quads export states the triples of the CIM XML export (IRIs decoded: CIM XML writes
    them as text). CIM XML writes ``related`` (no value_prefix) as a literal: left out."""
    rdflib = pytest.importorskip("rdflib")
    pytest.importorskip("polars")
    dataset = rdflib.Dataset()
    dataset.parse(data="\n".join(export_nquads(ONE_CLASS, "pandas")), format="nquads")
    xml = ONE_CLASS.export_to_cimxml(rdf_map=ID_PREFIX_MAP, export_type="xml_per_instance", export_to_memory=True)[0]

    def terms(triples):
        return {tuple(iri.decode_iri(str(term)) for term in triple) for triple in triples
                if triple[1] != rdflib.URIRef(SKOS + "related")}
    assert terms((s, p, o) for s, p, o, _ in dataset.quads()) == terms(rdflib.Graph().parse(data=xml.getvalue(),
                                                                                         format="xml"))


@pytest.mark.parametrize("engine", ["cython_pugixml_arrow", "python_lxml_pandas"])
def test_cimxml_parse_is_absolute_ids(engine):
    """A bare table exported to CIM XML parses back to its absolute_ids rows."""
    xml = ONE_CLASS.export_to_cimxml(rdf_map=ID_PREFIX_MAP, export_type="xml_per_instance", export_to_memory=True)[0]
    try:
        parsed = triplets.parse(xml, engine=engine)
    except ImportError as error:
        pytest.skip(str(error))
    metadata = parsed.loc[(parsed["KEY"] == "Type") & parsed["VALUE"].isin(iri.METADATA_TYPES), "ID"]
    assert triplet_rows(parsed[~parsed["ID"].isin(metadata)]) == triplet_rows(iri.absolute_ids(ONE_CLASS, ID_PREFIX_MAP))


ID_PREFIX_SHAPES = f"""@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix skos: <{SKOS}> . @prefix ex: <{EXAMPLE}> .
ex:Class a sh:NodeShape ; sh:targetClass skos:Concept ;
    sh:property [ sh:path skos:inScheme ; sh:class skos:ConceptScheme ] ;
    sh:property [ sh:path skos:inScheme ; sh:in ( ex:S ) ] ;
    sh:property [ sh:path skos:related ; sh:class skos:ConceptScheme ] .
ex:Sparql a sh:NodeShape ; sh:targetClass skos:Concept ;
    sh:sparql [ sh:select "SELECT $this ?value WHERE {{ $this skos:inScheme ?value . ?value a skos:Concept }}" ;
                sh:prefixes ex:p ] .
ex:p sh:declare [ sh:prefix "skos" ; sh:namespace "{SKOS}"^^<http://www.w3.org/2001/XMLSchema#anyURI> ] .
ex:Node a sh:NodeShape ; sh:targetNode ex:S, <{EXAMPLE}a%20b>, <urn:uuid:c%20d> ;
    sh:property [ sh:path skos:inScheme ; sh:maxCount 0 ] ; sh:property [ sh:path skos:prefLabel ; sh:maxCount 0 ] .
ex:Objects a sh:NodeShape ; sh:targetObjectsOf skos:inScheme ; sh:property [ sh:path skos:prefLabel ; sh:minCount 1 ] .
ex:Inverse a sh:NodeShape ; sh:targetClass skos:Concept, skos:ConceptScheme ;
    sh:property [ sh:path [ sh:inversePath skos:inScheme ] ; sh:in ( ex:x ) ] ;
    sh:property [ sh:path [ sh:inversePath skos:inScheme ] ; sh:hasValue ex:x ] ;
    sh:property [ sh:path [ sh:inversePath skos:inScheme ] ; sh:nodeKind sh:Literal ] ;
    sh:property [ sh:path [ sh:inversePath skos:inScheme ] ; sh:maxCount 0 ] ."""
VALIDATE_ENGINES = ["pyshacl", "pandas", "polars", "duckdb"]


def found(violations):
    """The findings; a property shape (a blank node, named anew per parse) as "_"."""
    shapes = violations["SOURCE_SHAPE"].astype(str)
    return sorted(map(tuple, violations.assign(SOURCE_SHAPE=shapes.where(shapes.str.startswith("http"), "_"))[
        ["ID", "KEY", "VALUE", "VIOLATION_TYPE", "SOURCE_SHAPE"]].astype(object).fillna("").values.tolist()))


def shacl_found(data, engine):
    """The findings of *engine* on *data* (a pandas frame goes to the polars engine as polars)."""
    rdflib = pytest.importorskip("rdflib")
    pytest.importorskip("pyshacl" if engine == "pyshacl" else engine)
    shapes = rdflib.Graph().parse(data=ID_PREFIX_SHAPES, format="turtle")
    if engine == "polars" and isinstance(data, pandas.DataFrame):
        data = as_flavor(data, "polars")
    return found(triplets.validation.shacl.validate(data, shapes, rdf_map=ID_PREFIX_MAP, engine=engine))


@pytest.fixture(scope="module")
def absolute_found():
    """What pyshacl reports for the absolute rows — the oracle."""
    return shacl_found(ABSOLUTE, "pyshacl")


@pytest.mark.parametrize("order", ["as-given", "reversed"])
@pytest.mark.parametrize("engine", VALIDATE_ENGINES)
def test_validate_bare_reports_as_absolute(engine, order, absolute_found):
    """Every engine reports for the bare rows, in either order, what pyshacl reports for the
    absolute rows: the IDs of a parsed file."""
    rows = BARE if order == "as-given" else BARE.iloc[::-1].reset_index(drop=True)
    assert shacl_found(ABSOLUTE, engine) == shacl_found(rows, engine) == absolute_found
    assert {("c d", "prefLabel", "", "sh:maxCount", "_"),                       # sh:targetNode <urn:uuid:c%20d>
            (EXAMPLE + "a b", "", "", "sh:sparql", EXAMPLE + "Sparql"),          # $this an ID IRI
            (EXAMPLE + "S2", "prefLabel", "", "sh:minCount", "_"),               # an object under value_prefix
            (EXAMPLE + "x", "related", "S", "sh:class", "_")} <= set(absolute_found)   # another node than ex:S


@pytest.mark.parametrize("engine", VALIDATE_ENGINES)
def test_validate_target_objects_of_a_value_prefix_key(engine):
    """The objects of a KEY with an absolute value_prefix are value_prefix + VALUE, a node other
    than the bare ID ``n`` of a class without an ID prefix: the focus IDs and the ``$this`` of a
    sh:sparql constraint are those IRIs on every engine."""
    rdflib = pytest.importorskip("rdflib")
    pytest.importorskip("pyshacl" if engine == "pyshacl" else engine)
    rdf_map = {"A": {"type": "Class", "namespace": SKOS}, "P": {"type": "Class", "namespace": SKOS},
               "refEX": {"type": "Association", "namespace": SKOS,
                         "attrib": {"attribute": RESOURCE, "value_prefix": EXAMPLE}},
               "prefLabel": {"type": "Attribute", "namespace": SKOS}}
    frame = triplets_frame([("s", "Type", "A", "i1"), ("s", "refEX", "zz", "i1"), ("s", "refEX", "n", "i1"),
                            ("n", "Type", "P", "i1"), ("n", "prefLabel", "N", "i1")])
    shapes = rdflib.Graph().parse(data=f"""@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix skos: <{SKOS}> .
        <http://shapes.example/Objects> a sh:NodeShape ; sh:targetObjectsOf skos:refEX ;
            sh:property [ sh:path skos:prefLabel ; sh:minCount 1 ] ;
            sh:sparql [ sh:select "SELECT $this WHERE {{ FILTER NOT EXISTS {{ ?s skos:refEX $this }} }}" ;
                        sh:prefixes <http://shapes.example/p> ] .
        <http://shapes.example/p> sh:declare [ sh:prefix "skos" ;
            sh:namespace "{SKOS}"^^<http://www.w3.org/2001/XMLSchema#anyURI> ] .""", format="turtle")
    data = as_flavor(frame, "polars") if engine == "polars" else frame
    violations = triplets.validation.shacl.validate(data, shapes, rdf_map=rdf_map, engine=engine)
    assert sorted(map(tuple, violations[["ID", "VIOLATION_TYPE"]].values.tolist())) == [
        (EXAMPLE + "n", "sh:minCount"), (EXAMPLE + "zz", "sh:minCount")]


@pytest.mark.parametrize("engine", VALIDATE_ENGINES)
def test_validate_duckdb_connection_reads_the_step_without_writing(engine, absolute_found, tmp_path):
    """A read-only DuckDB connection: the step is a temporary view of the run, gone after it."""
    duckdb = pytest.importorskip("duckdb")
    path = str(tmp_path / "triplets.duckdb")
    connection = duckdb.connect(path)
    connection.register("rows", BARE)
    connection.execute("CREATE TABLE triplets AS SELECT * FROM rows")
    connection.close()
    connection = duckdb.connect(path, read_only=True)
    assert shacl_found(connection, engine) == absolute_found
    assert connection.execute("SELECT count(*) FROM duckdb_views() WHERE NOT internal").fetchone() == (0,)


@pytest.mark.parametrize("order", ["as-given", "reversed"])
@pytest.mark.parametrize("engine", ["rdflib", "oxigraph", "qlever"])
def test_sparql_construct_gives_absolute_ids(engine, order):
    """A CONSTRUCT of the bare rows gives the absolute_ids rows."""
    try:
        triplets.sparql.get_engine(engine)
    except ImportError as error:
        pytest.skip(str(error))
    rows = BARE if order == "as-given" else BARE.iloc[::-1].reset_index(drop=True)
    constructed = triplets.sparql.query(rows, "CONSTRUCT { ?s ?p ?o } WHERE { ?s ?p ?o }", rdf_map=ID_PREFIX_MAP,
                                        engine=engine, return_type="pandas")
    assert triplet_rows(constructed) == triplet_rows(ABSOLUTE)


# the Type rows in i1, the rows read in i2: the ID prefix comes from the whole table
SPLIT = triplets_frame([("x", "Type", "Concept", "i1"), ("S", "Type", "ConceptScheme", "i1"),
                        ("x", "inScheme", "S", "i2")])


@pytest.mark.parametrize("engine", VALIDATE_ENGINES)
def test_validate_scope_reads_ids_prefixed_from_the_whole_table(engine):
    """data_scope keeps i2 only; its ID still has the ID prefix its Type row in i1 gives."""
    rdflib = pytest.importorskip("rdflib")
    pytest.importorskip("pyshacl" if engine == "pyshacl" else engine)
    shapes = rdflib.Graph().parse(data=f"""@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix skos: <{SKOS}> .
        <http://shapes.example/Subjects> a sh:NodeShape ; sh:targetSubjectsOf skos:inScheme ;
            sh:property [ sh:path skos:inScheme ; sh:maxCount 0 ] .""", format="turtle")
    data = as_flavor(SPLIT, "polars") if engine == "polars" else SPLIT
    violations = triplets.validation.shacl.validate(data, shapes, rdf_map=ID_PREFIX_MAP, data_scope=["i2"],
                                                    engine=engine)
    assert violations["ID"].tolist() == [EXAMPLE + "x"]


@pytest.mark.parametrize("engine", ["rdflib", "oxigraph", "qlever"])
def test_sparql_scope_reads_ids_prefixed_from_the_whole_table(engine):
    """data_scope keeps i2 only; its ID still has the ID prefix its Type row in i1 gives."""
    try:
        triplets.sparql.get_engine(engine)
    except ImportError as error:
        pytest.skip(str(error))
    result = triplets.sparql.query(SPLIT, f"SELECT ?s ?o WHERE {{ ?s <{SKOS}inScheme> ?o }}", rdf_map=ID_PREFIX_MAP,
                                   data_scope=["i2"], engine=engine, return_type="pandas")
    assert result.astype(str).values.tolist() == [[EXAMPLE + "x", EXAMPLE + "S"]]


ENRICHED = ["ID", "KEY", "VALUE", "VIOLATION_TYPE", "INSTANCE_ID", "OBJECT_TYPE", "TARGET", "TARGET_ID"]


@pytest.mark.parametrize("flavor", ["pandas-object", "duckdb"])
def test_enrich_bare_fills_as_absolute(flavor):
    """enrich matches a shacl.validate finding to the bare data as to the absolute data."""
    rdflib = pytest.importorskip("rdflib")
    shapes = rdflib.Graph().parse(data=ID_PREFIX_SHAPES, format="turtle")
    violations = triplets.validation.shacl.validate(BARE, shapes, rdf_map=ID_PREFIX_MAP, engine="pandas")
    enriched = [triplets.validation.context.enrich(violations, as_flavor(frame, flavor), rdf_map=ID_PREFIX_MAP)[ENRICHED]
                .astype(object).fillna("").values.tolist() for frame in (BARE, ABSOLUTE)]
    assert enriched[0] == enriched[1]
    assert {row[5] for row in enriched[0]} >= {"Concept", "ConceptScheme"}


def test_enrich_schema_findings_read_the_table_as_it_is():
    """The schema validations read the table as it is: their bare IDs match the bare data."""
    rdf_map = {**ID_PREFIX_MAP, "Concept": {**ID_PREFIX_MAP["Concept"], "parameters": ["prefLabel"]},
               "prefLabel": {**ID_PREFIX_MAP["prefLabel"], "multiplicity": "1..1", "xsd:minOccours": "1",
                             "xsd:maxOccours": "1"}}
    violations = triplets.validation.schema.validate(BARE, rdf_map)
    enriched = triplets.validation.context.enrich(violations, BARE, rdf_map=rdf_map)
    assert set(zip(enriched["ID"], enriched["OBJECT_TYPE"])) >= {("a b", "Concept"), ("", "Concept")}



def test_enrich_steps_with_the_run_profiles():
    """enrich (and to_sarif with data=, which passes no rdf_map_scope) steps the data with the
    profiles the run merged — its rdf_map_scope, else the run's own — so a finding finds its object."""
    rdflib = pytest.importorskip("rdflib")
    concept = {"type": "Class", "namespace": SKOS, "attrib": {"attribute": ABOUT}}
    rdf_map = {"EQ": {"Concept": {**concept, "attrib": {**concept["attrib"], "value_prefix": EXAMPLE}},
                      "prefLabel": ID_PREFIX_MAP["prefLabel"]},
               "SK": {"Concept": {**concept, "attrib": {**concept["attrib"], "value_prefix": OTHER}},
                      "prefLabel": ID_PREFIX_MAP["prefLabel"]},
               "NO": {"Concept": concept, "prefLabel": ID_PREFIX_MAP["prefLabel"]}}
    frame = triplets_frame([("b1", "Type", "Concept", "i1")])
    shapes = rdflib.Graph().parse(data=f"""@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix skos: <{SKOS}> .
        <http://shapes.example/Label> a sh:NodeShape ; sh:targetClass skos:Concept ;
            sh:property [ sh:path skos:prefLabel ; sh:minCount 1 ] .""", format="turtle")
    for scope, expected in (("SK", OTHER + "b1"), (["NO", "EQ"], "b1"), ("*", EXAMPLE + "b1")):
        violations = triplets.validation.shacl.validate(frame, shapes, rdf_map=rdf_map, rdf_map_scope=scope,
                                                        engine="pandas")
        assert violations["ID"].tolist() == [expected]
        for given in (scope, None):
            enriched = triplets.validation.context.enrich(violations, frame, rdf_map=rdf_map, rdf_map_scope=given)
            assert enriched[["OBJECT_TYPE", "INSTANCE_ID"]].values.tolist() == [["Concept", "i1"]]


def test_enrich_duckdb_first_instance_as_pandas():
    """A DuckDB connection attributes a finding to the first instance in the table's order, as
    pandas does: the step keeps the row order."""
    duckdb = pytest.importorskip("duckdb")
    rdflib = pytest.importorskip("rdflib")
    ids = 70_000
    frame = pandas.concat([triplets_frame({"ID": [f"id{row}" for row in range(ids)], "KEY": "Type", "VALUE": "Concept",
                                           "INSTANCE_ID": instance}) for instance in ("i1", "i2", "i3")])
    frame = frame.sample(frac=1, random_state=1).reset_index(drop=True)
    shapes = rdflib.Graph().parse(data=f"""@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix skos: <{SKOS}> .
        <http://shapes.example/Label> a sh:NodeShape ; sh:targetClass skos:Concept ;
            sh:property [ sh:path skos:prefLabel ; sh:minCount 1 ] .""", format="turtle")
    violations = triplets.validation.shacl.validate(frame, shapes, rdf_map=ID_PREFIX_MAP, engine="pandas")
    connection = duckdb.connect(config={"threads": 4})
    connection.register("rows", frame)
    connection.execute("CREATE TABLE triplets AS SELECT * FROM rows")
    enriched = [triplets.validation.context.enrich(violations, data, rdf_map=ID_PREFIX_MAP)["INSTANCE_ID"].tolist()
                for data in (frame, connection)]
    assert enriched[0] == enriched[1]
    assert len(set(enriched[0])) == 3

# ── RDF/XML reference resolution (local_resources=False) ─────────────────────

BASE = "http://iec.ch/TC57/CIM100"
RESOLVE_CASES = [
    (None, BASE, None),
    ("#ACLineSegment", BASE, BASE + "#ACLineSegment"),
    ("#_x", BASE + "#", BASE + "#_x"),                                     # base fragment replaced
    ("", BASE, BASE),
    ("http://entsoe.eu/CIM/SchemaExtension/3/1#X", BASE, "http://entsoe.eu/CIM/SchemaExtension/3/1#X"),
    ("urn:uuid:" + UUID, BASE, "urn:uuid:" + UUID),
    ("other#Y", "http://example.org/ns/doc", "http://example.org/ns/other#Y"),   # relative path join
    ("#X", None, "#X"),                                                    # no base: unchanged
]


@pytest.mark.parametrize("reference,base,expected", RESOLVE_CASES)
def test_resolve_iri(reference, base, expected):
    assert iri.resolve_iri(reference, base) == expected


# ── native mirror: the cython parser applies local_id / local_value in C++ ─────

PARSE_FIXTURE = """<?xml version="1.0" encoding="UTF-8"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
         xmlns:cim="http://iec.ch/TC57/CIM100#" xmlns:nc="https://cim4.eu/ns/nc#"
         xmlns:dcterms="http://purl.org/dc/terms/" xmlns:voc="https://example.org/vocab/">
  <cim:Breaker rdf:about="urn:uuid:_x">
    <cim:Equipment.EquipmentContainer rdf:resource="#_{uuid}"/>
    <cim:Switch.open>false</cim:Switch.open>
    <cim:Breaker.kind rdf:resource="http://iec.ch/TC57/CIM100#SwitchKind.breaker"/>
    <cim:Breaker.ref rdf:resource="https://cim4.eu/ns/nc#Kind.value"/>
    <cim:Breaker.uri rdf:resource="http://example.org/path/only"/>
    <cim:Breaker.frag rdf:resource="http://example.org/m#c/d"/>
    <note>free text</note>
  </cim:Breaker>
  <nc:Thing rdf:ID="_abc">
    <nc:Thing.ref rdf:resource="urn:uuid:{uuid}"/>
    <nc:Thing.plain rdf:resource="#plain"/>
    <dcterms:issued>2024-01-01T00:00:00Z</dcterms:issued>
  </nc:Thing>
  <voc:Dataset rdf:about="urn:uuid:_d">
    <dcterms:conformsTo rdf:resource="http://example.org/profile/EQ/3.0"/>
    <dcterms:conformsTo rdf:resource="http://iec.ch/TC57/CIM100#"/>
  </voc:Dataset>
</rdf:RDF>
""".format(uuid=UUID)


PARSE_ENGINES = ["python_lxml_pandas", "python_lxml_arrow", "cython_pugixml_arrow", "rdf_parser.load_RDF_to_list"]
# the same document with the RDF namespace bound to another prefix: engines resolve it by namespace
PARSE_FIXTURES = {"rdf": PARSE_FIXTURE,
                  "r": PARSE_FIXTURE.replace("xmlns:rdf=", "xmlns:r=").replace("rdf:", "r:")}


def _parse(engine, text, tmp_path):
    path = tmp_path / "iri_cases.xml"
    path.write_text(text)
    if engine == "rdf_parser.load_RDF_to_list":
        from triplets import rdf_parser
        return pandas.DataFrame(rdf_parser.load_RDF_to_list(str(path)), columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    try:
        triplets.parser.get_engine(engine)
    except Exception as error:      # extension not built in this environment
        pytest.skip(f"{engine} not available: {error}")
    return triplets.parse(str(path), engine=engine, return_type="pandas")


def _expected_rows(text):
    """The object rows by the triplets.iri rules alone, from lxml's resolved QNames: ID via
    local_id, KEY via local_key, Type VALUE via local_value(kind="class"), a resource via
    local_value (the schema-free guess)."""
    from lxml import etree
    rdf = lambda name: f"{{{iri.RDF_NS}}}{name}"  # noqa: E731
    element_iri = lambda element: (etree.QName(element).namespace or "") + etree.QName(element).localname  # noqa: E731
    rows = set()
    for rdf_object in etree.fromstring(text.encode()):
        object_id = iri.local_id(rdf_object.get(rdf("ID")) or rdf_object.get(rdf("about")) or "")
        rows.add((object_id, iri.TYPE_KEY, iri.local_value(element_iri(rdf_object), "class")))
        for child in rdf_object:
            resource = child.get(rdf("resource"))
            rows.add((object_id, iri.local_key(element_iri(child)),
                      child.text if resource is None else iri.local_value(resource)))
    return rows


@pytest.mark.parametrize("prefix", PARSE_FIXTURES)
@pytest.mark.parametrize("engine", PARSE_ENGINES)
def test_parse_engines_follow_iri_rules(engine, prefix, tmp_path):
    """Every XML parser splits element QNames natively (no IRI string exists) and reads the
    RDF attributes by namespace; its object rows must equal the triplets.iri rules exactly —
    the rules read_nquads applies — for "#" and "/" namespaces, a tag without a namespace,
    and any RDF prefix."""
    text = PARSE_FIXTURES[prefix]
    frame = _parse(engine, text, tmp_path)
    meta = set(frame.loc[(frame["KEY"] == "Type") & frame["VALUE"].isin(["Distribution", "NamespaceMap"]), "ID"])
    rows = set(frame.loc[~frame["ID"].isin(meta), ["ID", "KEY", "VALUE"]].itertuples(index=False, name=None))
    expected = _expected_rows(text)
    assert {("_x", "Type", "Breaker"), ("_x", "note", "free text"), ("abc", "issued", "2024-01-01T00:00:00Z"),
            ("_d", "Type", "Dataset"), ("_x", "Breaker.kind", "SwitchKind.breaker")} <= expected
    assert rows == expected


@pytest.mark.parametrize("engine", ["python_lxml_pandas", "python_lxml_arrow"])
def test_parse_absolute_resources_resolve_against_xml_base(engine, tmp_path):
    """local_resources=False is the absolute form: ID and references resolved against
    xml:base at parse time (rdf:ID="X" → base#X), so nothing downstream needs the base."""
    from lxml import etree
    text = PARSE_FIXTURE.replace('<rdf:RDF ', '<rdf:RDF xml:base="http://example.org/base" ', 1)
    path = tmp_path / "iri_cases.xml"
    path.write_text(text)
    frame = triplets.parse(str(path), engine=engine, return_type="pandas", local_resources=False)
    rdf = lambda name: f"{{{iri.RDF_NS}}}{name}"  # noqa: E731
    base = "http://example.org/base"
    expected = set()
    for rdf_object in etree.fromstring(text.encode()):
        rdf_id = rdf_object.get(rdf("ID"))
        object_id = iri.resolve_iri("#" + rdf_id if rdf_id else rdf_object.get(rdf("about")), base)
        for child in rdf_object:
            resource = child.get(rdf("resource"))
            expected.add((object_id, iri.local_key(etree.QName(child).namespace + etree.QName(child).localname
                                                   if etree.QName(child).namespace else etree.QName(child).localname),
                          child.text if resource is None else iri.resolve_iri(resource, base)))
    rows = set(frame[["ID", "KEY", "VALUE"]].itertuples(index=False, name=None))
    assert expected <= rows
    assert {("http://example.org/base#_abc", "Thing.ref", "urn:uuid:" + UUID),
            ("urn:uuid:_x", "Equipment.EquipmentContainer", "http://example.org/base#_" + UUID)} <= expected
    assert not any(value.startswith("#") for value in frame["VALUE"]) and not any(i.startswith("#") for i in frame["ID"])


@pytest.mark.parametrize("engine", ["python_lxml_pandas", "python_lxml_arrow"])
def test_parse_absolute_without_xml_base_uses_default_base(engine, tmp_path):
    """No declared absolute xml:base: the file location is never a base — default_base
    (http://triplets# unless the caller passes one) is."""
    path = tmp_path / "iri_cases.xml"
    path.write_text(PARSE_FIXTURE)
    frame = triplets.parse(str(path), engine=engine, return_type="pandas", local_resources=False)
    assert "http://triplets#_abc" in set(frame["ID"])
    meta = set(frame.loc[(frame["KEY"] == "Type") & frame["VALUE"].isin(["Distribution", "NamespaceMap"]), "ID"])
    objects = frame[~frame["ID"].isin(meta)]
    assert not any(str(tmp_path) in text for text in objects["ID"].tolist() + objects["VALUE"].tolist())
    custom = triplets.parse(str(path), engine=engine, return_type="pandas", local_resources=False,
                            default_base="http://example.org/base")
    assert "http://example.org/base#_abc" in set(custom["ID"])


@pytest.mark.parametrize("engine", PARSE_ENGINES)
def test_xml_base_row_holds_only_a_declared_absolute_base(engine, tmp_path):
    """The NamespaceMap xml_base row is metadata the schema generator copies (ProfileXMLBase):
    a declared absolute xml:base only — never the file location, on every engine."""
    def base_rows(text):
        frame = _parse(engine, text, tmp_path)
        return frame.loc[frame["KEY"] == "xml_base", "VALUE"].tolist()
    assert base_rows(PARSE_FIXTURE) == []
    declared = PARSE_FIXTURE.replace("<rdf:RDF ", '<rdf:RDF xml:base="http://example.org/base" ', 1)
    assert base_rows(declared) == ["http://example.org/base"]
    relative = PARSE_FIXTURE.replace("<rdf:RDF ", '<rdf:RDF xml:base="relative/dir" ', 1)
    assert base_rows(relative) == []
