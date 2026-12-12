"""The IRI contract — one case table per rule, every flavor held to the scalar definition.

Scalar ``triplets.iri`` is the readable rule. Each table below is the contract;
the pandas (object + arrow strings), polars and duckdb flavors are run over the
same rows through one adapter each. The cython parser is checked on a parse
fixture; the qlever C++ ingest in ``test_sparql_qlever_ingest.py``.
"""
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
    """Both maps raise: an entry point that builds only ``datatypes`` (qlever ingest) fails too."""
    for build in (iri.languages, iri.datatypes):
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
NODE_KIND_CASES = [
    ("Diagram.orientation", "iri"),
    ("Terminal.ConductingEquipment", "iri"),       # whatever the text: exported as an IRI
    ("ACLineSegment.r", "literal"),
    ("IdentifiedObject.name", "literal"),
    ("Model.modelingAuthoritySet", "literal"),     # xsd:anyURI attribute: a literal
    ("Unknown.key", None),
]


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


@pytest.mark.parametrize("key,result", NODE_KIND_CASES)
def test_node_kind(key, result):
    assert iri.node_kind(key, VALUE_TYPES) == result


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


# ── subject prefix: a class's absolute rdf:about namespace ─────────────────────

ABOUT = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about"
SKOS = "http://www.w3.org/2004/02/skos/core#"
EXAMPLE = "http://example.org/"
SUBJECT_MAP = {
    "Concept": {"type": "Class", "namespace": SKOS, "attrib": {"attribute": ABOUT, "value_prefix": EXAMPLE}},
    "ConceptScheme": {"type": "Class", "namespace": SKOS, "attrib": {"attribute": ABOUT, "value_prefix": EXAMPLE}},
    "inScheme": {"type": "Association", "namespace": SKOS, "attrib": {"attribute": RESOURCE, "value_prefix": EXAMPLE}},
    "Breaker": {"type": "Class", "namespace": CIM16, "attrib": {"attribute": ABOUT, "value_prefix": "urn:uuid:"}},  # ID form
}


def test_subject_prefixes_absolute_class_prefixes_only():
    """An absolute rdf:about prefix of a Class; the CIM XML ID forms are left out."""
    assert iri.subject_prefixes(SUBJECT_MAP) == {"Concept": EXAMPLE, "ConceptScheme": EXAMPLE}
    assert iri.subject_prefixes(None) == {}


@pytest.mark.parametrize("path", sorted((Path(triplets.__file__).parent / "export_schema").glob("*.json")),
                         ids=lambda path: path.stem)
def test_bundled_schemas_have_no_subject_prefix(path):
    rdf_map = iri.load_rdf_map(str(path))
    assert iri.subject_prefixes(rdf_map) == {}


# (ID, prefix, subject)
SUBJECT_CASES = [
    ("Scheme", EXAMPLE, EXAMPLE + "Scheme"),
    ("Scheme/a b", EXAMPLE, EXAMPLE + "Scheme/a%20b"),
    ("urn:uuid:x", EXAMPLE, "urn:uuid:x"),                   # absolute: as is
    ("http://other.org/x", EXAMPLE, "http://other.org/x"),
    ("x", "urn:uuid:", "urn:uuid:x"),
]

NODES = {EXAMPLE + "Scheme/a": "Scheme/a"}
# (IRI, ID): exact lookup in NODES, else local_id
NODE_CASES = [
    (EXAMPLE + "Scheme/a", "Scheme/a"),
    (EXAMPLE + "Scheme/b", EXAMPLE + "Scheme/b"),             # under the prefix, not prefixed by the export
    ("urn:uuid:x", "x"),
    (None, None),
]


@pytest.mark.parametrize("text,prefix,expected", SUBJECT_CASES)
def test_scalar_absolute_id_prefix(text, prefix, expected):
    assert iri.absolute_id(text, prefix) == expected


@pytest.mark.parametrize("flavor", ["pandas-object", "pandas-arrow", "polars"])
def test_flavor_absolute_id_prefix_matches_scalar(flavor):
    texts, prefixes, expected = map(list, zip(*SUBJECT_CASES))
    if flavor == "polars":
        polars = pytest.importorskip("polars")
        from triplets.iri import iri_polars
        frame = polars.DataFrame({"x": texts, "p": prefixes})
        assert frame.select(iri_polars.absolute_id("x", polars.col("p")).alias("y"))["y"].to_list() == expected
    else:
        dtype = object if flavor == "pandas-object" else pandas.ArrowDtype(pytest.importorskip("pyarrow").string())
        got = iri_pandas.absolute_id(pandas.Series(texts, dtype=dtype), pandas.Series(prefixes, dtype=object))
        assert got.tolist() == expected


@pytest.mark.parametrize("text,expected", NODE_CASES)
def test_scalar_local_node(text, expected):
    assert iri._local_node(text, NODES) == expected


@pytest.mark.parametrize("flavor", ["pandas-object", "pandas-arrow"])
def test_flavor_local_node_matches_scalar(flavor):
    dtype = object if flavor == "pandas-object" else pandas.ArrowDtype(pytest.importorskip("pyarrow").string())
    texts, expected = map(list, zip(*NODE_CASES))
    assert [_norm(value) for value in iri_pandas._local_node(pandas.Series(texts, dtype=dtype), NODES).tolist()] == expected


