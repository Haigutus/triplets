"""The IRI contract — one case table per rule, every flavor held to the scalar definition.

Scalar ``triplets.iri`` is the readable rule. Each table below is the contract;
the pandas (object + arrow strings), polars and duckdb flavors are run over the
same rows through one adapter each. The cython parser is checked on a parse
fixture; the qlever C++ ingest in ``test_sparql_qlever_ingest.py``.
"""
import io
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


# ── ID prefix: a class's absolute rdf:about namespace ──────────────────────────

ABOUT = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about"
SKOS = "http://www.w3.org/2004/02/skos/core#"
EXAMPLE = "http://example.org/"
OTHER = "http://other.example/"
ID_PREFIX_MAP = {
    "Concept": {"type": "Class", "namespace": SKOS, "attrib": {"attribute": ABOUT, "value_prefix": EXAMPLE}},
    "ConceptScheme": {"type": "Class", "namespace": SKOS, "attrib": {"attribute": ABOUT, "value_prefix": EXAMPLE}},
    "inScheme": {"type": "Association", "namespace": SKOS, "attrib": {"attribute": RESOURCE, "value_prefix": EXAMPLE}},
    "Breaker": {"type": "Class", "namespace": CIM16, "attrib": {"attribute": ABOUT, "value_prefix": "urn:uuid:"}},  # ID form
}
BUNDLED_SCHEMAS = pytest.mark.parametrize(
    "path", sorted((Path(triplets.__file__).parent / "export_schema").glob("*.json")), ids=lambda path: path.stem)


def test_class_id_prefixes_absolute_class_prefixes_only():
    """An absolute rdf:about prefix of a Class; the CIM XML ID forms are left out."""
    assert iri.class_id_prefixes(ID_PREFIX_MAP) == {"Concept": EXAMPLE, "ConceptScheme": EXAMPLE}
    assert iri.class_id_prefixes(None) == {}


@BUNDLED_SCHEMAS
def test_bundled_schemas_have_no_class_id_prefix(path):
    """No bundled schema has a class ID prefix or an absolute reference value_prefix, so the
    readers build no IRI maps for them."""
    rdf_map = iri.load_rdf_map(str(path))
    assert iri.class_id_prefixes(rdf_map) == {}
    assert iri._reference_value_prefixes(rdf_map) == {}


# (ID, ID prefix, ID IRI)
ID_PREFIX_CASES = [
    ("Scheme", EXAMPLE, EXAMPLE + "Scheme"),
    ("Scheme/a b", EXAMPLE, EXAMPLE + "Scheme/a%20b"),
    ("urn:uuid:x", EXAMPLE, "urn:uuid:x"),                   # absolute: as is
    ("http://other.org/x", EXAMPLE, "http://other.org/x"),
    ("x", "urn:uuid:", "urn:uuid:x"),
]

IRI_TO_ID = {EXAMPLE + "Scheme/a": "Scheme/a", EXAMPLE: ""}
# (IRI, ID): exact lookup in IRI_TO_ID, else local_id
MAPPED_ID_CASES = [
    (EXAMPLE + "Scheme/a", "Scheme/a"),
    (EXAMPLE, ""),                                            # an empty ID the export prefixed
    (EXAMPLE + "Scheme/b", EXAMPLE + "Scheme/b"),             # under the prefix, not prefixed by the export
    ("urn:uuid:x", "x"),
    (None, None),
]


@pytest.mark.parametrize("text,prefix,expected", ID_PREFIX_CASES)
def test_scalar_absolute_id_prefix(text, prefix, expected):
    assert iri.absolute_id(text, prefix) == expected


@pytest.mark.parametrize("flavor", ["pandas-object", "pandas-arrow", "polars"])
def test_flavor_absolute_id_prefix_matches_scalar(flavor):
    texts, prefixes, expected = map(list, zip(*ID_PREFIX_CASES))
    if flavor == "polars":
        polars = pytest.importorskip("polars")
        from triplets.iri import iri_polars
        frame = polars.DataFrame({"x": texts, "p": prefixes})
        assert frame.select(iri_polars.absolute_id("x", polars.col("p")).alias("y"))["y"].to_list() == expected
    else:
        dtype = object if flavor == "pandas-object" else pandas.ArrowDtype(pytest.importorskip("pyarrow").string())
        got = iri_pandas.absolute_id(pandas.Series(texts, dtype=dtype), pandas.Series(prefixes, dtype=object))
        assert got.tolist() == expected


@pytest.mark.parametrize("text,expected", MAPPED_ID_CASES)
def test_scalar_mapped_local_id(text, expected):
    assert iri._mapped_local_id(text, IRI_TO_ID) == expected


@pytest.mark.parametrize("flavor", ["pandas-object", "pandas-arrow"])
def test_flavor_mapped_local_id_matches_scalar(flavor):
    dtype = object if flavor == "pandas-object" else pandas.ArrowDtype(pytest.importorskip("pyarrow").string())
    texts, expected = map(list, zip(*MAPPED_ID_CASES))
    assert [_norm(value) for value in iri_pandas._mapped_local_id(pandas.Series(texts, dtype=dtype), IRI_TO_ID).tolist()] == expected


def triplets_frame(rows):
    return pandas.DataFrame(rows, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])


def id_prefix_frame(absolute=False):
    """A scheme, a concept in it, and a concept "in" another concept (an sh:class violation);
    *absolute*: the IDs and references as the absolute IRIs a parsed file holds."""
    as_id = (lambda text: EXAMPLE + text) if absolute else (lambda text: text)
    return triplets_frame([(as_id("Scheme"), "Type", "ConceptScheme", "i1"), (as_id("Scheme/a"), "Type", "Concept", "i1"),
                           (as_id("Scheme/a"), "inScheme", as_id("Scheme"), "i1"),
                           (as_id("Scheme/b"), "Type", "Concept", "i1"),
                           (as_id("Scheme/b"), "inScheme", as_id("Scheme/a"), "i1")])


RELATED_MAP = {**ID_PREFIX_MAP, "related": {"type": "Association", "namespace": SKOS}}


