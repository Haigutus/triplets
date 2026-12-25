"""CIM difference models: read as two named graphs, export."""
import io
import logging

import pandas
import pytest

import triplets  # noqa: F401
from triplets import export_schema
from triplets.parser import parse

HEAD = ('<?xml version="1.0" encoding="UTF-8"?><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
        'xmlns:cim="http://iec.ch/TC57/CIM100#" xmlns:md="http://iec.ch/TC57/61970-552/ModelDescription/1#" '
        'xmlns:dm="http://iec.ch/TC57/61970-552/DifferenceModel/1#">')
PROFILE = "http://iec.ch/TC57/ns/CIM/CoreEquipment-EU/3.0"
FULL = HEAD + f'''
<md:FullModel rdf:about="urn:uuid:model-1">
  <md:Model.version>1</md:Model.version><md:Model.profile>{PROFILE}</md:Model.profile>
</md:FullModel>
<cim:ACLineSegment rdf:ID="_line"><cim:IdentifiedObject.name>L</cim:IdentifiedObject.name><cim:ACLineSegment.r>1</cim:ACLineSegment.r></cim:ACLineSegment>
<cim:Breaker rdf:ID="_old"><cim:IdentifiedObject.name>Old</cim:IdentifiedObject.name></cim:Breaker>
</rdf:RDF>'''
DIFFERENCE = HEAD + '''
<dm:DifferenceModel rdf:about="urn:uuid:model-{new}">
  <md:Model.version>{new}</md:Model.version><md:Model.profile>''' + PROFILE + '''</md:Model.profile>
  <md:Model.Supersedes rdf:resource="urn:uuid:model-{old}"/>
  <dm:reverseDifferences rdf:parseType="Statements">{reverse}</dm:reverseDifferences>
  <dm:forwardDifferences rdf:parseType="Statements">{forward}</dm:forwardDifferences>
</dm:DifferenceModel>
</rdf:RDF>'''
RESISTANCE = '<rdf:Description rdf:about="#_line"><cim:ACLineSegment.r>{}</cim:ACLineSegment.r></rdf:Description>'
BREAKER = '<cim:Breaker rdf:ID="_{0}"><cim:IdentifiedObject.name>{1}</cim:IdentifiedObject.name></cim:Breaker>'
SECOND = DIFFERENCE.format(old=1, new=2, reverse=RESISTANCE.format(1) + BREAKER.format("old", "Old"),
                           forward=RESISTANCE.format(2) + BREAKER.format("new", "New"))


def file(content, name="model.xml"):
    result = io.BytesIO(content.encode())
    result.name = name
    return result


def read(*contents, **options):
    return parse([file(content, f"{number}.xml") for number, content in enumerate(contents)], **options)


def statements(data):
    """The triplets without the parser metadata and INSTANCE_ID; those of a named graph with its KEY."""
    data = (data if isinstance(data, pandas.DataFrame) else data.to_pandas()).astype(str)
    metadata = data.loc[(data.KEY == "Type") & data.VALUE.isin(["Distribution", "NamespaceMap"]), "ID"]
    data = data[~data.ID.isin(metadata)]
    graphs = data[data.KEY.str.endswith(("Differences", "Difference"))]
    graphs = dict(zip(graphs.INSTANCE_ID, graphs.KEY))
    return sorted((ID, KEY, VALUE, graphs.get(INSTANCE_ID, "")) for ID, KEY, VALUE, INSTANCE_ID in
                  data[["ID", "KEY", "VALUE", "INSTANCE_ID"]].itertuples(index=False, name=None))


def objects(data):
    """The triplets of everything but the header."""
    rows = statements(data)
    headers = {ID for ID, KEY, VALUE, _ in rows if KEY == "Type" and VALUE in ("FullModel", "Dataset", "DifferenceModel", "DifferenceSet")}
    return [row for row in rows if row[0] not in headers]