def subject_frame(absolute=False):
    """A scheme, a concept in it, and a concept "in" another concept (an sh:class violation);
    *absolute*: the IDs and references as the absolute IRIs a parsed file holds."""
    node = (lambda text: EXAMPLE + text) if absolute else (lambda text: text)
    return pandas.DataFrame([(node("Scheme"), "Type", "ConceptScheme", "i1"), (node("Scheme/a"), "Type", "Concept", "i1"),
                             (node("Scheme/a"), "inScheme", node("Scheme"), "i1"),
                             (node("Scheme/b"), "Type", "Concept", "i1"),
                             (node("Scheme/b"), "inScheme", node("Scheme/a"), "i1")],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])


RELATED_MAP = {**SUBJECT_MAP, "related": {"type": "Association", "namespace": SKOS}}


def related_frame():
    """subject_frame with a reference of an Association without value_prefix (``related``) to
    an object of a prefixed class, and a canonical UUID under a KEY the schema lacks
    (``seeAlso``) naming another."""
    return pandas.concat([subject_frame(), pandas.DataFrame(
        [("Scheme/b", "related", "Scheme/a", "i1"), (UUID, "Type", "Concept", "i1"), ("Scheme/a", "seeAlso", UUID, "i1")],
        columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])], ignore_index=True)


ID_FORMS = pytest.mark.parametrize("absolute", [False, True], ids=["bare", "absolute"])


def triplet_rows(data):
    return sorted(map(tuple, data[["ID", "KEY", "VALUE"]].astype(str).values.tolist()))


def as_flavor(frame, flavor):
    """*frame* as the data of *flavor*: pandas, polars, polars-lazy, pyarrow, or duckdb (a
    connection holding it in the table ``data``, not the default ``triplets``)."""
    if flavor.startswith("polars"):
        data = pytest.importorskip("polars").from_pandas(frame)
        return data.lazy() if flavor == "polars-lazy" else data
    if flavor == "pyarrow":
        return pytest.importorskip("pyarrow").Table.from_pandas(frame, preserve_index=False)
    if flavor == "duckdb":
        connection = pytest.importorskip("duckdb").connect()
        connection.register("_src", frame)
        connection.execute("CREATE TABLE data AS SELECT * FROM _src")
        return connection
    return frame


DATA_FLAVORS = pytest.mark.parametrize("flavor", ["pandas", "polars", "polars-lazy", "pyarrow", "duckdb"])


@DATA_FLAVORS
def test_iri_ids_exact_inverse_from_the_data(flavor):
    """The IRIs the export prefixed, each to its bare ID, from data of any flavor; urn:uuid: + a
    prefixed ID is another node, read whole; an ID or reference that is absolute in the data is
    in neither map; no data is read without a prefix in the schema."""
    from triplets.export import iri_ids
    relation = '"data"' if flavor == "duckdb" else None
    names = ("Scheme", "Scheme/a", "Scheme/b")
    subjects = {**{EXAMPLE + name: name for name in names}, **{"urn:uuid:" + name: "urn:uuid:" + name for name in names}}
    assert iri_ids(as_flavor(subject_frame(), flavor), SUBJECT_MAP, relation) == (subjects, subjects)
    assert iri_ids(as_flavor(subject_frame(absolute=True), flavor), SUBJECT_MAP, relation) == ({}, {})
    assert iri_ids(None, None) == ({}, {})


# ID a/b of a class under EXAMPLE, ID b of a class and a reference VALUE b under EXAMPLE + "a/": one IRI
ONE_NODE_MAP = {**SUBJECT_MAP,
                "Part": {"type": "Class", "namespace": SKOS, "attrib": {"attribute": ABOUT, "value_prefix": EXAMPLE + "a/"}},
                "part": {"type": "Association", "namespace": SKOS,
                         "attrib": {"attribute": RESOURCE, "value_prefix": EXAMPLE + "a/"}}}