def related_frame():
    """id_prefix_frame with a reference of an Association without value_prefix (``related``) to
    an object of a prefixed class, and a canonical UUID under a KEY the schema lacks
    (``seeAlso``) naming another."""
    return pandas.concat([id_prefix_frame(), triplets_frame(
        [("Scheme/b", "related", "Scheme/a", "i1"), (UUID, "Type", "Concept", "i1"), ("Scheme/a", "seeAlso", UUID, "i1")])],
        ignore_index=True)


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
def test_iri_maps_exact_inverse_from_the_data(flavor):
    """The IRIs the export prefixed, each to its bare ID or VALUE, from data of any flavor: the ID
    IRIs, and the reference VALUEs under the entries of their KEY; an ID or reference that is
    absolute in the data is in neither map."""
    from triplets.export import _iri_maps
    relation = '"data"' if flavor == "duckdb" else None
    assert _iri_maps(as_flavor(id_prefix_frame(), flavor), ID_PREFIX_MAP, relation) == (
        {EXAMPLE + name: name for name in ("Scheme", "Scheme/a", "Scheme/b")},
        {"inScheme": {EXAMPLE + name: name for name in ("Scheme", "Scheme/a")}})
    assert _iri_maps(as_flavor(id_prefix_frame(absolute=True), flavor), ID_PREFIX_MAP, relation) == ({}, {})


@BUNDLED_SCHEMAS
def test_iri_maps_read_no_data_without_a_prefix(path):
    """A schema without an ID prefix or a reference value_prefix gives no maps, without reading
    the data (None here)."""
    from triplets.export import _iri_maps
    assert _iri_maps(None, str(path)) == ({}, {})


# ID a/b of a class under EXAMPLE and ID b of a class under EXAMPLE + "a/" spell one IRI; so does
# the reference VALUE b of the KEY part under EXAMPLE + "a/"
ONE_IRI_MAP = {**ID_PREFIX_MAP,
               "Part": {"type": "Class", "namespace": SKOS, "attrib": {"attribute": ABOUT, "value_prefix": EXAMPLE + "a/"}},
               "part": {"type": "Association", "namespace": SKOS,
                        "attrib": {"attribute": RESOURCE, "value_prefix": EXAMPLE + "a/"}}}


@pytest.mark.parametrize("flavor", ["pandas", "polars"])
def test_iri_maps_one_iri_of_several_ids_or_values(flavor):
    """Distinct IDs that concatenate to one IRI read back as the smallest, in either row order;
    an ID and a reference VALUE that spell one IRI each read back as itself, from its own map."""
    from triplets.export import _iri_maps
    rows = [("x", "part", "b", "i1"), ("b", "Type", "Part", "i1"), ("a/b", "Type", "Concept", "i1")]
    for ordered in (rows, rows[::-1]):
        assert _iri_maps(as_flavor(triplets_frame(ordered), flavor), ONE_IRI_MAP) == (
            {EXAMPLE + "a/b": "a/b"}, {"part": {EXAMPLE + "a/b": "b"}})


# Associations naming a prefixed object: without a value_prefix, with a CIM XML ID form, with an
# absolute one (EXAMPLE, the class's ID prefix)
REFERENCE_FORMS_MAP = {**ID_PREFIX_MAP,
                       "related": {"type": "Association", "namespace": SKOS, "attrib": {"attribute": RESOURCE}},
                       "broader": {"type": "Association", "namespace": SKOS,
                                   "attrib": {"attribute": RESOURCE, "value_prefix": "#_"}},
                       "narrower": {"type": "Association", "namespace": SKOS,
                                    "attrib": {"attribute": RESOURCE, "value_prefix": "urn:uuid:"}}}


def _without_id_forms(graph):
    """*graph*'s triples with a CIM XML ID form (``#_X``) as the ``urn:uuid:X`` it stands for."""
    rdflib = pytest.importorskip("rdflib")
    return {tuple(rdflib.URIRef("urn:uuid:" + iri.local_id(str(term))) if str(term).startswith(("#_", "_")) else term
                  for term in triple) for triple in graph}


@ID_FORMS
@pytest.mark.parametrize("engine", ["pandas", "polars"])
def test_nquads_id_prefix_matches_cimxml(engine, absolute):
    """The ID IRI of an object of a prefixed class is its rdf:about IRI: N-Quads states the
    triples the CIM XML export states — a reference in the class's ID prefix joins it, every
    referenced object has a type, a reference in an ID form (``#_``, ``urn:uuid:``) is
    ``urn:uuid:<ID>``, which CIM XML's ``#_<ID>`` stands for (compared without the ID forms).
    N-Quads writes a reference without a value_prefix as ``urn:uuid:<ID>`` too; CIM XML writes
    no reference for it, so that KEY is left out of the comparison. An absolute ID is written
    as it is, by both."""
    rdflib = pytest.importorskip("rdflib")
    pytest.importorskip(engine)
    as_id = (lambda text: EXAMPLE + text) if absolute else (lambda text: text)
    frame = pandas.concat([id_prefix_frame(absolute), triplets_frame(
        [(as_id("Scheme/b"), key, "Scheme", "i1") for key in ("related", "broader", "narrower")])], ignore_index=True)
    buffer = triplets.export.export_to_nquads(frame, rdf_map=REFERENCE_FORMS_MAP, engine=engine, export_to_memory=True)
    lines = buffer.getvalue().decode().splitlines()
    assert (f"<{EXAMPLE}Scheme/a> <{SKOS}inScheme> <{EXAMPLE}Scheme> <urn:uuid:i1> .") in lines
    assert (f"<{EXAMPLE}Scheme> <{RDF_TYPE}> <{SKOS}ConceptScheme> <urn:uuid:i1> .") in lines   # graph: urn:uuid:
    for key in ("related", "broader", "narrower"):
        assert (f"<{EXAMPLE}Scheme/b> <{SKOS}{key}> <urn:uuid:Scheme> <urn:uuid:i1> .") in lines
    dataset = rdflib.Dataset()
    dataset.parse(data=buffer.getvalue(), format="nquads")
    from_nquads = {(s, p, o) for s, p, o, _ in dataset.quads() if p != rdflib.URIRef(SKOS + "related")}
    xml = frame.export_to_cimxml(rdf_map=REFERENCE_FORMS_MAP, export_type="xml_per_instance", export_to_memory=True)[0]
    assert from_nquads == _without_id_forms(rdflib.Graph().parse(data=xml.getvalue(), format="xml"))
    references = {o for _, p, o in from_nquads if p == rdflib.URIRef(SKOS + "inScheme")}
    assert references and references <= {s for s, p, _ in from_nquads if p == rdflib.RDF.type}