# ── read ──────────────────────────────────────────────────────────────────────
def test_read_two_named_graphs(parser_engine):
    data = parse(file(SECOND), engine=parser_engine).astype(object)
    assert data.INSTANCE_ID.nunique() == 2
    head = {("model-2", "Type", "DifferenceModel"), ("model-2", "Model.version", "2"), ("model-2", "Model.profile", PROFILE),
            ("model-2", "Model.Supersedes", "model-1")}
    expected = {
        "reverseDifferences": {("line", "Type", "Description"), ("line", "ACLineSegment.r", "1"), ("old", "Type", "Breaker"),
                               ("old", "IdentifiedObject.name", "Old")},
        "forwardDifferences": {("line", "Type", "Description"), ("line", "ACLineSegment.r", "2"), ("new", "Type", "Breaker"),
                               ("new", "IdentifiedObject.name", "New")}}
    for _, instance in data.groupby("INSTANCE_ID"):
        KEY, = instance.KEY[instance.KEY.isin(expected)]
        rows = instance[~instance.ID.isin(instance.ID[instance.VALUE.isin(["Distribution", "NamespaceMap"])])]
        assert sorted(map(tuple, rows[["ID", "KEY", "VALUE"]].values)) == sorted({*head, *expected[KEY], ("model-2", KEY, "")})
    # both graphs are one file
    assert data.ID[data.VALUE == "Distribution"].nunique() == data.ID[data.VALUE == "NamespaceMap"].nunique() == 1


def test_read_an_empty_named_graph(parser_engine):
    data = parse(file(DIFFERENCE.format(old=1, new=2, reverse="", forward=RESISTANCE.format(2))), engine=parser_engine)
    assert {row[3] for row in statements(data)} == {"forwardDifferences", "reverseDifferences"}
    assert {row[3] for row in objects(data)} == {"forwardDifferences"}


def test_preconditions(parser_engine):
    """A third named graph: it is read and written with the others, and changes nothing in the model."""
    difference = read(SECOND.replace("<dm:reverse", '<dm:preconditions rdf:parseType="Statements">' + BREAKER.format("other", "Other") +
                                     "</dm:preconditions><dm:reverse"), engine=parser_engine)
    assert difference.INSTANCE_ID.nunique() == 3
    exported = difference.export_to_cimxml(rdf_map=export_schema.schemas.ENTSOE_CGMES_3_0_0_552_ED1, export_type="xml_per_instance",
                                           export_to_memory=True)
    assert len(exported) == 1 and statements(parse(exported)) == statements(difference)


def test_other_files_next_to_a_difference_model(parser_engine):
    """The rows of a full model do not change by a difference model that is read with it."""
    both = read(FULL, SECOND, FULL, engine=parser_engine)
    assert both.INSTANCE_ID.nunique() == 4
    assert statements(both) == sorted(2 * statements(parse(file(FULL), engine=parser_engine)) +
                                      statements(parse(file(SECOND), engine=parser_engine)))


# ── export ────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("schema", [None, "ENTSOE_CGMES_3_0_0_552_ED1", "ENTSOE_CGMES_3_0_0_552_ED2"])
@pytest.mark.parametrize("flavor", ["pandas", "polars"])
def test_export_and_read(flavor, schema, caplog):
    pytest.importorskip(flavor)
    rdf_map = getattr(export_schema.schemas, schema) if schema else None
    data = read(FULL, SECOND, return_type=flavor)
    files = data.export_to_cimxml(rdf_map=rdf_map, export_type="xml_per_instance", export_to_memory=True)
    assert sorted(item.name for item in files) == ["0.xml", "1.xml"]
    assert statements(parse(files)) == statements(data)
    if schema:
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.mark.parametrize("schema, about", [("ENTSOE_CGMES_3_0_0_552_ED1", "#_"), ("ENTSOE_CGMES_3_0_0_552_ED2", "urn:uuid:")])
def test_exported_xml(schema, about):
    exported, = read(SECOND).export_to_cimxml(rdf_map=getattr(export_schema.schemas, schema), export_type="xml_per_instance",
                                              export_to_memory=True)
    text = exported.getvalue().decode()
    assert text.count("<dm:DifferenceModel ") == text.count('<dm:forwardDifferences rdf:parseType="Statements">') == 1
    assert text.count(f'<rdf:Description rdf:about="{about}line">') == 2
    assert text.index("<dm:reverseDifferences") < text.index(">Old<") < text.index("<dm:forwardDifferences") < text.index(">New<")


def test_export_a_header_that_the_schema_does_not_have(caplog):
    data = read(SECOND.replace("dm:DifferenceModel ", "dm:OtherModel ").replace("/dm:DifferenceModel", "/dm:OtherModel"))
    data.export_to_cimxml(rdf_map=export_schema.schemas.ENTSOE_CGMES_3_0_0_552_ED1, export_type="xml_per_instance", export_to_memory=True)
    assert "2 objects of forwardDifferences are not exported" in caplog.text