@pytest.mark.parametrize("flavor", ["pandas", "polars"])
def test_node_ids_one_node_for_ids_spelling_one_iri(flavor):
    """Distinct IDs that concatenate to one IRI are one node, read back as one ID: a subject ID
    over a reference VALUE in either row order, the first row's of two subject IDs."""
    from triplets.export import iri_ids

    def node_ids(rows):
        nodes = iri_ids(as_flavor(pandas.DataFrame(rows, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"]), flavor),
                        ONE_NODE_MAP)[1]
        return {text: node for text, node in nodes.items() if text != node}   # urn:uuid: + ID reads whole

    referenced = [("x", "part", "b", "i1"), ("a/b", "Type", "Concept", "i1")]
    assert node_ids(referenced) == node_ids(referenced[::-1]) == {EXAMPLE + "a/b": "a/b"}
    typed = [("b", "Type", "Part", "i1"), ("a/b", "Type", "Concept", "i1")]
    assert node_ids(typed) == {EXAMPLE + "a/b": "b"}
    assert node_ids(typed[::-1]) == {EXAMPLE + "a/b": "a/b"}


@ID_FORMS
@pytest.mark.parametrize("engine", ["pandas", "polars"])
def test_nquads_subject_prefix_matches_cimxml(engine, absolute):
    """The subject of an object of a prefixed class is its rdf:about IRI, so the references to
    it join: N-Quads states the triples the CIM XML export states, and every referenced
    object has a type. An absolute ID is written as it is, by both."""
    rdflib = pytest.importorskip("rdflib")
    pytest.importorskip(engine)
    frame = subject_frame(absolute)
    buffer = triplets.export.export_to_nquads(frame, rdf_map=SUBJECT_MAP, engine=engine, export_to_memory=True)
    lines = buffer.getvalue().decode().splitlines()
    assert (f"<{EXAMPLE}Scheme/a> <{SKOS}inScheme> <{EXAMPLE}Scheme> <urn:uuid:i1> .") in lines
    assert (f"<{EXAMPLE}Scheme> <{RDF_TYPE}> <{SKOS}ConceptScheme> <urn:uuid:i1> .") in lines   # graph: urn:uuid:
    dataset = rdflib.Dataset()
    dataset.parse(data=buffer.getvalue(), format="nquads")
    from_nquads = {(s, p, o) for s, p, o, _ in dataset.quads()}
    xml = frame.export_to_cimxml(rdf_map=SUBJECT_MAP, export_type="xml_per_instance", export_to_memory=True)[0]
    assert from_nquads == set(rdflib.Graph().parse(data=xml.getvalue(), format="xml"))
    references = {o for _, p, o in from_nquads if p == rdflib.URIRef(SKOS + "inScheme")}
    assert references and references <= {s for s, p, _ in from_nquads if p == rdflib.RDF.type}


def test_nquads_subject_prefix_streams_across_batches():
    """A streamed export takes each row's subject prefix from its SUBJECT_PREFIX column and its
    reference's from REFERENCE_PREFIX, so an ID whose Type row is in another batch is prefixed,
    as subject and as reference; a reader without both raises."""
    pyarrow = pytest.importorskip("pyarrow")
    polars = pytest.importorskip("polars")
    from triplets.export.nquads_polars import REFERENCE_PREFIX, SUBJECT_PREFIX, _subject_prefixes
    frame = related_frame()
    whole = triplets.export.export_to_nquads(frame, rdf_map=RELATED_MAP, engine="polars", export_to_memory=True)
    rows = polars.from_pandas(frame.iloc[::-1])                                       # attribute rows before Type rows
    by_id = _subject_prefixes(rows, iri.subject_prefixes(RELATED_MAP)).collect()
    subjects = rows.join(by_id, on="ID", how="left")
    prefixed = subjects.join(by_id.rename({"ID": "VALUE", SUBJECT_PREFIX: REFERENCE_PREFIX}), on="VALUE", how="left")
    for table, streams in ((prefixed.to_arrow(), True), (subjects.to_arrow(), False), (rows.to_arrow(), False)):
        reader = pyarrow.RecordBatchReader.from_batches(table.schema, table.to_batches(max_chunksize=1))
        if streams:
            streamed = triplets.export.export_to_nquads(reader, rdf_map=RELATED_MAP, export_to_memory=True)
            assert sorted(streamed.getvalue().splitlines()) == sorted(whole.getvalue().splitlines())
        else:
            with pytest.raises(ValueError, match=REFERENCE_PREFIX):
                triplets.export.export_to_nquads(reader, rdf_map=RELATED_MAP, export_to_memory=True)


def test_duckdb_nquads_subject_prefix_streams():
    """The DuckDB connection streams with the subject and reference prefixes joined in its query."""
    duckdb = pytest.importorskip("duckdb")
    pytest.importorskip("polars")
    frame = related_frame()
    con = duckdb.connect()
    con.register("_src", frame.iloc[::-1])
    con.execute("CREATE TABLE triplets AS SELECT * FROM _src")
    streamed = con.export_to_nquads(None, RELATED_MAP, export_to_memory=True).getvalue()   # rdf_map positional
    whole = triplets.export.export_to_nquads(frame, rdf_map=RELATED_MAP, export_to_memory=True).getvalue()
    assert sorted(streamed.splitlines()) == sorted(whole.splitlines())


def test_polars_lazyframe_nquads_subject_prefix():
    polars = pytest.importorskip("polars")
    frame = related_frame()
    lazy = triplets.export.export_to_nquads(polars.from_pandas(frame).lazy(), rdf_map=RELATED_MAP, engine="polars",
                                            export_to_memory=True)
    whole = triplets.export.export_to_nquads(frame, rdf_map=RELATED_MAP, engine="pandas", export_to_memory=True)
    assert sorted(lazy.getvalue().splitlines()) == sorted(whole.getvalue().splitlines())


@pytest.mark.parametrize("engine", ["pandas", "polars", "polars-lazy", "duckdb"])
def test_nquads_reference_without_value_prefix_is_the_subject_iri(engine):
    """A reference of an Association without value_prefix to an ID of a prefixed class is that
    ID's subject IRI, one with its own absolute value_prefix stays in it, an ID without a subject
    prefix stays urn:uuid:, and a canonical UUID VALUE of a KEY the schema lacks is the subject
    IRI too — every exporter alike."""
    frame = pandas.concat([related_frame(), pandas.DataFrame(
        [("Scheme/b", "related", "Breaker1", "i1"), ("Breaker1", "Type", "Breaker", "i1")],
        columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])])
    if engine == "duckdb":
        pytest.importorskip("polars")
        data = as_flavor(frame, "duckdb")
        lines = data.export_to_nquads(rdf_map=RELATED_MAP, export_to_memory=True, table_name="data").getvalue()
    else:
        lines = triplets.export.export_to_nquads(as_flavor(frame, engine), rdf_map=RELATED_MAP,
                                                 engine=engine.split("-")[0], export_to_memory=True).getvalue()
    lines = lines.decode().splitlines()
    assert f"<{EXAMPLE}Scheme/b> <{SKOS}related> <{EXAMPLE}Scheme/a> <urn:uuid:i1> ." in lines
    assert f"<{EXAMPLE}Scheme/b> <{SKOS}related> <urn:uuid:Breaker1> <urn:uuid:i1> ." in lines
    assert f"<{EXAMPLE}Scheme/a> <{SKOS}inScheme> <{EXAMPLE}Scheme> <urn:uuid:i1> ." in lines
    assert f"<{EXAMPLE}Scheme/a> <{TRIPLETS_NS}seeAlso> <{EXAMPLE}{UUID}> <urn:uuid:i1> ." in lines


@pytest.mark.parametrize("engine", ["rdflib", "oxigraph", "qlever"])
def test_sparql_reference_without_value_prefix_joins_its_subject(engine):
    """Every SPARQL engine loads such a reference — of an Association without value_prefix, a
    UUID under a KEY the schema lacks — as the subject IRI, so it joins its object's type, and
    a CONSTRUCT reads it back as the bare VALUE."""
    try:
        triplets.sparql.get_engine(engine)
    except ImportError as error:
        pytest.skip(str(error))
    frame = related_frame()
    joined = triplets.sparql.query(frame, f"SELECT ?o WHERE {{ ?s ?p ?o . ?o a <{SKOS}Concept> }}",
                                   rdf_map=RELATED_MAP, engine=engine, return_type="pandas")
    assert sorted(joined["o"]) == sorted([EXAMPLE + "Scheme/a", EXAMPLE + "Scheme/a", EXAMPLE + UUID])   # inScheme b → a too
    constructed = triplets.sparql.query(frame, "CONSTRUCT { ?s ?p ?o } WHERE { ?s ?p ?o }", rdf_map=RELATED_MAP,
                                        engine=engine, return_type="pandas")
    assert triplet_rows(constructed) == triplet_rows(frame)


OTHER = "http://other.example/"
MULTI_TYPE_MAP = {**SUBJECT_MAP,
                  "Other": {"type": "Class", "namespace": SKOS, "attrib": {"attribute": ABOUT, "value_prefix": OTHER}}}
# x: Type Other (prefix OTHER), then Concept (EXAMPLE); y: Breaker (urn:uuid:, no subject prefix), then Concept
MULTI_TYPE_ROWS = [("x", "Type", "Other", "i1"), ("x", "Type", "Concept", "i2"),
                   ("y", "Type", "Breaker", "i1"), ("y", "Type", "Concept", "i2")]


def _subjects_pandas(frame):
    buffer = triplets.export.export_to_nquads(frame, rdf_map=MULTI_TYPE_MAP, engine="pandas", export_to_memory=True)
    return {line.split()[0][1:-1] for line in buffer.getvalue().decode().splitlines()}


def _subjects_polars(frame):
    pytest.importorskip("polars")
    buffer = triplets.export.export_to_nquads(frame, rdf_map=MULTI_TYPE_MAP, engine="polars", export_to_memory=True)
    return {line.split()[0][1:-1] for line in buffer.getvalue().decode().splitlines()}


def _subjects_duckdb(frame):
    duckdb = pytest.importorskip("duckdb")
    pytest.importorskip("polars")
    con = duckdb.connect()
    con.register("_src", frame)
    con.execute("CREATE TABLE triplets AS SELECT * FROM _src")
    return {line.split()[0][1:-1] for line in con.export_to_nquads(rdf_map=MULTI_TYPE_MAP, export_to_memory=True)
            .getvalue().decode().splitlines()}


def _subjects_qlever(frame):
    pyarrow = pytest.importorskip("pyarrow")
    pytest.importorskip("triplets.sparql._qlever", reason="qlever extension not built")
    from triplets.sparql import sparql_qlever
    table = sparql_qlever._prefixed_ids(pyarrow.Table.from_pandas(frame, preserve_index=False), MULTI_TYPE_MAP)
    return set(table["ID"].to_pylist())


def _subjects_nodes(frame):
    from triplets.export import iri_ids
    return {text for text, node in iri_ids(frame, MULTI_TYPE_MAP)[0].items() if text != node}


@pytest.mark.parametrize("subjects", [_subjects_pandas, _subjects_polars, _subjects_duckdb, _subjects_qlever, _subjects_nodes],
                         ids=lambda function: function.__name__[len("_subjects_"):])
@pytest.mark.parametrize("reverse", [False, True], ids=["in-order", "reversed"])
def test_subject_prefix_first_type_row_naming_a_prefixed_class(subjects, reverse):
    """An ID with several Type rows takes the prefix of its first Type row (in row order) that
    names a class with a subject prefix, in every instance: the order decides, a class without
    one (Breaker) does not count."""
    frame = pandas.DataFrame(MULTI_TYPE_ROWS[::-1] if reverse else MULTI_TYPE_ROWS,
                             columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    assert subjects(frame) == {EXAMPLE + "x" if reverse else OTHER + "x", EXAMPLE + "y"}


def test_read_nquads_subject_prefix_as_cimxml_parse():
    """read_nquads reads without a schema: the absolute IRIs come back whole, ID and reference
    alike, so they still join — the rows the CIM XML parsers give for the CIM XML export, with
    local_resources True or False."""
    frame = subject_frame()
    nquads = pandas.read_nquads(frame.export_to_nquads(rdf_map=SUBJECT_MAP, export_to_memory=True))
    assert triplet_rows(nquads) == triplet_rows(subject_frame(absolute=True))
    xml = frame.export_to_cimxml(rdf_map=SUBJECT_MAP, export_type="xml_per_instance", export_to_memory=True)[0]
    for local_resources in (True, False):
        xml.seek(0)
        parsed = triplets.parse(xml, local_resources=local_resources, engine="python_lxml_pandas")
        parsed = parsed[parsed["ID"].str.startswith(EXAMPLE)]
        assert triplet_rows(parsed) == triplet_rows(nquads)


SUBJECT_SHAPES = f"""@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix skos: <{SKOS}> .
<http://shapes.example/Concept> a sh:NodeShape ; sh:targetClass skos:Concept ;
    sh:property [ sh:path skos:inScheme ; sh:class skos:ConceptScheme ] ;
    sh:property [ sh:path skos:inScheme ; sh:in ( <{EXAMPLE}Scheme> ) ] ;
    sh:property [ sh:path skos:inScheme ; sh:hasValue <{EXAMPLE}Scheme> ] .
<http://shapes.example/Target> a sh:NodeShape ; sh:targetNode <{EXAMPLE}Scheme/a> ;
    sh:property [ sh:path skos:inScheme ; sh:maxCount 0 ] .
<http://shapes.example/Subjects> a sh:NodeShape ; sh:targetSubjectsOf skos:inScheme ; sh:in ( <{EXAMPLE}Scheme/a> ) .
<http://shapes.example/Objects> a sh:NodeShape ; sh:targetObjectsOf skos:inScheme ; sh:hasValue <{EXAMPLE}Scheme> ."""


def found(violations):
    return sorted(map(tuple, violations[["ID", "VALUE", "VIOLATION_TYPE"]].astype(object).fillna("").values.tolist()))


@ID_FORMS
@pytest.mark.parametrize("engine", ["pandas", "polars", "duckdb"])
def test_pyshacl_subject_prefix_matches_engines(engine, absolute):
    """pyshacl reads the N-Quads graph: the reference to the scheme has its type (no false
    sh:class violation), and focus nodes and values come back as the data holds them — the
    bare IDs the export prefixed, an absolute ID whole — as the vectorized engines report.
    The engines read a shape's IRI (sh:targetNode, an sh:in / sh:hasValue member, on a path
    and on the focus node) as the node the data holds, as pyshacl matches it."""
    rdflib = pytest.importorskip("rdflib")
    pytest.importorskip("pyshacl")
    pytest.importorskip(engine)
    shapes = rdflib.Graph().parse(data=SUBJECT_SHAPES, format="turtle")
    frame = subject_frame(absolute)
    node = (lambda text: EXAMPLE + text) if absolute else (lambda text: text)
    reference = triplets.validation.shacl.validate(frame, shapes, rdf_map=SUBJECT_MAP, engine="pyshacl")
    assert found(reference) == sorted([(node("Scheme/b"), node("Scheme/a"), "sh:in"), (node("Scheme/b"), node("Scheme/a"), "sh:class"),
                                       (node("Scheme/b"), "", "sh:hasValue"), (node("Scheme/a"), "", "sh:maxCount"),
                                       (node("Scheme/b"), "", "sh:in"), (node("Scheme/a"), "", "sh:hasValue")])
    data = pytest.importorskip("polars").from_pandas(frame) if engine == "polars" else frame
    assert found(triplets.validation.shacl.validate(data, shapes, rdf_map=SUBJECT_MAP, engine=engine)) == found(reference)


def shacl_parity(engine, frame, shapes_ttl, rdf_map, expected):
    """pyshacl reports *expected* (``found``) for *shapes_ttl* over *frame*, and *engine* the same."""
    rdflib = pytest.importorskip("rdflib")
    pytest.importorskip("pyshacl")
    pytest.importorskip(engine)
    shapes = rdflib.Graph().parse(data="@prefix sh: <http://www.w3.org/ns/shacl#> . "
                                       f"@prefix skos: <{SKOS}> .\n" + shapes_ttl, format="turtle")
    assert found(triplets.validation.shacl.validate(frame, shapes, rdf_map=rdf_map, engine="pyshacl")) == sorted(expected)
    data = pytest.importorskip("polars").from_pandas(frame) if engine == "polars" else frame
    assert found(triplets.validation.shacl.validate(data, shapes, rdf_map=rdf_map, engine=engine)) == sorted(expected)


@pytest.mark.parametrize("engine", ["pandas", "polars", "duckdb"])
def test_shape_iri_on_reference_without_value_prefix_is_the_subject_iri(engine):
    """A reference KEY without a value_prefix (and a UUID under a KEY the schema lacks) writes
    the subject IRI of a prefixed object, so in pyshacl it joins the object (sh:class, an
    inverse path) and a shape's prefixed IRI is that value, while urn:uuid: + the ID is another
    node — on the engines as in pyshacl."""
    shacl_parity(engine, related_frame(), f"""
        <http://shapes.example/Related> a sh:NodeShape ; sh:targetSubjectsOf skos:related ;
            sh:property [ sh:path skos:related ; sh:class skos:Concept ] ;
            sh:property [ sh:path skos:related ; sh:hasValue <{EXAMPLE}Scheme/a> ] ;
            sh:property [ sh:path skos:related ; sh:in ( <{EXAMPLE}Scheme/a> ) ] ;
            sh:property [ sh:path skos:related ; sh:in ( <urn:uuid:Scheme/a> ) ] .
        <http://shapes.example/Referred> a sh:NodeShape ; sh:targetNode <{EXAMPLE}Scheme/a> ;
            sh:property [ sh:path [ sh:inversePath skos:related ] ; sh:minCount 1 ] .
        <http://shapes.example/Undefined> a sh:NodeShape ; sh:targetSubjectsOf <{CIM_NS}seeAlso> ;
            sh:property [ sh:path <{CIM_NS}seeAlso> ; sh:class skos:Concept ] ;
            sh:property [ sh:path <{CIM_NS}seeAlso> ; sh:in ( <{EXAMPLE}{UUID}> ) ] ;
            sh:property [ sh:path <{CIM_NS}seeAlso> ; sh:hasValue <urn:uuid:{UUID}> ] .""", RELATED_MAP,
                 [("Scheme/b", "Scheme/a", "sh:in"), ("Scheme/a", "", "sh:hasValue")])


@pytest.mark.parametrize("engine", ["pandas", "polars", "duckdb"])
def test_urn_uuid_shape_iri_of_a_prefixed_id_is_another_node(engine):
    """urn:uuid: + an ID of a prefixed class is not that ID's subject: as sh:targetNode it is a
    node without properties, reported whole; as an sh:in / sh:hasValue member on the focus node
    or an inverse path it matches nothing — on the engines as in pyshacl."""
    shacl_parity(engine, subject_frame(), f"""
        <http://shapes.example/Target> a sh:NodeShape ; sh:targetNode <urn:uuid:Scheme/a> ;
            sh:property [ sh:path skos:inScheme ; sh:minCount 1 ] .
        <http://shapes.example/In> a sh:NodeShape ; sh:targetClass skos:Concept ;
            sh:in ( <urn:uuid:Scheme/a> <urn:uuid:Scheme/b> ) .
        <http://shapes.example/Members> a sh:NodeShape ; sh:targetClass skos:ConceptScheme ;
            sh:property [ sh:path [ sh:inversePath skos:inScheme ] ; sh:hasValue <urn:uuid:Scheme/a> ] .""",
                 SUBJECT_MAP, [("urn:uuid:Scheme/a", "", "sh:minCount"), ("Scheme/a", "", "sh:in"),
                               ("Scheme/b", "", "sh:in"), ("Scheme", "", "sh:hasValue")])


OTHER_MAP = {**SUBJECT_MAP, "related": {"type": "Association", "namespace": SKOS,
                                        "attrib": {"attribute": RESOURCE, "value_prefix": OTHER}}}


def other_frame():
    """subject_frame with references in their own value_prefix OTHER, a node apart from the
    subject EXAMPLE + ID of the same bare ID."""
    return pandas.concat([subject_frame(), pandas.DataFrame([("Scheme/a", "related", "Scheme/b", "i1"),
                                                             ("Scheme/b", "related", "Scheme/a", "i1")],
                                                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])],
                         ignore_index=True)


@pytest.mark.parametrize("engine", ["pandas", "polars", "duckdb"])
def test_sparql_target_reference_iri_is_not_the_subject(engine):
    """A SPARQL target projecting reference IRIs in another value_prefix names nodes without
    properties: the focus nodes are those IRIs whole, not the subjects of the same bare IDs —
    on the engines as in pyshacl."""
    shacl_parity(engine, other_frame(), f"""
        <http://shapes.example/T> a sh:NodeShape ;
            sh:target [ a sh:SPARQLTarget ; sh:prefixes <http://shapes.example/p> ;
                        sh:select "SELECT ?this WHERE {{ ?s skos:related ?this }}" ] ;
            sh:property [ sh:path skos:related ; sh:minCount 1 ] .
        <http://shapes.example/p> sh:declare [ sh:prefix "skos" ; sh:namespace "{SKOS}" ] .""",
                 OTHER_MAP, [(OTHER + "Scheme/a", "", "sh:minCount"), (OTHER + "Scheme/b", "", "sh:minCount")])


@pytest.mark.parametrize("engine", ["rdflib", "oxigraph", "qlever"])
def test_sparql_construct_subject_reads_subject_iris_only(engine):
    """A CONSTRUCT subject that is a reference IRI in another value_prefix stays whole; as an
    object it is the reference VALUE — on every SPARQL engine."""
    try:
        triplets.sparql.get_engine(engine)
    except ImportError as error:
        pytest.skip(str(error))
    result = triplets.sparql.query(other_frame(), f"CONSTRUCT {{ ?o <{SKOS}note> \"x\" . ?s <{SKOS}note> ?o }} "
                                                  f"WHERE {{ ?s <{SKOS}related> ?o }}", rdf_map=OTHER_MAP,
                                   engine=engine, return_type="pandas")
    assert triplet_rows(result) == sorted([(OTHER + "Scheme/a", "note", "x"), (OTHER + "Scheme/b", "note", "x"),
                                           ("Scheme/a", "note", "Scheme/b"), ("Scheme/b", "note", "Scheme/a")])


@pytest.mark.parametrize("engine", ["pandas", "polars", "duckdb"])
def test_shape_iri_under_a_reference_prefix_is_not_the_subject(engine):
    """A reference KEY with its own value_prefix writes OTHER + VALUE, a node apart from the
    subject EXAMPLE + ID: a shape's OTHER IRI names no subject, for sh:in and sh:hasValue on
    the focus node and for sh:targetNode, whose focus is reported as that IRI whole — on the
    engines as in pyshacl."""
    shacl_parity(engine, other_frame(), f"""
        <http://shapes.example/In> a sh:NodeShape ; sh:targetClass skos:Concept ; sh:in ( <{OTHER}Scheme/b> ) .
        <http://shapes.example/Has> a sh:NodeShape ; sh:targetClass skos:Concept ; sh:hasValue <{OTHER}Scheme/b> .
        <http://shapes.example/Node> a sh:NodeShape ; sh:targetNode <{OTHER}Scheme/b> ;
            sh:property [ sh:path skos:related ; sh:minCount 1 ] .""", OTHER_MAP,
                 [("Scheme/a", "", "sh:hasValue"), ("Scheme/a", "", "sh:in"), ("Scheme/b", "", "sh:hasValue"),
                  ("Scheme/b", "", "sh:in"), (OTHER + "Scheme/b", "", "sh:minCount")])


@DATA_FLAVORS
def test_report_graph_subject_prefix_terms_as_nquads(flavor):
    """The SHACL report writes a focus node, a reference VALUE — in its KEY's value_prefix, else
    the subject IRI of the ID it names — and an inverse path's subject VALUE as the IRIs
    export_to_nquads writes: the class subject prefix comes from the Type rows of the validated
    data, of any flavor (a DuckDB table by table_name). Without the data a focus node is
    urn:uuid:; the public reader keeps a prefixed IRI whole."""
    rdflib = pytest.importorskip("rdflib")
    from triplets.validation.shacl_report import report_to_violations, to_shacl_report, violations_to_report_graph
    frame = related_frame()
    shapes = rdflib.Graph().parse(data=f"""@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix skos: <{SKOS}> .
        <http://shapes.example/Concept> a sh:NodeShape ; sh:targetClass skos:Concept ;
            sh:property [ sh:path skos:inScheme ; sh:class skos:ConceptScheme ] ;
            sh:property [ sh:path skos:related ; sh:class skos:ConceptScheme ] .
        <http://shapes.example/Members> a sh:NodeShape ; sh:targetClass skos:ConceptScheme ;
            sh:property [ sh:path [ sh:inversePath skos:inScheme ] ; sh:class skos:ConceptScheme ] .""", format="turtle")
    violations = triplets.validation.shacl.validate(frame, shapes, rdf_map=RELATED_MAP, engine="pandas")
    sh = rdflib.Namespace("http://www.w3.org/ns/shacl#")
    table = {"table_name": "data"} if flavor == "duckdb" else {}
    graph = rdflib.Graph().parse(data=to_shacl_report(violations, rdf_map=RELATED_MAP, data=as_flavor(frame, flavor),
                                                      export_to_memory=True, format="nt", **table).getvalue(), format="nt")

    def path(result):
        term = graph.value(result, sh.resultPath)
        return str(term) if isinstance(term, rdflib.URIRef) else "inverse"
    terms = {(path(result), str(graph.value(result, sh.focusNode)), str(graph.value(result, sh.value)))
             for result in graph.subjects(rdflib.RDF.type, sh.ValidationResult)}
    assert terms == {(SKOS + "inScheme", EXAMPLE + "Scheme/b", EXAMPLE + "Scheme/a"),
                     (SKOS + "related", EXAMPLE + "Scheme/b", EXAMPLE + "Scheme/a"),
                     ("inverse", EXAMPLE + "Scheme", EXAMPLE + "Scheme/a")}
    written = rdflib.Dataset()
    written.parse(data=frame.export_to_nquads(rdf_map=RELATED_MAP, export_to_memory=True).getvalue(), format="nquads")
    assert {rdflib.URIRef(node) for *_, focus, value in terms for node in (focus, value)} <= {
        subject for subject, *_ in written.quads()}
    assert set(report_to_violations(graph, rdf_map=RELATED_MAP)["ID"]) == {EXAMPLE + "Scheme/b", EXAMPLE + "Scheme"}
    bare = violations_to_report_graph(violations, rdf_map=RELATED_MAP)
    assert {str(focus) for focus in bare.objects(None, sh.focusNode)} == {"urn:uuid:Scheme/b", "urn:uuid:Scheme"}


SPARQL_SHAPES = f"""@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix skos: <{SKOS}> .
<http://shapes.example/InSchemeOfConcept> a sh:NodeShape ; sh:targetClass skos:Concept ;
    sh:sparql [ sh:select "SELECT $this ?value WHERE {{ $this skos:inScheme ?value . ?value a skos:Concept }}" ;
                sh:prefixes <http://shapes.example/p> ] .
<http://shapes.example/Targeted> a sh:NodeShape ;
    sh:target [ a sh:SPARQLTarget ; sh:prefixes <http://shapes.example/p> ;
                sh:select "SELECT ?this WHERE {{ ?this a skos:Concept }}" ] ;
    sh:property [ sh:path skos:inScheme ; sh:maxCount 0 ] .
<http://shapes.example/p> sh:declare [ sh:prefix "skos" ; sh:namespace "{SKOS}" ] ."""


@ID_FORMS
@pytest.mark.parametrize("sparql_engine", ["rdflib", "oxigraph", "qlever"])
@pytest.mark.parametrize("engine", ["pandas", "polars", "duckdb"])
def test_sparql_shapes_subject_prefix_match_pyshacl(engine, sparql_engine, absolute):
    """sh:sparql binds each focus node as the subject the loaded graph holds, and a SPARQL
    target or result reads it back as the data holds it — on every SPARQL engine, as pyshacl
    reports."""
    rdflib = pytest.importorskip("rdflib")
    pytest.importorskip("pyshacl")
    pytest.importorskip(engine)
    try:
        triplets.set_engine(sparql=sparql_engine)
    except ImportError as error:
        pytest.skip(str(error))
    try:
        shapes = rdflib.Graph().parse(data=SPARQL_SHAPES, format="turtle")
        frame = subject_frame(absolute)
        node = (lambda text: EXAMPLE + text) if absolute else (lambda text: text)
        reference = triplets.validation.shacl.validate(frame, shapes, rdf_map=SUBJECT_MAP, engine="pyshacl")
        assert found(reference) == [(node("Scheme/a"), "", "sh:maxCount"), (node("Scheme/b"), "", "sh:maxCount"),
                                    (node("Scheme/b"), node("Scheme/a"), "sh:sparql")]
        data = pytest.importorskip("polars").from_pandas(frame) if engine == "polars" else frame
        assert found(triplets.validation.shacl.validate(data, shapes, rdf_map=SUBJECT_MAP, engine=engine)) == found(reference)
    finally:
        triplets.set_engine(sparql=None)


@ID_FORMS
@pytest.mark.parametrize("engine", ["rdflib", "oxigraph", "qlever"])
def test_sparql_select_subject_prefix_same_subjects(engine, absolute):
    """Every SPARQL engine loads the subject IRIs the N-Quads export writes, so a reference
    joins its object and a query names it by its IRI, whichever form the data holds."""
    try:
        triplets.sparql.get_engine(engine)
    except ImportError as error:
        pytest.skip(str(error))
    result = triplets.sparql.query(subject_frame(absolute), f"SELECT ?s WHERE {{ ?s <{SKOS}inScheme> <{EXAMPLE}Scheme> . "
                                   f"<{EXAMPLE}Scheme> a <{SKOS}ConceptScheme> }}", rdf_map=SUBJECT_MAP, engine=engine,
                                   return_type="pandas")
    assert result.values.tolist() == [[EXAMPLE + "Scheme/a"]]


@ID_FORMS
@pytest.mark.parametrize("engine", ["rdflib", "oxigraph", "qlever"])
def test_sparql_construct_subject_prefix_gives_the_data_ids(engine, absolute):
    """A CONSTRUCT over the loaded graph gives back the frame: the IRIs the export prefixed are
    the bare IDs, an absolute ID stays whole, on every SPARQL engine."""
    try:
        triplets.sparql.get_engine(engine)
    except ImportError as error:
        pytest.skip(str(error))
    frame = subject_frame(absolute)
    result = triplets.sparql.query(frame, "CONSTRUCT { ?s ?p ?o } WHERE { ?s ?p ?o }", rdf_map=SUBJECT_MAP,
                                   engine=engine, return_type="pandas")
    assert triplet_rows(result) == triplet_rows(frame)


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