def test_nquads_id_prefix_streams_across_batches(tmp_path):
    """A streamed export takes each row's ID prefix from its ID_PREFIX column, so an ID whose
    Type row is in another batch is prefixed; a reader without it raises before the target
    file is opened, which keeps its content."""
    pyarrow = pytest.importorskip("pyarrow")
    polars = pytest.importorskip("polars")
    from triplets.export.nquads_polars import _id_prefixes
    frame = related_frame()
    whole = triplets.export.export_to_nquads(frame, rdf_map=RELATED_MAP, engine="polars", export_to_memory=True)
    rows = polars.from_pandas(frame.iloc[::-1])                                       # attribute rows before Type rows
    prefixed = rows.join(_id_prefixes(rows, iri.class_id_prefixes(RELATED_MAP)).collect(), on="ID", how="left")

    def reader(table):
        return pyarrow.RecordBatchReader.from_batches(table.schema, table.to_batches(max_chunksize=1))
    streamed = triplets.export.export_to_nquads(reader(prefixed.to_arrow()), rdf_map=RELATED_MAP, export_to_memory=True)
    assert sorted(streamed.getvalue().splitlines()) == sorted(whole.getvalue().splitlines())
    existing = tmp_path / "existing.nq"
    existing.write_text("<urn:uuid:x> <urn:p> <urn:uuid:y> .\n")
    with pytest.raises(ValueError, match="ID_PREFIX"):
        triplets.export.export_to_nquads(reader(rows.to_arrow()), path=existing, rdf_map=RELATED_MAP)
    assert existing.read_text() == "<urn:uuid:x> <urn:p> <urn:uuid:y> .\n"


def test_duckdb_nquads_id_prefix_streams():
    """The DuckDB connection streams with the ID prefix of each row's ID joined in its query."""
    duckdb = pytest.importorskip("duckdb")
    pytest.importorskip("polars")
    frame = related_frame()
    con = duckdb.connect()
    con.register("_src", frame.iloc[::-1])
    con.execute("CREATE TABLE triplets AS SELECT * FROM _src")
    streamed = con.export_to_nquads(None, RELATED_MAP, export_to_memory=True).getvalue()   # rdf_map positional
    whole = triplets.export.export_to_nquads(frame, rdf_map=RELATED_MAP, export_to_memory=True).getvalue()
    assert sorted(streamed.splitlines()) == sorted(whole.splitlines())


def test_polars_lazyframe_nquads_id_prefix():
    polars = pytest.importorskip("polars")
    frame = related_frame()
    lazy = triplets.export.export_to_nquads(polars.from_pandas(frame).lazy(), rdf_map=RELATED_MAP, engine="polars",
                                            export_to_memory=True)
    whole = triplets.export.export_to_nquads(frame, rdf_map=RELATED_MAP, engine="pandas", export_to_memory=True)
    assert sorted(lazy.getvalue().splitlines()) == sorted(whole.getvalue().splitlines())


@pytest.mark.parametrize("engine", ["pandas", "polars", "polars-lazy", "duckdb"])
def test_nquads_reference_without_value_prefix_is_urn_uuid(engine):
    """A reference of an Association without value_prefix, and a canonical UUID VALUE of a KEY
    the schema lacks, is ``urn:uuid:<VALUE>`` also when it names an ID of a prefixed class; one
    with its own absolute value_prefix is written in it — every exporter alike."""
    frame = related_frame()
    if engine == "duckdb":
        pytest.importorskip("polars")
        lines = as_flavor(frame, "duckdb").export_to_nquads(rdf_map=RELATED_MAP, export_to_memory=True,
                                                            table_name="data").getvalue()
    else:
        lines = triplets.export.export_to_nquads(as_flavor(frame, engine), rdf_map=RELATED_MAP,
                                                 engine=engine.split("-")[0], export_to_memory=True).getvalue()
    lines = lines.decode().splitlines()
    assert f"<{EXAMPLE}Scheme/b> <{SKOS}related> <urn:uuid:Scheme/a> <urn:uuid:i1> ." in lines
    assert f"<{EXAMPLE}Scheme/a> <{SKOS}inScheme> <{EXAMPLE}Scheme> <urn:uuid:i1> ." in lines
    assert f"<{EXAMPLE}Scheme/a> <{TRIPLETS_NS}seeAlso> <urn:uuid:{UUID}> <urn:uuid:i1> ." in lines


@pytest.mark.parametrize("engine", ["pandas", "polars", "duckdb"])
def test_urn_uuid_reference_to_a_prefixed_id_is_another_node_in_rdf(engine):
    """The documented limit: a reference written ``urn:uuid:<ID>`` to an ID with an ID prefix is
    a node apart from that ID for SPARQL and pyshacl — it joins no type — while the pandas,
    polars and duckdb engines join it by ID, and a CONSTRUCT reads it back as the VALUE."""
    rdflib = pytest.importorskip("rdflib")
    pytest.importorskip("pyshacl")
    pytest.importorskip(engine)
    frame = related_frame()
    for sparql_engine in ("rdflib", "oxigraph", "qlever"):
        try:
            triplets.sparql.get_engine(sparql_engine)
        except ImportError:
            continue
        joined = triplets.sparql.query(frame, f"SELECT ?o WHERE {{ ?s <{SKOS}related> ?o . ?o a <{SKOS}Concept> }}",
                                       rdf_map=RELATED_MAP, engine=sparql_engine, return_type="pandas")
        assert len(joined) == 0, sparql_engine
        constructed = triplets.sparql.query(frame, f"CONSTRUCT {{ ?s <{SKOS}related> ?o }} WHERE {{ ?s <{SKOS}related> ?o }}",
                                            rdf_map=RELATED_MAP, engine=sparql_engine, return_type="pandas")
        assert triplet_rows(constructed) == [("Scheme/b", "related", "Scheme/a")], sparql_engine
    shapes = rdflib.Graph().parse(data=f"""@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix skos: <{SKOS}> .
        <http://shapes.example/Related> a sh:NodeShape ; sh:targetSubjectsOf skos:related ;
            sh:property [ sh:path skos:related ; sh:class skos:Concept ] .""", format="turtle")
    assert found(triplets.validation.shacl.validate(frame, shapes, rdf_map=RELATED_MAP, engine="pyshacl")) == [
        ("Scheme/b", "Scheme/a", "sh:class")]
    data = pytest.importorskip("polars").from_pandas(frame) if engine == "polars" else frame
    assert found(triplets.validation.shacl.validate(data, shapes, rdf_map=RELATED_MAP, engine=engine)) == []


MULTI_TYPE_MAP = {**ID_PREFIX_MAP,
                  "Other": {"type": "Class", "namespace": SKOS, "attrib": {"attribute": ABOUT, "value_prefix": OTHER}}}
# x: Type Other (prefix OTHER), then Concept (EXAMPLE, the smaller); y: Breaker (urn:uuid:, no ID prefix), then Concept
MULTI_TYPE_ROWS = [("x", "Type", "Other", "i1"), ("x", "Type", "Concept", "i2"),
                   ("y", "Type", "Breaker", "i1"), ("y", "Type", "Concept", "i2")]


def _id_iris_pandas(frame):
    buffer = triplets.export.export_to_nquads(frame, rdf_map=MULTI_TYPE_MAP, engine="pandas", export_to_memory=True)
    return {line.split()[0][1:-1] for line in buffer.getvalue().decode().splitlines()}


def _id_iris_polars(frame):
    pytest.importorskip("polars")
    buffer = triplets.export.export_to_nquads(frame, rdf_map=MULTI_TYPE_MAP, engine="polars", export_to_memory=True)
    return {line.split()[0][1:-1] for line in buffer.getvalue().decode().splitlines()}


def _id_iris_duckdb(frame):
    duckdb = pytest.importorskip("duckdb")
    pytest.importorskip("polars")
    con = duckdb.connect()
    con.register("_src", frame)
    con.execute("CREATE TABLE triplets AS SELECT * FROM _src")
    return {line.split()[0][1:-1] for line in con.export_to_nquads(rdf_map=MULTI_TYPE_MAP, export_to_memory=True)
            .getvalue().decode().splitlines()}


def _id_iris_qlever(frame):
    pyarrow = pytest.importorskip("pyarrow")
    pytest.importorskip("triplets.sparql._qlever", reason="qlever extension not built")
    from triplets.sparql import sparql_qlever
    table = sparql_qlever._prefixed_ids(pyarrow.Table.from_pandas(frame, preserve_index=False), MULTI_TYPE_MAP)
    return set(table["ID"].to_pylist())


def _id_iris_maps(frame):
    from triplets.export import _iri_maps
    return set(_iri_maps(frame, MULTI_TYPE_MAP)[0])


@pytest.mark.parametrize("id_iris", [_id_iris_pandas, _id_iris_polars, _id_iris_duckdb, _id_iris_qlever, _id_iris_maps],
                         ids=lambda function: function.__name__[len("_id_iris_"):])
@pytest.mark.parametrize("reverse", [False, True], ids=["in-order", "reversed"])
def test_id_prefix_smallest_of_the_type_rows(id_iris, reverse):
    """An ID with several Type rows takes the smallest ID prefix (text order) of the classes they
    name, in every instance and whatever the row order; a class without one (Breaker) does not
    count."""
    frame = triplets_frame(MULTI_TYPE_ROWS[::-1] if reverse else MULTI_TYPE_ROWS)
    assert id_iris(frame) == {EXAMPLE + "x", EXAMPLE + "y"}


def test_read_nquads_id_prefix_as_cimxml_parse():
    """read_nquads reads without a schema: the absolute IRIs come back whole, ID and reference
    alike, so they still join — the rows the CIM XML parsers give for the CIM XML export, with
    local_resources True or False."""
    frame = id_prefix_frame()
    nquads = pandas.read_nquads(frame.export_to_nquads(rdf_map=ID_PREFIX_MAP, export_to_memory=True))
    assert triplet_rows(nquads) == triplet_rows(id_prefix_frame(absolute=True))
    xml = frame.export_to_cimxml(rdf_map=ID_PREFIX_MAP, export_type="xml_per_instance", export_to_memory=True)[0]
    for local_resources in (True, False):
        xml.seek(0)
        parsed = triplets.parse(xml, local_resources=local_resources, engine="python_lxml_pandas")
        parsed = parsed[parsed["ID"].str.startswith(EXAMPLE)]
        assert triplet_rows(parsed) == triplet_rows(nquads)


ID_PREFIX_SHAPES = f"""@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix skos: <{SKOS}> .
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
def test_pyshacl_id_prefix_matches_engines(engine, absolute):
    """pyshacl reads the N-Quads graph: the reference to the scheme has its type (no false
    sh:class violation), and focus nodes and values come back as the data holds them — the
    bare IDs the export prefixed, an absolute ID whole — as the vectorized engines report.
    The engines read a shape's IRI (sh:targetNode, an sh:in / sh:hasValue member, on a path
    and on the focus node) as the ID or VALUE the data holds, as pyshacl matches it."""
    rdflib = pytest.importorskip("rdflib")
    pytest.importorskip("pyshacl")
    pytest.importorskip(engine)
    shapes = rdflib.Graph().parse(data=ID_PREFIX_SHAPES, format="turtle")
    frame = id_prefix_frame(absolute)
    as_id = (lambda text: EXAMPLE + text) if absolute else (lambda text: text)
    reference = triplets.validation.shacl.validate(frame, shapes, rdf_map=ID_PREFIX_MAP, engine="pyshacl")
    assert found(reference) == sorted([(as_id("Scheme/b"), as_id("Scheme/a"), "sh:in"), (as_id("Scheme/b"), as_id("Scheme/a"), "sh:class"),
                                       (as_id("Scheme/b"), "", "sh:hasValue"), (as_id("Scheme/a"), "", "sh:maxCount"),
                                       (as_id("Scheme/b"), "", "sh:in"), (as_id("Scheme/a"), "", "sh:hasValue")])
    data = pytest.importorskip("polars").from_pandas(frame) if engine == "polars" else frame
    assert found(triplets.validation.shacl.validate(data, shapes, rdf_map=ID_PREFIX_MAP, engine=engine)) == found(reference)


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


OTHER_MAP = {**ID_PREFIX_MAP, "related": {"type": "Association", "namespace": SKOS,
                                          "attrib": {"attribute": RESOURCE, "value_prefix": OTHER}}}


def other_frame():
    """id_prefix_frame with references in their own value_prefix OTHER, apart from the ID IRI
    EXAMPLE + ID of the same bare ID."""
    return pandas.concat([id_prefix_frame(), triplets_frame([("Scheme/a", "related", "Scheme/b", "i1"),
                                                             ("Scheme/b", "related", "Scheme/a", "i1")])],
                         ignore_index=True)


@pytest.mark.parametrize("engine", ["pandas", "polars", "duckdb"])
def test_sparql_target_reference_iri_is_not_the_id(engine):
    """A SPARQL target projecting reference IRIs in another value_prefix names focus nodes without
    properties: the focus nodes are those IRIs whole, not the same bare IDs —
    on the engines as in pyshacl."""
    shacl_parity(engine, other_frame(), f"""
        <http://shapes.example/T> a sh:NodeShape ;
            sh:target [ a sh:SPARQLTarget ; sh:prefixes <http://shapes.example/p> ;
                        sh:select "SELECT ?this WHERE {{ ?s skos:related ?this }}" ] ;
            sh:property [ sh:path skos:related ; sh:minCount 1 ] .
        <http://shapes.example/p> sh:declare [ sh:prefix "skos" ; sh:namespace "{SKOS}" ] .""",
                 OTHER_MAP, [(OTHER + "Scheme/a", "", "sh:minCount"), (OTHER + "Scheme/b", "", "sh:minCount")])


@pytest.mark.parametrize("engine", ["rdflib", "oxigraph", "qlever"])
def test_sparql_construct_reads_reference_iris_under_their_key_only(engine):
    """A reference IRI in a KEY's own value_prefix reads back as the VALUE under that KEY only:
    as a CONSTRUCT subject, or the object of another KEY, it stays whole — on every SPARQL
    engine."""
    try:
        triplets.sparql.get_engine(engine)
    except ImportError as error:
        pytest.skip(str(error))
    result = triplets.sparql.query(other_frame(), f"CONSTRUCT {{ ?o <{SKOS}note> \"x\" . ?s <{SKOS}note> ?o . "
                                                  f"?s <{SKOS}related> ?o }} WHERE {{ ?s <{SKOS}related> ?o }}",
                                   rdf_map=OTHER_MAP, engine=engine, return_type="pandas")
    assert triplet_rows(result) == sorted([(OTHER + "Scheme/a", "note", "x"), (OTHER + "Scheme/b", "note", "x"),
                                           ("Scheme/a", "note", OTHER + "Scheme/b"),
                                           ("Scheme/b", "note", OTHER + "Scheme/a"),
                                           ("Scheme/a", "related", "Scheme/b"), ("Scheme/b", "related", "Scheme/a")])


@pytest.mark.parametrize("engine", ["pandas", "polars", "duckdb"])
def test_shape_iri_under_a_reference_prefix_is_not_the_id(engine):
    """A reference KEY with its own value_prefix writes OTHER + VALUE, apart from the ID IRI
    EXAMPLE + ID: a shape's OTHER IRI names no ID, for sh:in and sh:hasValue on
    the focus node and for sh:targetNode, whose focus is reported as that IRI whole — on the
    engines as in pyshacl."""
    shacl_parity(engine, other_frame(), f"""
        <http://shapes.example/In> a sh:NodeShape ; sh:targetClass skos:Concept ; sh:in ( <{OTHER}Scheme/b> ) .
        <http://shapes.example/Has> a sh:NodeShape ; sh:targetClass skos:Concept ; sh:hasValue <{OTHER}Scheme/b> .
        <http://shapes.example/Node> a sh:NodeShape ; sh:targetNode <{OTHER}Scheme/b> ;
            sh:property [ sh:path skos:related ; sh:minCount 1 ] .""", OTHER_MAP,
                 [("Scheme/a", "", "sh:hasValue"), ("Scheme/a", "", "sh:in"), ("Scheme/b", "", "sh:hasValue"),
                  ("Scheme/b", "", "sh:in"), (OTHER + "Scheme/b", "", "sh:minCount")])


# two reference KEYs in two value_prefixes (other: OTHER, inScheme: EXAMPLE) and one without
# (related), holding OTHER + X absolute: the IRI that other's bare X is written as
CROSS_KEY_MAP = {**OTHER_MAP, "other": OTHER_MAP["related"], "related": RELATED_MAP["related"]}
CROSS_KEY_ROWS = [("a", "Type", "Concept", "i1"), ("a", "other", "X", "i1"), ("a", "inScheme", "S", "i1"),
                  ("S", "Type", "ConceptScheme", "i1"), ("b", "Type", "Concept", "i1"), ("b", "related", OTHER + "X", "i1")]


@pytest.mark.parametrize("engine", ["pandas", "polars", "duckdb"])
def test_reference_iri_reads_back_under_its_own_key(engine):
    """A reference entry of the IRI maps reads back a VALUE only under its own KEY: OTHER + X is
    X under other, and stays whole under related (absolute in the data) — in a CONSTRUCT, a
    pyshacl report and a shape's members on the engines alike."""
    frame = triplets_frame(CROSS_KEY_ROWS)
    for sparql_engine in ("rdflib", "oxigraph", "qlever"):
        try:
            triplets.sparql.get_engine(sparql_engine)
        except ImportError:
            continue
        constructed = triplets.sparql.query(frame, "CONSTRUCT { ?s ?p ?o } WHERE { ?s ?p ?o }", rdf_map=CROSS_KEY_MAP,
                                            engine=sparql_engine, return_type="pandas")
        assert triplet_rows(constructed) == triplet_rows(frame)
    shacl_parity(engine, frame, f"""
        <http://shapes.example/Other> a sh:NodeShape ; sh:targetSubjectsOf skos:other ;
            sh:property [ sh:path skos:other ; sh:in ( <{OTHER}Y> ) ] ;
            sh:property [ sh:path skos:other ; sh:hasValue <{OTHER}X> ] .
        <http://shapes.example/Related> a sh:NodeShape ; sh:targetSubjectsOf skos:related ;
            sh:property [ sh:path skos:related ; sh:class skos:Concept ] ;
            sh:property [ sh:path skos:related ; sh:in ( <{OTHER}Y> ) ] ;
            sh:property [ sh:path skos:related ; sh:hasValue <{OTHER}X> ] .
        <http://shapes.example/Objects> a sh:NodeShape ; sh:targetObjectsOf skos:inScheme ; sh:in ( <{EXAMPLE}S> ) .""",
                 CROSS_KEY_MAP, [("a", "X", "sh:in"), ("b", OTHER + "X", "sh:class"), ("b", OTHER + "X", "sh:in")])


@pytest.mark.parametrize("engine", ["pyshacl", "pandas", "polars", "duckdb"])
def test_literal_focus_is_not_read_as_an_id(engine):
    """A literal focus node whose text is an ID IRI the export prefixed stays that text."""
    rdflib = pytest.importorskip("rdflib")
    pytest.importorskip("pyshacl" if engine == "pyshacl" else engine)
    frame = triplets_frame([("a", "Type", "Concept", "i1"), ("a", "prefLabel", EXAMPLE + "a", "i1")])
    shapes = rdflib.Graph().parse(data=f"""@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix skos: <{SKOS}> .
        <http://shapes.example/Label> a sh:NodeShape ; sh:targetObjectsOf skos:prefLabel ; sh:maxLength 5 .""",
                                  format="turtle")
    rdf_map = {**ID_PREFIX_MAP, "prefLabel": {"type": "Attribute", "namespace": SKOS}}
    data = pytest.importorskip("polars").from_pandas(frame) if engine == "polars" else frame
    violations = triplets.validation.shacl.validate(data, shapes, rdf_map=rdf_map, engine=engine)
    assert violations[["ID", "ID_KIND", "VIOLATION_TYPE"]].values.tolist() == [[EXAMPLE + "a", "literal", "sh:maxLength"]]


@DATA_FLAVORS
def test_report_graph_id_prefix_terms_as_nquads(flavor):
    """The SHACL report writes a focus node, a reference VALUE — in its KEY's value_prefix, else
    ``urn:uuid:`` — and an inverse path's ID VALUE as the IRIs export_to_nquads writes: the
    class ID prefix comes from the Type rows of the validated data, of any flavor (a DuckDB
    table by table_name). Without the data a focus node is urn:uuid:; the public reader keeps a
    prefixed IRI whole."""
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
                     (SKOS + "related", EXAMPLE + "Scheme/b", "urn:uuid:Scheme/a"),
                     ("inverse", EXAMPLE + "Scheme", EXAMPLE + "Scheme/a")}
    written = rdflib.Dataset()
    written.parse(data=frame.export_to_nquads(rdf_map=RELATED_MAP, export_to_memory=True).getvalue(), format="nquads")
    assert {rdflib.URIRef(term) for *_, focus, value in terms for term in (focus, value)} <= {
        term for quad in written.quads() for term in quad[:3]}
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
def test_sparql_shapes_id_prefix_match_pyshacl(engine, sparql_engine, absolute):
    """sh:sparql binds each focus node as the ID IRI the loaded graph holds, and a SPARQL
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
        frame = id_prefix_frame(absolute)
        as_id = (lambda text: EXAMPLE + text) if absolute else (lambda text: text)
        reference = triplets.validation.shacl.validate(frame, shapes, rdf_map=ID_PREFIX_MAP, engine="pyshacl")
        assert found(reference) == [(as_id("Scheme/a"), "", "sh:maxCount"), (as_id("Scheme/b"), "", "sh:maxCount"),
                                    (as_id("Scheme/b"), as_id("Scheme/a"), "sh:sparql")]
        data = pytest.importorskip("polars").from_pandas(frame) if engine == "polars" else frame
        assert found(triplets.validation.shacl.validate(data, shapes, rdf_map=ID_PREFIX_MAP, engine=engine)) == found(reference)
    finally:
        triplets.set_engine(sparql=None)


@ID_FORMS
@pytest.mark.parametrize("engine", ["rdflib", "oxigraph", "qlever"])
def test_sparql_select_id_prefix_same_id_iris(engine, absolute):
    """Every SPARQL engine loads the ID IRIs the N-Quads export writes, so a reference
    joins its object and a query names it by its IRI, whichever form the data holds."""
    try:
        triplets.sparql.get_engine(engine)
    except ImportError as error:
        pytest.skip(str(error))
    result = triplets.sparql.query(id_prefix_frame(absolute), f"SELECT ?s WHERE {{ ?s <{SKOS}inScheme> <{EXAMPLE}Scheme> . "
                                   f"<{EXAMPLE}Scheme> a <{SKOS}ConceptScheme> }}", rdf_map=ID_PREFIX_MAP, engine=engine,
                                   return_type="pandas")
    assert result.values.tolist() == [[EXAMPLE + "Scheme/a"]]


@ID_FORMS
@pytest.mark.parametrize("engine", ["rdflib", "oxigraph", "qlever"])
def test_sparql_construct_id_prefix_gives_the_data_ids(engine, absolute):
    """A CONSTRUCT over the loaded graph gives back the frame: the IRIs the export prefixed are
    the bare IDs, an absolute ID stays whole, on every SPARQL engine."""
    try:
        triplets.sparql.get_engine(engine)
    except ImportError as error:
        pytest.skip(str(error))
    frame = id_prefix_frame(absolute)
    result = triplets.sparql.query(frame, "CONSTRUCT { ?s ?p ?o } WHERE { ?s ?p ?o }", rdf_map=ID_PREFIX_MAP,
                                   engine=engine, return_type="pandas")
    assert triplet_rows(result) == triplet_rows(frame)


def test_iri_maps_cached_per_engine_state_key(monkeypatch):
    """The maps of a SPARQL engine's loaded data are built on the first read-back under its cache
    key, reused by the next query on that key, and dropped by clear_caches."""
    from triplets import export
    built = []
    iri_maps = export._iri_maps
    monkeypatch.setattr(export, "_iri_maps", lambda *args: built.append(1) or iri_maps(*args))
    triplets.clear_caches()
    frame = id_prefix_frame()
    query = "CONSTRUCT { ?s ?p ?o } WHERE { ?s ?p ?o }"
    for _ in range(2):
        triplets.sparql.query(frame, query, rdf_map=ID_PREFIX_MAP, engine="rdflib", return_type="pandas")
    assert len(built) == 1 and len(export._IRI_MAPS) == 1
    triplets.clear_caches()
    assert len(export._IRI_MAPS) == 0
    triplets.sparql.query(frame, query, rdf_map=ID_PREFIX_MAP, engine="rdflib", return_type="pandas")
    assert len(built) == 2


SPARQL_TARGET_NODE_SHAPES = SPARQL_SHAPES + f"""
<http://shapes.example/Node> a sh:NodeShape ; sh:targetNode <{EXAMPLE}Scheme/a> ;
    sh:property [ sh:path skos:inScheme ; sh:in ( <{EXAMPLE}Scheme> ) ] ."""


@pytest.mark.parametrize("engine", ["pandas", "polars", "duckdb", "pyshacl"])
def test_iri_maps_built_once_per_validate(engine, monkeypatch):
    """One validate builds the maps once: the polars and duckdb engines hand theirs to the pandas
    fallback and SPARQL targets, the lexical sh:datatype supplement of pyshacl builds none."""
    rdflib = pytest.importorskip("rdflib")
    pytest.importorskip("pyshacl" if engine == "pyshacl" else engine)
    from triplets import export
    from triplets.validation import shacl_duckdb, shacl_pandas, shacl_polars
    built = []
    iri_maps = export._iri_maps
    counting = lambda *args: built.append(1) or iri_maps(*args)   # noqa: E731
    for module in (export, shacl_pandas, shacl_polars, shacl_duckdb):
        monkeypatch.setattr(module, "_iri_maps", counting)
    triplets.clear_caches()
    shapes = rdflib.Graph().parse(data=SPARQL_TARGET_NODE_SHAPES, format="turtle")
    frame = id_prefix_frame()
    data = pytest.importorskip("polars").from_pandas(frame) if engine == "polars" else frame
    triplets.validation.shacl.validate(data, shapes, rdf_map=ID_PREFIX_MAP, engine=engine)
    assert len(built) == 1


# ── null and empty IDs and VALUEs, percent-encoded sh:targetNode ─────────────

CONSTRUCT_ALL = "CONSTRUCT { ?s ?p ?o } WHERE { ?s ?p ?o }"
VALIDATE_AND_SPARQL_ENGINES = ["pandas", "polars", "duckdb", "rdflib", "oxigraph", "qlever"]


def construct(frame, engine, rdf_map):
    """*frame* read back by a CONSTRUCT of every triple on the SPARQL *engine*."""
    try:
        triplets.sparql.get_engine(engine)
    except ImportError as error:
        pytest.skip(str(error))
    return triplets.sparql.query(frame, CONSTRUCT_ALL, rdf_map=rdf_map, engine=engine, return_type="pandas")


@pytest.mark.parametrize("engine", [engine for engine in VALIDATE_AND_SPARQL_ENGINES if engine != "qlever"])
def test_null_id_of_a_prefixed_class_has_no_id_prefix(engine):
    """A ``Type`` row naming a class with an ID prefix whose ID is null builds no ID IRI: validate
    reports the other IDs as pyshacl does, a CONSTRUCT gives back the other rows. (The qlever
    ingest refuses a null ID.)"""
    frame = pandas.concat([id_prefix_frame(), triplets_frame([(None, "Type", "Concept", "i1")])], ignore_index=True)
    if engine in ("rdflib", "oxigraph"):
        assert set(triplet_rows(id_prefix_frame())) <= set(triplet_rows(construct(frame, engine, ID_PREFIX_MAP)))
        return
    shacl_parity(engine, frame, f"""<http://shapes.example/T> a sh:NodeShape ; sh:targetNode <{EXAMPLE}Scheme/a> ;
                                        sh:property [ sh:path skos:inScheme ; sh:maxCount 0 ] .""",
                 ID_PREFIX_MAP, [("Scheme/a", "", "sh:maxCount")])


@pytest.mark.parametrize("engine", VALIDATE_AND_SPARQL_ENGINES)
def test_empty_id_and_value_read_back_empty(engine):
    """An empty ID of a class with an ID prefix is the IRI ID prefix + "", an empty VALUE under a
    KEY with an absolute ``value_prefix`` that prefix: both read back as "", not as the IRI —
    a CONSTRUCT on every SPARQL engine, and ``sh:targetNode`` of that IRI on the engines as in
    pyshacl."""
    frame = triplets_frame([("", "Type", "Concept", "i1"), ("Scheme/a", "Type", "Concept", "i1"),
                            ("Scheme/a", "inScheme", "", "i1")])
    if engine in ("rdflib", "oxigraph", "qlever"):
        assert triplet_rows(construct(frame, engine, ID_PREFIX_MAP)) == triplet_rows(frame)
        return
    rdflib = pytest.importorskip("rdflib")
    pytest.importorskip("pyshacl")
    shapes = rdflib.Graph().parse(data=f"""@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix skos: <{SKOS}> .
        <http://shapes.example/T> a sh:NodeShape ; sh:targetNode <{EXAMPLE}> ;
            sh:property [ sh:path skos:inScheme ; sh:minCount 1 ] .""", format="turtle")
    data = pytest.importorskip("polars").from_pandas(frame) if engine == "polars" else frame
    for checked in ("pyshacl", engine):
        violations = triplets.validation.shacl.validate(data if checked == engine else frame, shapes,
                                                        rdf_map=ID_PREFIX_MAP, engine=checked)
        assert violations["ID"].tolist() == [""], checked


@pytest.mark.parametrize("engine", ["pandas", "polars", "duckdb"])
def test_percent_encoded_target_node_is_its_id(engine):
    """A percent-encoded ``sh:targetNode`` names the ID it decodes to: an absolute ID with a space,
    and ``urn:uuid:`` + a bare ID with a space, on the engines as in pyshacl."""
    shacl_parity(engine, triplets_frame([(EXAMPLE + "a b", "inScheme", "Scheme", "i1"),
                                         ("c d", "inScheme", "Scheme", "i1")]), f"""
        <http://shapes.example/Absolute> a sh:NodeShape ; sh:targetNode <{EXAMPLE}a%20b> ;
            sh:property [ sh:path skos:inScheme ; sh:maxCount 0 ] .
        <http://shapes.example/Uuid> a sh:NodeShape ; sh:targetNode <urn:uuid:c%20d> ;
            sh:property [ sh:path skos:inScheme ; sh:maxCount 0 ] .""",
                 ID_PREFIX_MAP, [(EXAMPLE + "a b", "", "sh:maxCount"), ("c d", "", "sh:maxCount")])


# ── invariants: row order, round trip ────────────────────────────────────────

INVARIANT_MAP = {**MULTI_TYPE_MAP, **{key: CROSS_KEY_MAP[key] for key in ("other", "related")},
                 "part": ONE_IRI_MAP["part"], "prefLabel": {"type": "Attribute", "namespace": SKOS}}
# x: two Type rows naming classes with two ID prefixes; an ID absolute in the data; bare and
# absolute VALUEs under KEYs in different value_prefixes (inScheme, other, part) and without one;
# an empty VALUE under a value_prefix. A null ID is left out: the pandas N-Quads export and the
# qlever ingest refuse it, and a CONSTRUCT does not give its row back.
INVARIANT_ROWS = [("x", "Type", "Other", "i1"), ("x", "Type", "Concept", "i1"), ("S", "Type", "ConceptScheme", "i1"),
                  ("a/b", "Type", "Concept", "i1"), (EXAMPLE + "Abs", "Type", "Concept", "i1"),
                  ("x", "inScheme", "S", "i1"), ("x", "inScheme", EXAMPLE + "S2", "i1"),
                  ("x", "other", "Y", "i1"), ("x", "other", OTHER + "Z", "i1"),
                  ("x", "related", "S", "i1"), ("x", "related", OTHER + "Y", "i1"), ("x", "related", EXAMPLE + "x", "i1"),
                  ("x", "part", "b", "i1"), ("x", "prefLabel", "label", "i1"), (EXAMPLE + "Abs", "inScheme", "S", "i1"),
                  ("a/b", "inScheme", "", "i1")]
INVARIANT_SHAPES = SPARQL_TARGET_NODE_SHAPES + f"""
<http://shapes.example/Typed> a sh:NodeShape ; sh:targetClass skos:Concept ;
    sh:sparql [ sh:select "SELECT $this WHERE {{ $this a skos:Concept }}" ; sh:prefixes <http://shapes.example/p> ] .
<http://shapes.example/Other> a sh:NodeShape ; sh:targetSubjectsOf skos:other ;
    sh:property [ sh:path skos:other ; sh:in ( <{OTHER}Y> ) ] ;
    sh:property [ sh:path skos:related ; sh:class skos:Concept ] ."""


def test_results_do_not_depend_on_row_order():
    """A frame and the same frame reversed, validated and queried in one process with warm caches
    (the content key ignores the row order), give equal results on every engine."""
    rdflib = pytest.importorskip("rdflib")
    pytest.importorskip("pyshacl")
    polars = pytest.importorskip("polars")
    pytest.importorskip("duckdb")
    frame = triplets_frame(INVARIANT_ROWS)
    reversed_frame = frame.iloc[::-1].reset_index(drop=True)
    shapes = rdflib.Graph().parse(data=INVARIANT_SHAPES, format="turtle")
    for sparql_engine in ("rdflib", "oxigraph", "qlever"):
        try:
            triplets.set_engine(sparql=sparql_engine)
        except ImportError:
            continue
        try:
            constructed = [triplet_rows(triplets.sparql.query(data, "CONSTRUCT { ?s ?p ?o } WHERE { ?s ?p ?o }",
                                                              rdf_map=INVARIANT_MAP, engine=sparql_engine,
                                                              return_type="pandas"))
                           for data in (frame, reversed_frame)]
            assert constructed[0] == constructed[1] == triplet_rows(frame)
            for engine in ("pandas", "polars", "duckdb", "pyshacl"):
                found_by_order = [found(triplets.validation.shacl.validate(
                    polars.from_pandas(data) if engine == "polars" else data, shapes, rdf_map=INVARIANT_MAP,
                    engine=engine)) for data in (frame, reversed_frame)]
                assert found_by_order[0] == found_by_order[1], (sparql_engine, engine)
                assert ("x", "", "sh:sparql") in found_by_order[0]
        finally:
            triplets.set_engine(sparql=None)


def test_round_trip_reexport_is_byte_identical():
    """export → read back everything (the N-Quads decode with the IRI maps, a CONSTRUCT on every
    SPARQL engine) → re-export writes the same bytes."""
    from triplets.export import _iri_maps
    from triplets.parser.nquads import _nquads_to_triplets
    frame = triplets_frame(INVARIANT_ROWS)

    def export(data):
        return triplets.export.export_to_nquads(data, rdf_map=INVARIANT_MAP, engine="pandas",
                                                export_to_memory=True).getvalue()
    written = export(frame)
    iri_to_id, iri_to_value = _iri_maps(frame, INVARIANT_MAP)
    read_back = _nquads_to_triplets(io.BytesIO(written), iri_to_id=iri_to_id, iri_to_value=iri_to_value)
    assert export(read_back) == written
    for sparql_engine in ("rdflib", "oxigraph", "qlever"):
        try:
            triplets.sparql.get_engine(sparql_engine)
        except ImportError:
            continue
        constructed = triplets.sparql.query(frame, "CONSTRUCT { ?s ?p ?o } WHERE { ?s ?p ?o }", rdf_map=INVARIANT_MAP,
                                            engine=sparql_engine, return_type="pandas")
        constructed["INSTANCE_ID"] = "i1"   # a constructed graph has no source instance
        assert sorted(export(constructed).splitlines()) == sorted(written.splitlines()), sparql_engine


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
