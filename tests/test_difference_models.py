"""CIM difference models: read as a header and two named graphs, generate, apply, roll back, export."""
import io
import json
import logging
import zipfile
from collections import Counter
from pathlib import Path

import pandas
import pytest

import triplets  # noqa: F401
from triplets import cgmes_tools, export_schema
from triplets.parser import GRAPH_KEYS, parse, parse_batches, read_nquads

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
THIRD = DIFFERENCE.format(old=2, new=3, reverse=RESISTANCE.format(2), forward=RESISTANCE.format(3))
FLAVORS = ["pandas", "polars", "pyarrow", "duckdb"]
TEST_DATA = Path(__file__).parent.parent / "test_data"
CGMES_2 = TEST_DATA / "TestConfigurations_packageCASv2.0"
CGMES_3 = TEST_DATA / "CGMES_ConformityAssessmentScheme_TestConfigurations_v3-0-3/v3.0"
MINI_GRID, MICRO_GRID = CGMES_2 / "MiniGrid/BusBranch", CGMES_2 / "MicroGrid"
MINI_GRID_BASE = MINI_GRID / "CGMES_v2.4.15_MiniGridTestConfiguration_BaseCase_v3"
MICRO_GRID_BASE = MICRO_GRID / "BaseCase_BC/CGMES_v2.4.15_MicroGridTestConfiguration_BC_BE_v2"
MICRO_GRID_DIFFERENCE = MICRO_GRID / "Type4_T4/T4_BE_BB_Difference_v2"
MICRO_GRID_3 = CGMES_3 / "MicroGrid/MicroGid-BaseCase"
# ENTSO-E conformity files: model, difference model, and the changed model as published (None: there is no such file)
ENTSOE_FILES = {
    "2.4.15 SSH": (MINI_GRID_BASE / "MiniGridTestConfiguration_BC_SSH_v3.0.0.xml",
                   MINI_GRID / "Type1_Difference/MiniGridTestConfiguration_T1_EQ_diff_v3.0.0.xml",
                   MINI_GRID / "CGMES_v2.4.15_MiniGridTestConfiguration_T1_Complete_v3/MiniGridTestConfiguration_T1_SSH_v3.0.0.xml"),
    "2.4.15 EQ": (MINI_GRID_BASE / "MiniGridTestConfiguration_BC_EQ_v3.0.0.xml",
                  MINI_GRID / "Type2_Difference/MiniGridTestConfiguration_T2_EQ_diff_v3.0.0.xml",
                  MINI_GRID / "CGMES_v2.4.15_MiniGridTestConfiguration_T2_Complete_v3/MiniGridTestConfiguration_T2_EQ_v3.0.0.xml"),
    "2.4.15 EQ with new objects": (
        MICRO_GRID_BASE / "20171002T0930Z_BE_EQ_2.xml", MICRO_GRID_DIFFERENCE / "20171002T0930Z_BE_EQ_DIFF_8.xml",
        MICRO_GRID / "Type4_T4/CGMES_v2.4.15_MicroGridTestConfiguration_T4_BE_BB_Complete_v2/20171002T0930Z_BE_EQ_6.xml"),
    "3.0 GL": (MICRO_GRID_3 / "MicroGrid-NL-MAS/20210325T1530Z_1D_NL_GL_001.xml",
               MICRO_GRID_3 / "MicroGrid-NL-MAS-GL_diff/MicroGrid-NL-MAS-GL_diff.xml",
               CGMES_3 / "MicroGrid/MicroGrid-Type1/MicroGrid-Type1-NL-MAS/20210323T1730Z_1D_NL_GL_1.xml"),
    "3.0 EQ": (MICRO_GRID_3 / "MicroGrid-NL-MAS/20210325T1530Z_1D_NL_EQ_001.xml",
               MICRO_GRID_3 / "MicroGrid-NL-MAS-EQ_diff/MicroGrid-NL-MAS-EQ_diff.xml", None),
    "3.0 OP": (CGMES_3 / "FullGrid/FullGrid-Merged/FullGrid_OP.xml", CGMES_3 / "FullGrid/FullGrid_OP_diff/FullGrid_OP_diff.xml",
               None),
}


def file(content, name="model.xml"):
    result = io.BytesIO(content.encode())
    result.name = name
    return result


def read(*contents, **options):
    return parse([file(content, f"{number}.xml") for number, content in enumerate(contents)], **options)


def as_flavor(data, flavor):
    if flavor == "duckdb":
        duckdb = pytest.importorskip("duckdb")
        connection = duckdb.connect()
        connection.register("_data", data.astype(object))
        connection.execute("CREATE TABLE triplets AS SELECT * FROM _data")
        return connection
    if flavor == "polars":
        return pytest.importorskip("polars").from_pandas(data)
    if flavor == "pyarrow":
        return pytest.importorskip("pyarrow").Table.from_pandas(data, preserve_index=False).replace_schema_metadata(None)
    return data


def as_pandas(data):
    if isinstance(data, pandas.DataFrame):
        return data
    return data.sql("FROM triplets").df() if hasattr(data, "sql") and hasattr(data, "cursor") else data.to_pandas()


def statements(data):
    """The triplets without the parser metadata and INSTANCE_ID; those of a named graph with the KEY that refers to it. This
    KEY is also in place of the graph ID, which is new at each read."""
    data = as_pandas(data).astype(str)
    metadata = data.loc[(data.KEY == "Type") & data.VALUE.isin(["Distribution", "NamespaceMap"]), "ID"]
    data = data[~data.ID.isin(metadata)]
    graphs = data[(data.KEY == "Type") & (data.VALUE == "Statements")]
    references = data[data.VALUE.isin(graphs.ID)]
    names = dict(zip(references.VALUE, references.KEY))
    graphs = {INSTANCE_ID: names[ID] for ID, INSTANCE_ID in zip(graphs.ID, graphs.INSTANCE_ID) if ID in names}
    return sorted((names.get(ID, ID), KEY, names.get(VALUE, VALUE), graphs.get(INSTANCE_ID, "")) for ID, KEY, VALUE, INSTANCE_ID in
                  data[["ID", "KEY", "VALUE", "INSTANCE_ID"]].itertuples(index=False, name=None))


def objects(data):
    """The triplets of everything but the header and the objects of the named graphs."""
    rows = statements(data)
    headers = {ID for ID, KEY, VALUE, _ in rows if KEY == "Type" and VALUE in
               ("FullModel", "Dataset", "DifferenceModel", "DifferenceSet", "Statements")}
    return [row for row in rows if row[0] not in headers]


def header(data):
    return {KEY: VALUE for ID, KEY, VALUE, _ in statements(data) if KEY.startswith("Model.")}


# ── read ──────────────────────────────────────────────────────────────────────
def test_read_a_header_and_two_named_graphs(parser_engine):
    data = parse(file(SECOND), engine=parser_engine).astype(object)
    metadata = data[(data.KEY == "Type") & data.VALUE.isin(["Distribution", "NamespaceMap"])]
    file_, reverse, forward = data.INSTANCE_ID.unique()
    # each instance is a graph like that of any other file: its own file name and prefixes
    assert metadata.groupby("INSTANCE_ID").VALUE.apply(list).tolist() == [["Distribution", "NamespaceMap"]] * 3
    assert metadata.ID.is_unique and data.VALUE[data.KEY == "label"].tolist() == ["model.xml"] * 3
    rows = {INSTANCE_ID: [*map(tuple, instance[["ID", "KEY", "VALUE"]].values)]
            for INSTANCE_ID, instance in data[~data.ID.isin(metadata.ID)].groupby("INSTANCE_ID")}
    reverse_ID, forward_ID = rows[reverse][0][0], rows[forward][0][0]
    assert rows == {
        file_: [("model-2", "Type", "DifferenceModel"), ("model-2", "Model.version", "2"), ("model-2", "Model.profile", PROFILE),
                ("model-2", "Model.Supersedes", "model-1"), ("model-2", "reverseDifferences", reverse_ID),
                ("model-2", "forwardDifferences", forward_ID)],
        reverse: [(reverse_ID, "Type", "Statements"), ("line", "Type", "Description"), ("line", "ACLineSegment.r", "1"),
                  ("old", "Type", "Breaker"), ("old", "IdentifiedObject.name", "Old")],
        forward: [(forward_ID, "Type", "Statements"), ("line", "Type", "Description"), ("line", "ACLineSegment.r", "2"),
                  ("new", "Type", "Breaker"), ("new", "IdentifiedObject.name", "New")]}
    assert reverse_ID != forward_ID and not {reverse_ID, forward_ID} & set(parse(file(SECOND), engine=parser_engine).ID)


@pytest.mark.parametrize("flavor", ["pandas", "polars", "duckdb"])
def test_content_hash_of_two_reads(flavor):
    """The new IDs of the named graphs are not content."""
    first, second, other = (as_flavor(read(content), flavor).content_hash() for content in (SECOND, SECOND, SECOND.replace(">New<", ">Newer<")))
    assert first == second != other


def test_metadata_of_a_zip_member(parser_engine):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as members:
        members.writestr("m.xml", SECOND)
    archive.name = "all.zip"
    data = parse(archive, engine=parser_engine).astype(object)
    assert data[data.KEY == "belongsToContainer"].groupby("INSTANCE_ID").VALUE.apply(list).tolist() == [["all.zip"]] * 3


def test_absolute_ids():
    """local_resources=False: the reference and the object it refers to have the same form."""
    from triplets.parser.python_lxml_pandas import load_rdf_to_dataframe
    data = load_rdf_to_dataframe(file(SECOND), local_resources=False)
    graph_ID, = data.VALUE[data.KEY == "forwardDifferences"]
    assert graph_ID.startswith("urn:uuid:") and data.VALUE[data.ID == graph_ID].tolist() == ["Statements"]


def test_read_an_empty_named_graph(parser_engine):
    data = parse(file(DIFFERENCE.format(old=1, new=2, reverse="", forward=RESISTANCE.format(2))), engine=parser_engine)
    assert data.INSTANCE_ID.nunique() == 3
    assert {row[3] for row in statements(data)} == {"", "forwardDifferences", "reverseDifferences"}
    assert {row[3] for row in objects(data)} == {"forwardDifferences"}


def test_preconditions(parser_engine):
    """One named graph more: it is read and written with the others, and changes nothing in the model."""
    difference = read(SECOND.replace("<dm:reverse", '<dm:preconditions rdf:parseType="Statements">' + BREAKER.format("other", "Other") +
                                     "</dm:preconditions><dm:reverse"), engine=parser_engine)
    assert difference.INSTANCE_ID.nunique() == 4
    exported = difference.export_to_cimxml(rdf_map=export_schema.schemas.ENTSOE_CGMES_3_0_0_552_ED1, nested_graphs=True,
                                           export_type="xml_per_instance", export_to_memory=True)
    assert len(exported) == 1 and statements(parse(exported)) == statements(difference)
    full = read(FULL)
    # also when they state the old values
    old_values = SECOND.replace("<dm:reverse", "<dm:preconditions>" + RESISTANCE.format(1) + BREAKER.format("old", "Old") +
                                "</dm:preconditions><dm:reverse")
    text = read(SECOND.replace("<dm:reverse", "<dm:preconditions>none</dm:preconditions><dm:reverse"), engine=parser_engine)
    (graph_ID,) = difference.VALUE[difference.KEY == "preconditions"]
    not_loaded = difference[~difference.INSTANCE_ID.isin(difference.INSTANCE_ID[difference.ID == graph_ID].tolist())]
    assert not_loaded.INSTANCE_ID.nunique() == 3
    for with_preconditions in (difference, read(old_values, engine=parser_engine), text, not_loaded):
        assert statements(cgmes_tools.apply_difference_model(full, with_preconditions)) == \
            statements(cgmes_tools.apply_difference_model(full, read(SECOND)))


def test_statement_in_both_properties():
    """It is no difference, in either direction."""
    other = BREAKER.format("other", "Other")
    difference = read(SECOND.replace("</dm:reverse", other + "</dm:reverse").replace("</dm:forward", other + "</dm:forward"))
    applied = cgmes_tools.apply_difference_model(read(FULL), difference)
    assert objects(applied) == objects(cgmes_tools.apply_difference_model(read(FULL), read(SECOND)))
    assert objects(cgmes_tools.rollback_difference_model(applied, difference)) == objects(read(FULL))


def test_other_objects_that_refer_to_the_graphs(caplog):
    """Only the KEYs of the header say what a graph is for that header: a model that takes another one back can use its graphs."""
    second = read(SECOND).astype(object)
    graph_IDs = second[second.KEY.isin(["reverseDifferences", "forwardDifferences"])].set_index("KEY").VALUE
    rows = [("model-3", "Type", "DifferenceModel"), ("model-3", "Model.profile", PROFILE), ("model-3", "Model.Supersedes", "model-2"),
            ("model-3", "reverseDifferences", graph_IDs["forwardDifferences"]), ("log", "Type", "Activity"),
            ("model-3", "forwardDifferences", graph_IDs["reverseDifferences"]), ("log", "generated", graph_IDs["forwardDifferences"])]
    undo = pandas.DataFrame(rows, columns=["ID", "KEY", "VALUE"]).assign(INSTANCE_ID="undo")
    applied = cgmes_tools.apply_difference_model(read(FULL), pandas.concat([second, undo], ignore_index=True))
    assert objects(applied) == objects(read(FULL)) and ("model-3", "Type", "FullModel", "") in statements(applied)
    assert not caplog.records


@pytest.mark.parametrize("written", ['parseType="Statements"', ""], ids=["parseType without a prefix", "no parseType"])
def test_the_KEY_makes_it_a_named_graph(written, parser_engine):
    """The CGMES 2.4.15 files of ENTSO-E have parseType without the rdf prefix."""
    data = parse(file(SECOND.replace('rdf:parseType="Statements"', written)), engine=parser_engine)
    assert statements(data) == statements(parse(file(SECOND), engine=parser_engine))
    assert data.INSTANCE_ID.nunique() == 3


def test_graph_keys(parser_engine):
    """The caller can add KEYs to the default ones, or give other ones."""
    content = SECOND.replace("<dm:reverse", "<cim:Own.graph> " + BREAKER.format("other", "Other") + "</cim:Own.graph><dm:reverse")
    data = parse(file(content), engine=parser_engine, graph_keys=[*GRAPH_KEYS, "Own.graph"]).astype(object)
    assert {row[3] for row in statements(data)} == {"", "Own.graph", "forwardDifferences", "reverseDifferences"}
    assert [row[:3] for row in objects(data) if row[3] == "Own.graph"] == [("other", "IdentifiedObject.name", "Other"),
                                                                           ("other", "Type", "Breaker")]
    exported, = data.export_to_cimxml(nested_graphs=True, export_type="xml_per_instance", export_to_memory=True)
    assert statements(parse(exported, engine=parser_engine, graph_keys=[*GRAPH_KEYS, "Own.graph"])) == statements(data)

    data = parse(file(content), engine=parser_engine, graph_keys=["Own.graph"]).astype(object)
    assert data.INSTANCE_ID.nunique() == 2 and "other" in set(data.ID)
    assert set(data.VALUE[data.KEY == "forwardDifferences"]) == {""}
    assert parse(file(SECOND), engine=parser_engine, graph_keys=[]).INSTANCE_ID.nunique() == 1


def test_graph_keys_of_parse_batches(parser_engine):
    pytest.importorskip("pyarrow")
    if parser_engine == "python_lxml_pandas":
        pytest.skip("parse_batches needs an arrow engine")
    content = SECOND.replace("forwardDifferences", "Own.graph")
    data = parse_batches([file(content), file(content)], engine=parser_engine, graph_keys=(KEY for KEY in ["Own.graph"])).read_all().to_pandas()
    assert data.INSTANCE_ID.nunique() == 4 and "Old" not in set(data.VALUE)
    assert (data.VALUE == "New").sum() == 2


def test_graph_keys_of_the_readers():
    content = SECOND.replace("forwardDifferences", "Own.graph")
    polars = pytest.importorskip("polars")
    assert "New" in set(polars.read_rdf([file(content)], graph_keys=["Own.graph"])["VALUE"])
    connection = pytest.importorskip("duckdb").connect()
    connection.read_rdf([file(content)], graph_keys=["Own.graph"])
    assert connection.sql("FROM triplets WHERE VALUE = 'New'").fetchall()


def test_graph_KEY_with_a_text_or_inside_a_graph(parser_engine):
    """A text is a value. A named graph has no named graphs inside it."""
    data = parse(file(SECOND.replace("<dm:reverse", "<dm:preconditions>none</dm:preconditions><dm:reverse")), engine=parser_engine)
    assert set(data.VALUE[data.KEY == "preconditions"]) == {"none"} and data.INSTANCE_ID.nunique() == 3
    inside = '<rdf:Description rdf:about="#_line"><dm:preconditions/></rdf:Description>'
    data = parse(file(SECOND.replace("</dm:forward", inside + "</dm:forward")), engine=parser_engine)
    assert set(data.ID[data.KEY == "preconditions"]) == {"line"} and data.INSTANCE_ID.nunique() == 3


def test_distribution_object_of_the_file(parser_engine):
    """A dcat:Distribution in a named graph is an object of the model."""
    distribution = '<cim:Distribution rdf:about="#_own"><cim:Distribution.title>T</cim:Distribution.title></cim:Distribution>'
    difference = read(SECOND.replace("</dm:forward", distribution + "</dm:forward"), engine=parser_engine)
    exported, = difference.export_to_cimxml(nested_graphs=True, export_type="xml_per_instance", export_to_memory=True)
    assert statements(parse(exported)) == statements(difference)
    assert parse(exported).query("KEY == 'Distribution.title'").ID.tolist() == ["own"]


def test_statements_property_with_a_reference(parser_engine):
    """rdf:resource makes the property a reference, not a named graph."""
    data = parse(file(SECOND.replace("<dm:forwardDifferences ", '<dm:forwardDifferences rdf:resource="urn:uuid:other" ')), engine=parser_engine)
    assert set(data.VALUE[data.KEY == "forwardDifferences"]) == {"other"}
    assert data.INSTANCE_ID.nunique() == 2


def test_other_files_next_to_a_difference_model(parser_engine):
    """The rows of a full model do not change by a difference model that is read with it."""
    both = read(FULL, SECOND, FULL, engine=parser_engine)
    assert both.INSTANCE_ID.nunique() == 5
    assert statements(both) == sorted(2 * statements(parse(file(FULL), engine=parser_engine)) +
                                      statements(parse(file(SECOND), engine=parser_engine)))


# ── apply, roll back ──────────────────────────────────────────────────────────
@pytest.mark.parametrize("flavor", FLAVORS)
def test_apply_and_rollback(flavor, caplog):
    full = read(FULL)
    difference = as_flavor(read(SECOND), "pandas" if flavor == "duckdb" else flavor)
    data = cgmes_tools.apply_difference_model(as_flavor(full, flavor), difference)
    assert objects(data) == [("line", "ACLineSegment.r", "2", ""), ("line", "IdentifiedObject.name", "L", ""),
                             ("line", "Type", "ACLineSegment", ""), ("new", "IdentifiedObject.name", "New", ""),
                             ("new", "Type", "Breaker", "")]
    assert header(data) == {"Model.version": "2", "Model.profile": PROFILE, "Model.Supersedes": "model-1"}
    assert set(as_pandas(data).INSTANCE_ID) == set(full.INSTANCE_ID)
    assert ("model-2", "Type", "FullModel", "") in statements(data)

    data = cgmes_tools.rollback_difference_model(data, difference)
    assert objects(data) == objects(full)
    assert ("model-1", "Type", "FullModel", "") in statements(data)
    assert "Model.Supersedes" not in header(data)
    assert not caplog.records


@pytest.mark.parametrize("files", [(SECOND, THIRD), (THIRD, SECOND)])
def test_chain(files):
    """Each difference model goes to the version that it supersedes, whatever the order of the files."""
    full, chain = read(FULL), read(*files)
    data = cgmes_tools.apply_difference_model(full, chain)
    assert ("line", "ACLineSegment.r", "3", "") in statements(data)
    assert header(data)["Model.version"] == "3"
    assert objects(cgmes_tools.rollback_difference_model(data, chain)) == objects(full)


@pytest.mark.parametrize("files", [(SECOND, THIRD), (THIRD, SECOND)])
def test_chain_that_names_every_version(files, caplog):
    """The third version supersedes the first and the second one: it still comes after the second one."""
    all_versions = '<md:Model.Supersedes rdf:resource="urn:uuid:model-1"/><md:Model.Supersedes rdf:resource="urn:uuid:model-2"/>'
    chain = read(*(content.replace('<md:Model.Supersedes rdf:resource="urn:uuid:model-2"/>', all_versions) for content in files))
    data = cgmes_tools.apply_difference_model(read(FULL), chain)
    assert [row for row in statements(data) if row[1] == "ACLineSegment.r"] == [("line", "ACLineSegment.r", "3", "")]
    assert not caplog.records
    cgmes_tools.rollback_difference_model(data, chain)
    assert "Difference model model-3 is left out: it supersedes 2 models, not one" in caplog.text


def test_no_difference_model(caplog):
    full = read(FULL)
    assert statements(cgmes_tools.apply_difference_model(full, full)) == statements(full)
    assert "The difference data has no difference model" in caplog.text
    assert cgmes_tools.generate_difference_model(full, full[full.ID == "line"]).empty
    assert "the new data has no full model header" in caplog.text


@pytest.mark.parametrize("change", [cgmes_tools.apply_difference_model, cgmes_tools.rollback_difference_model])
@pytest.mark.parametrize("missing", [["reverseDifferences"], ["reverseDifferences", "forwardDifferences"]])
def test_difference_model_without_its_statements(change, missing, caplog):
    """The header alone changes nothing: not all instances of the file are there, or graph_keys did not have the KEY."""
    full, difference = read(FULL.replace("model-1", "model-2") if "rollback" in change.__name__ else FULL), read(SECOND)
    difference = difference.astype(object)
    graphs = difference[(difference.KEY == "Type") & difference.ID.isin(difference.VALUE[difference.KEY.isin(missing)])]
    left = difference[~difference.INSTANCE_ID.isin(graphs.INSTANCE_ID)]
    for data in (left, read(SECOND, graph_keys=[KEY for KEY in GRAPH_KEYS if KEY not in missing])):
        caplog.clear()
        assert statements(change(full, data)) == statements(full)
        assert "Difference model model-2 is left out: the data does not have its statements: " + ", ".join(missing) + "\n" in caplog.text
    header_only = read(SECOND).query("KEY not in ['reverseDifferences', 'forwardDifferences']")
    assert statements(change(full, header_only)) == statements(full) and "the header refers to none" in caplog.text


def test_header_without_an_instance_id():
    """The default graph of N-Quads."""
    difference = read(SECOND).astype(object)
    difference.loc[difference.INSTANCE_ID == difference.INSTANCE_ID[0], "INSTANCE_ID"] = None
    assert objects(cgmes_tools.apply_difference_model(read(FULL), difference)) == \
        objects(cgmes_tools.apply_difference_model(read(FULL), read(SECOND)))
    assert objects(read(exported_text(difference))) == objects(read(SECOND))


def test_one_instance_id_for_all_graphs(caplog):
    difference = read(SECOND).assign(INSTANCE_ID="one")
    assert difference.export_to_cimxml(nested_graphs=True, export_type="xml_per_instance", export_to_memory=True)
    assert "2 named graphs have the INSTANCE_ID of the object that refers to them" in caplog.text
    full = read(FULL)
    assert statements(cgmes_tools.apply_difference_model(full, difference)) == statements(full)


def test_difference_model_without_its_model(caplog):
    full = read(FULL)
    assert statements(cgmes_tools.apply_difference_model(full, read(THIRD))) == statements(full)
    assert "Difference model model-3 is left out: the data has 0 models with the header ID model-2" in caplog.text


def test_header_id_of_two_models(caplog):
    """Files of different profiles can have the same header ID: only the one with the profile of the difference changes."""
    other = FULL.replace("CoreEquipment", "Operation")
    data = cgmes_tools.apply_difference_model(read(FULL, other), read(SECOND))
    assert sorted(VALUE for _, KEY, VALUE, _ in statements(data) if KEY == "ACLineSegment.r") == ["1", "2"]
    assert not caplog.records
    data = read(FULL, FULL)
    assert statements(cgmes_tools.apply_difference_model(data, read(SECOND))) == statements(data)
    assert "the data has 2 models with the header ID model-1" in caplog.text


@pytest.mark.parametrize("change", [cgmes_tools.apply_difference_model, cgmes_tools.rollback_difference_model])
def test_header_id_of_a_model_with_another_profile(change, caplog):
    """The header ID alone does not make it the model of the difference model."""
    for header_id in ("model-1", "model-2"):
        data = read(FULL.replace("model-1", header_id).replace("CoreEquipment", "Operation"))
        assert statements(change(data, read(SECOND))) == statements(data)
    assert caplog.text.count("Difference model model-2 is left out") == 2


def test_a_version_with_another_profile_list(caplog):
    """One profile in common is enough: a node-breaker EQ has a profile more than the bus-branch one."""
    more = f"<md:Model.profile>{PROFILE}</md:Model.profile><md:Model.profile>{PROFILE.replace('Core', 'Operation')}</md:Model.profile>"
    difference = read(SECOND.replace(f"<md:Model.profile>{PROFILE}</md:Model.profile>", more))
    full = read(FULL)
    data = cgmes_tools.apply_difference_model(full, difference)
    assert objects(data) == objects(cgmes_tools.apply_difference_model(full, read(SECOND)))
    assert sorted(data.VALUE[data.KEY == "Model.profile"]) == sorted([PROFILE, PROFILE.replace("Core", "Operation")])
    assert "Difference model model-2 and the model model-1 have different profiles" in caplog.text
    caplog.clear()
    assert objects(cgmes_tools.rollback_difference_model(data, difference)) == objects(full)
    generated = cgmes_tools.generate_difference_model(full, data)
    assert objects(cgmes_tools.apply_difference_model(full, generated)) == objects(data)
    assert "no profile in common" not in caplog.text


def test_the_model_keeps_its_profiles():
    """The export writes only objects of the profiles in the header. The published MiniGrid model has all three profiles."""
    more = f"<md:Model.profile>{PROFILE}</md:Model.profile><md:Model.profile>{PROFILE.replace('Core', 'Operation')}</md:Model.profile>"
    data = cgmes_tools.apply_difference_model(read(FULL.replace(f"<md:Model.profile>{PROFILE}</md:Model.profile>", more)), read(SECOND))
    assert sorted(data.VALUE[data.KEY == "Model.profile"]) == sorted([PROFILE, PROFILE.replace("Core", "Operation")])


def test_network_code_models_with_the_same_header_id(caplog):
    """The keyword decides. Files of different profiles have conformsTo values in common."""
    def dataset(keyword, version, content):
        return HEAD.replace("xmlns:md", 'xmlns:dcterms="http://purl.org/dc/terms/" xmlns:dcat="http://www.w3.org/ns/dcat#" '
                            'xmlns:dcatcim="https://cim4.eu/ns/dcat-cim#" xmlns:md') + f'''
<{version} rdf:about="urn:uuid:{{}}">
  <dcat:keyword>{keyword}</dcat:keyword><dcterms:conformsTo rdf:resource="http://iec.ch/TC57/CIM100#"/>
  <dcterms:conformsTo rdf:resource="https://ap.cim4.eu/{keyword}/2.4"/>{content}
</{version}>'''
    line = '<cim:ACLineSegment rdf:ID="_line"><cim:ACLineSegment.r>1</cim:ACLineSegment.r></cim:ACLineSegment></rdf:RDF>'
    remedial, integrity = (dataset(keyword, "dcat:Dataset", "").format("model-1") + line for keyword in ("RAS", "SIS"))
    difference = read(dataset("RAS", "dcatcim:DifferenceSet", '<dcat:previousVersion rdf:resource="urn:uuid:model-1"/>'
                              "<dcatcim:reverseDifference>" + RESISTANCE.format(1) + "</dcatcim:reverseDifference>"
                              "<dcatcim:forwardDifference>" + RESISTANCE.format(2) + "</dcatcim:forwardDifference>").format("model-2") + "</rdf:RDF>")
    data = cgmes_tools.apply_difference_model(read(remedial, integrity), difference)
    changed = data[data.VALUE == "2"].INSTANCE_ID.tolist()
    assert set(data.VALUE[data.INSTANCE_ID.isin(changed) & (data.KEY == "keyword")]) == {"RAS"} and len(changed) == 1
    assert not caplog.records
    data = read(integrity)
    assert statements(cgmes_tools.apply_difference_model(data, difference)) == statements(data)
    assert "Difference model model-2 is left out" in caplog.text


def test_value_of_an_object_that_the_model_does_not_have():
    """rdf:Description is the Type only of an object without a class, and goes with the difference model."""
    forward = RESISTANCE.replace("#_line", "#_unknown").format(2)
    full, difference = read(FULL), read(DIFFERENCE.format(old=1, new=2, reverse="", forward=forward))
    data = cgmes_tools.apply_difference_model(full, difference)
    assert [row for row in objects(data) if row not in objects(full)] == [("unknown", "ACLineSegment.r", "2", ""),
                                                                          ("unknown", "Type", "Description", "")]
    assert objects(cgmes_tools.rollback_difference_model(data, difference)) == objects(full)


@pytest.mark.parametrize("flavor", FLAVORS)
def test_object_without_a_class(flavor):
    """An object that is an rdf:Description in the model has this Type as long as it has another statement."""
    old = FULL.replace("cim:ACLineSegment ", "rdf:Description ").replace("/cim:ACLineSegment>", "/rdf:Description>")
    removed = read(DIFFERENCE.format(old=1, new=2, reverse=RESISTANCE.format(1), forward=""))
    data = cgmes_tools.apply_difference_model(as_flavor(read(old), flavor), removed)
    assert [row[1:3] for row in objects(data) if row[0] == "line"] == [("IdentifiedObject.name", "L"), ("Type", "Description")]
    assert objects(cgmes_tools.rollback_difference_model(data, removed)) == objects(read(old))


# ── generate ──────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("flavor", ["pandas", "polars"])
@pytest.mark.parametrize("files", ENTSOE_FILES.values(), ids=ENTSOE_FILES)
def test_entsoe_files(files, flavor, parser_engine):
    """The changed model is the one that ENTSO-E publishes."""
    full, difference = (as_flavor(parse(path, engine=parser_engine), flavor) for path in files[:2])
    changed = cgmes_tools.apply_difference_model(full, difference)
    assert objects(cgmes_tools.rollback_difference_model(changed, difference)) == objects(full)
    if files[2]:
        assert objects(changed) == objects(parse(files[2], engine=parser_engine))
    # the statements that changed are those of the difference model
    removed, added = Counter(objects(full)) - Counter(objects(changed)), Counter(objects(changed)) - Counter(objects(full))
    expected = {row for row in objects(difference) if row[1:3] != ("Type", "Description")}
    in_both = {row[:3] for row in expected if row[3] == "reverseDifferences"} & {row[:3] for row in expected if row[3] == "forwardDifferences"}
    assert {(*row[:3], "reverseDifferences") for row in removed} | {(*row[:3], "forwardDifferences") for row in added} == \
        {row for row in expected if row[:3] not in in_both}


def test_entsoe_difference_model_with_a_wrong_profile(caplog):
    """ENTSO-E wrote two profile IRIs as one. A header ID without the profile is not enough."""
    full = parse(MICRO_GRID_BASE / "20171002T0930Z_1D_BE_TP_2.xml")
    difference = parse(MICRO_GRID_DIFFERENCE / "20171002T0930Z_1D_BE_TP_DIFF_6.xml")
    assert statements(cgmes_tools.apply_difference_model(full, difference)) == statements(full)
    assert "one of its profiles: http://iec.ch/TC57/61970-552/DifferenceModel/1http://entsoe.eu/CIM/Topology/4/1" in caplog.text


@pytest.mark.parametrize("flavor", FLAVORS)
def test_generate(flavor):
    """The generated difference model has the statements of the file, and gives the new data when it is applied."""
    old = read(FULL)
    new = cgmes_tools.apply_difference_model(old, read(SECOND))
    difference = cgmes_tools.generate_difference_model(as_flavor(old, flavor), as_flavor(new, flavor), {"Model.version": "5"})
    assert type(difference) is type(as_flavor(old, "pandas" if flavor == "duckdb" else flavor))
    generated = as_pandas(difference)
    assert objects(generated) == objects(read(SECOND))
    assert generated.INSTANCE_ID.nunique() == generated.ID[generated.VALUE == "Distribution"].nunique() == 3
    assert header(generated) == {"Model.version": "5", "Model.profile": PROFILE, "Model.Supersedes": "model-1"}
    assert objects(cgmes_tools.apply_difference_model(old, difference)) == objects(new)


def test_generate_from_a_changed_copy():
    """A copy with changes has the header of the old data: the difference model supersedes it. No change, no difference model."""
    data = read(FULL)
    difference = cgmes_tools.generate_difference_model(data, data.copy().set_value_at_key("ACLineSegment.r", "7"))
    assert header(difference)["Model.Supersedes"] == "model-1"
    assert [row[1:] for row in objects(difference)] == [
        ("ACLineSegment.r", "1", "reverseDifferences"), ("ACLineSegment.r", "7", "forwardDifferences"),
        ("Type", "Description", "forwardDifferences"), ("Type", "Description", "reverseDifferences")]
    assert cgmes_tools.generate_difference_model(data, data).empty


def test_generated_difference_models_are_a_chain():
    """Each has the header ID of its new version, so the next one finds it. The last version comes back with its header."""
    first = read(FULL)
    second = cgmes_tools.apply_difference_model(first, read(SECOND))
    third = cgmes_tools.apply_difference_model(second, read(THIRD))
    chain = pandas.concat([cgmes_tools.generate_difference_model(second, third), cgmes_tools.generate_difference_model(first, second)])
    assert statements(cgmes_tools.apply_difference_model(first, chain)) == statements(third)
    assert objects(cgmes_tools.rollback_difference_model(third, chain)) == objects(first)


def test_generate_compares_a_model_only_with_its_own_old_version(caplog):
    """A new model with the profile of another one gives nothing. Files that were read again are found by the header ID."""
    other = FULL.replace("model-1", "model-9").replace(">Old<", ">Other<")
    difference = cgmes_tools.generate_difference_model(read(FULL), read(other, FULL.replace(">Old<", ">New<")))
    assert header(difference)["Model.Supersedes"] == "model-1"
    assert [row[2:] for row in objects(difference) if row[1] == "IdentifiedObject.name"] == [("New", "forwardDifferences"),
                                                                                            ("Old", "reverseDifferences")]
    assert "No difference model for the header model-9: the old data has 0 models" in caplog.text


@pytest.mark.parametrize("old_flavor, new_flavor", [("pandas", "polars"), ("polars", "pandas"), ("duckdb", "polars"), ("polars", "pyarrow")])
def test_generate_from_two_flavors(old_flavor, new_flavor):
    old = read(FULL)
    new = cgmes_tools.apply_difference_model(old, read(SECOND))
    difference = cgmes_tools.generate_difference_model(as_flavor(old, old_flavor), as_flavor(new, new_flavor))
    assert objects(difference) == objects(read(SECOND))


@pytest.mark.parametrize("flavor", FLAVORS)
def test_apply_a_difference_without_changes(flavor):
    data = read(FULL)
    difference = cgmes_tools.generate_difference_model(as_flavor(data, flavor), as_flavor(data, flavor))
    assert statements(cgmes_tools.apply_difference_model(as_flavor(data, flavor), difference)) == statements(data)


def test_generate_without_the_old_version(caplog):
    other = read(FULL.replace("model-1", "model-9").replace("CoreEquipment", "Operation"))
    assert cgmes_tools.generate_difference_model(read(FULL), other).empty
    assert "No difference model for the header model-9" in caplog.text


OPEN = '<{0} rdf:about="#_x"><cim:Switch.open>true</cim:Switch.open></{0}>'


@pytest.mark.parametrize("flavor", FLAVORS)
def test_class_and_description_of_one_object(flavor):
    """The class of an object can come from another element of the file than its other statements."""
    data = as_flavor(read(FULL), flavor)
    difference = read(DIFFERENCE.format(old=1, new=2, reverse="", forward=BREAKER.format("x", "X") + OPEN.format("rdf:Description")))
    applied = cgmes_tools.apply_difference_model(data, difference)
    assert [row[1:3] for row in objects(applied) if row[0] == "x"] == [("IdentifiedObject.name", "X"), ("Switch.open", "true"), ("Type", "Breaker")]
    assert objects(cgmes_tools.rollback_difference_model(applied, difference)) == objects(read(FULL))


@pytest.mark.parametrize("flavor", FLAVORS)
@pytest.mark.parametrize("old_class, new_class", [("rdf:Description", "cim:Breaker"), ("cim:Breaker", "rdf:Description")])
def test_object_gets_or_loses_its_class(flavor, old_class, new_class):
    old, new = (read(FULL.replace("</rdf:RDF>", OPEN.format(name) + "</rdf:RDF>")) for name in (old_class, new_class))
    difference = cgmes_tools.generate_difference_model(old, new)
    applied = cgmes_tools.apply_difference_model(as_flavor(old, flavor), difference)
    assert objects(applied) == objects(new)
    assert objects(cgmes_tools.rollback_difference_model(applied, difference)) == objects(old)


def test_removed_description_with_a_missing_value():
    data = read(FULL.replace("</rdf:RDF>", OPEN.format("rdf:Description") + "</rdf:RDF>"))
    data.loc[data.KEY == "Switch.open", "VALUE"] = None
    removed = read(DIFFERENCE.format(old=1, new=2, reverse=OPEN.format("rdf:Description").replace("true", ""), forward=""))
    assert not (cgmes_tools.apply_difference_model(data, removed).ID == "x").any()


def test_object_next_to_the_header_is_not_for_the_model(caplog):
    difference = read(SECOND.replace("</dm:DifferenceModel>", "</dm:DifferenceModel>" + BREAKER.format("next", "Next")))
    assert statements(read(exported_text(difference))) == statements(difference)
    applied = cgmes_tools.apply_difference_model(read(FULL), difference)
    assert objects(applied) == objects(cgmes_tools.apply_difference_model(read(FULL), read(SECOND)))
    assert not caplog.records


def test_header_with_a_second_type():
    old = read(FULL.replace("<md:FullModel", '<rdf:Description rdf:about="urn:uuid:model-1"/><md:FullModel'))
    difference = cgmes_tools.generate_difference_model(old, old.assign(VALUE=old.VALUE.replace({"L": "M"})))
    assert {row[2] for row in statements(difference) if row[1] == "Type" and not row[3]} == {"DifferenceModel"}


@pytest.mark.parametrize("flavor", FLAVORS)
def test_new_header_without_other_changes_is_a_version(flavor):
    """The next difference model supersedes its header ID."""
    first = read(FULL)
    second = first.assign(ID=first.ID.replace({"model-1": "model-2"}))
    third = second.assign(ID=second.ID.replace({"model-2": "model-3"}), VALUE=second.VALUE.replace({"L": "M"}))
    empty, last = (cgmes_tools.generate_difference_model(*versions) for versions in ((first, second), (second, third)))
    assert objects(empty) == []
    exported, = empty.export_to_cimxml(nested_graphs=True, export_type="xml_per_instance", export_to_memory=True)
    assert statements(parse(exported)) == statements(empty)
    chain = pandas.concat([last, empty], ignore_index=True)
    applied = cgmes_tools.apply_difference_model(as_flavor(first, flavor), chain)
    assert objects(applied) == objects(third)
    assert header(applied) == header(third) | {"Model.Supersedes": "model-2"}


def test_generated_files_with_the_same_header_id(tmp_path):
    """Files of different profiles can have the same header ID: each difference model is its own file."""
    old = read(FULL, FULL.replace("CoreEquipment", "Operation"))
    new = old.assign(ID=old.ID.replace({"model-1": "model-2"}), VALUE=old.VALUE.replace({"L": "M"}))
    difference = cgmes_tools.generate_difference_model(old, new, {"Model.version": 2})
    assert header(difference)["Model.version"] == "2"
    difference.export_to_cimxml(nested_graphs=True, export_type="xml_per_instance", export_base_path=str(tmp_path))
    assert len(list(tmp_path.iterdir())) == 2


# ── export ────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("schema", [None, "ENTSOE_CGMES_3_0_0_552_ED1", "ENTSOE_CGMES_3_0_0_552_ED2"])
@pytest.mark.parametrize("flavor", ["pandas", "polars"])
def test_export_and_read(flavor, schema, caplog):
    pytest.importorskip(flavor)
    rdf_map = getattr(export_schema.schemas, schema) if schema else None
    data = read(FULL, SECOND, return_type=flavor)
    files = data.export_to_cimxml(rdf_map=rdf_map, nested_graphs=True, export_type="xml_per_instance", export_to_memory=True)
    assert sorted(item.name for item in files) == ["0.xml", "1.xml"]
    assert statements(parse(files)) == statements(data)
    if schema:
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.mark.parametrize("schema, about", [("ENTSOE_CGMES_3_0_0_552_ED1", "#_"), ("ENTSOE_CGMES_3_0_0_552_ED2", "urn:uuid:")])
def test_exported_xml(schema, about):
    exported, = read(SECOND).export_to_cimxml(rdf_map=getattr(export_schema.schemas, schema), nested_graphs=True,
                                              export_type="xml_per_instance", export_to_memory=True)
    text = exported.getvalue().decode()
    assert text.count("<dm:DifferenceModel ") == text.count('<dm:forwardDifferences rdf:parseType="Statements">') == 1
    assert text.count(f'<rdf:Description rdf:about="{about}line">') == 2
    assert text.index("<dm:reverseDifferences") < text.index(">Old<") < text.index("<dm:forwardDifferences") < text.index(">New<")


@pytest.mark.parametrize("flavor", FLAVORS)
def test_export_difference_model(flavor, tmp_path):
    """One file for each difference model, the same as with nested_graphs=True. The other options are those of export_to_cimxml."""
    schema, difference = export_schema.schemas.ENTSOE_CGMES_3_0_0_552_ED1, read(SECOND, THIRD)
    files = cgmes_tools.export_difference_model(as_flavor(difference, flavor), schema, export_type="xml_per_instance", export_to_memory=True)
    assert [item.name for item in files] == ["0.xml", "1.xml"]
    assert [item.getvalue() for item in files] == [item.getvalue() for item in difference.export_to_cimxml(
        schema, nested_graphs=True, export_type="xml_per_instance", export_to_memory=True)]
    cgmes_tools.export_difference_model(as_flavor(difference, flavor), schema, export_base_path=str(tmp_path))
    assert statements(parse([str(path) for path in sorted(tmp_path.iterdir())])) == statements(difference)


@pytest.mark.parametrize("flavor", FLAVORS)
def test_export_only_difference_models(flavor, tmp_path):
    """Data that is no difference model file is refused before a file is written."""
    difference = read(SECOND).astype(object)
    graph_ID, = difference.VALUE[difference.KEY == "forwardDifferences"]
    graph_INSTANCE_ID, = difference.INSTANCE_ID[difference.ID == graph_ID]
    for data, error in [
            (read(FULL), "1 of 1 instances are no part of a difference model: 0.xml"),
            (read(FULL).query("KEY != 'label'").assign(INSTANCE_ID="own"), "1 of 1 instances are no part of a difference model: own"),
            (read(SECOND, FULL), "1 of 4 instances are no part of a difference model: 1.xml"),
            (difference[difference.INSTANCE_ID != graph_INSTANCE_ID], "model-2: the data does not have its statements: forwardDifferences"),
            (difference[~difference.KEY.isin(GRAPH_KEYS)], "model-2: the data does not have its statements: the header refers to none")]:
        with pytest.raises(ValueError, match=error):
            cgmes_tools.export_difference_model(as_flavor(data, flavor), export_base_path=str(tmp_path))
    assert not list(tmp_path.iterdir())


def test_export_no_difference(caplog):
    """Two equal versions have no difference model: no file, and a warning."""
    assert cgmes_tools.export_difference_model(cgmes_tools.generate_difference_model(read(FULL), read(FULL))) == []
    assert "The difference data is empty" in caplog.text


@pytest.mark.parametrize("flavor", ["pandas", "polars"])
def test_plain_export_writes_a_file_for_each_instance(flavor, monkeypatch):
    """Named graphs go inside a file only with nested_graphs=True, no other export searches for them."""
    pytest.importorskip(flavor)
    monkeypatch.delattr("triplets.export.get_graph_relations")
    exported = read(SECOND, return_type=flavor).export_to_cimxml(
        rdf_map=export_schema.schemas.ENTSOE_CGMES_3_0_0_552_ED1, export_type="xml_per_instance", export_to_memory=True)
    assert [item.name for item in exported] == ["0.xml"] * 3
    assert not [item for item in exported if b"parseType" in item.getvalue()]


def exported_text(data, schema="ENTSOE_CGMES_3_0_0_552_ED1"):
    exported, = data.export_to_cimxml(rdf_map=getattr(export_schema.schemas, schema), nested_graphs=True,
                                      export_type="xml_per_instance", export_to_memory=True)
    return exported.getvalue().decode()


def test_export_an_object_with_two_elements():
    """One rdf:Description for each changed value: all of them go inside the property, nothing stays next to the header."""
    two = RESISTANCE.format(2) + RESISTANCE.format(5).replace("ACLineSegment.r>", "ACLineSegment.x>")
    typed = BREAKER.format("b", "B") + '<rdf:Description rdf:about="#_b"><cim:Switch.normalOpen>true</cim:Switch.normalOpen></rdf:Description>'
    for reverse, forward in ((two, ""), (RESISTANCE.format(1), typed)):
        data = read(DIFFERENCE.format(old=1, new=2, reverse=reverse, forward=forward))
        text = exported_text(data)
        assert text.index("</dm:DifferenceModel>") > text.rindex("<cim:") and text.count("<dm:DifferenceModel ") == 1
        assert statements(read(text)) == statements(data)


def test_export_two_headers():
    """One file with two difference models is one file again."""
    second_header = THIRD[THIRD.index("<dm:DifferenceModel"):THIRD.index("</rdf:RDF>")]
    data = read(SECOND.replace("</rdf:RDF>", second_header + "</rdf:RDF>"))
    assert data.INSTANCE_ID.nunique() == 5
    text = exported_text(data)
    assert text.count("<dm:DifferenceModel ") == 2 and sorted(objects(read(text))) == sorted(objects(data))
    applied = cgmes_tools.apply_difference_model(read(FULL), data)
    assert ("line", "ACLineSegment.r", "3", "") in statements(applied)


def test_statement_about_the_header_in_a_named_graph(caplog):
    """It is written again, and is not for the model: the header changes by its own values."""
    about = '<rdf:Description rdf:about="urn:uuid:model-2"><md:Model.version>9</md:Model.version></rdf:Description>'
    data = read(SECOND.replace("</dm:forward", about + "</dm:forward"))
    assert statements(read(exported_text(data))) == statements(data)
    assert header(cgmes_tools.apply_difference_model(read(FULL), data))["Model.version"] == "2"
    assert not caplog.records


@pytest.mark.parametrize("flavor", ["pandas", "polars"])
def test_export_with_categorical_ids(flavor):
    data = read(SECOND, return_type=flavor, categorical_columns=["ID", "KEY", "INSTANCE_ID"])
    assert statements(read(exported_text(data))) == statements(read(SECOND))


def test_export_writes_the_metadata_once():
    exported, = read(SECOND).export_to_cimxml(nested_graphs=True, export_type="xml_per_instance", export_to_memory=True)
    assert exported.getvalue().count(b"Distribution ") == exported.getvalue().count(b"NamespaceMap ") == 1


def test_export_uses_the_namespace_of_the_schema():
    """A KEY that the schema does not have gets the namespace of the class."""
    schema = json.loads(Path(export_schema.schemas.ENTSOE_CGMES_3_0_0_552_ED1).read_text())
    data = read(SECOND.replace("forwardDifferences", "Own.graph"), graph_keys=[*GRAPH_KEYS, "Own.graph"])
    assert "<dm:Own.graph " in exported_text(data)
    schema["EQ"]["Own.graph"] = {"type": "Attribute", "namespace": "http://iec.ch/TC57/CIM100#"}
    exported, = data.export_to_cimxml(rdf_map=schema, nested_graphs=True, export_type="xml_per_instance", export_to_memory=True)
    assert b"<cim:Own.graph " in exported.getvalue()


def test_export_a_property_that_occurs_twice():
    graph = '<dm:forwardDifferences rdf:parseType="Statements">' + BREAKER.format("more", "More") + "</dm:forwardDifferences>"
    data = read(SECOND.replace("<dm:reverse", graph + "<dm:reverse"))
    assert data.INSTANCE_ID.nunique() == 4
    assert statements(read(exported_text(data))) == statements(data)


def test_export_what_nquads_gives():
    """N-Quads state no type for an rdf:Description, also for one next to the header."""
    pytest.importorskip("polars")
    data = read(SECOND.replace("</rdf:RDF>", RESISTANCE.format(9) + "</rdf:RDF>"))
    nquads = data.export_to_nquads(rdf_map=export_schema.schemas.ENTSOE_CGMES_3_0_0_552_ED1, export_to_memory=True)
    from_nquads = read_nquads(nquads)
    assert {("model-2", KEY, KEY, "") for KEY in ("reverseDifferences", "forwardDifferences")} < set(statements(from_nquads))
    assert statements(read(exported_text(from_nquads))) == statements(data)


@pytest.mark.parametrize("flavor", ["pandas", "polars"])
def test_csv_and_excel_files_of_each_named_graph(flavor):
    pytest.importorskip(flavor)
    data = read(SECOND, return_type=flavor)
    names = {item.name for item in data.export_to_csv(export_to_memory=True)}
    assert {"0_DifferenceModel.csv", "0_forwardDifferences_Breaker.csv", "0_reverseDifferences_Breaker.csv"} <= names
    assert sorted(item.name for item in data.export_to_excel(export_to_memory=True)) == \
        ["0.xlsx", "0_forwardDifferences.xlsx", "0_reverseDifferences.xlsx"]


def test_export_a_header_that_the_schema_does_not_have(caplog):
    data = read(SECOND.replace("dm:DifferenceModel ", "dm:OtherModel ").replace("/dm:DifferenceModel", "/dm:OtherModel"))
    data.export_to_cimxml(rdf_map=export_schema.schemas.ENTSOE_CGMES_3_0_0_552_ED1, nested_graphs=True,
                          export_type="xml_per_instance", export_to_memory=True)
    assert "2 objects of its forwardDifferences are not exported" in caplog.text


def test_network_code_difference_set():
    """The header of the network codes: a DifferenceSet is the next version of a Dataset."""
    dataset = FULL.replace("</md:FullModel>", "<cim:identifier>model-1</cim:identifier><cim:replaces>model-0</cim:replaces></md:FullModel>")
    old = read(dataset).replace({"VALUE": {"FullModel": "Dataset"}, "KEY": {"Model.profile": "conformsTo", "Model.version": "version"}})
    difference = cgmes_tools.generate_difference_model(old, old.copy().set_value_at_key("ACLineSegment.r", "7"))
    keys = {(KEY, VALUE) for _, KEY, VALUE, _ in statements(difference)}
    assert {("Type", "DifferenceSet"), ("previousVersion", "model-1"), ("forwardDifference", "forwardDifference"),
            ("reverseDifference", "reverseDifference")} <= keys
    ID, = {ID for ID, _, VALUE, _ in statements(difference) if VALUE == "DifferenceSet"}
    assert {VALUE for _, KEY, VALUE, _ in statements(difference) if KEY == "identifier"} == {ID}      # its own ID, not the old one
    data = cgmes_tools.apply_difference_model(old, difference)
    assert ("line", "ACLineSegment.r", "7", "") in statements(data)
    assert objects(cgmes_tools.rollback_difference_model(data, difference)) == objects(old)
    exported = difference.export_to_cimxml(rdf_map=export_schema.schemas.ENTSOE_NC_2_5_0_552_ED2, nested_graphs=True,
                                           export_type="xml_per_instance", export_to_memory=True, export_undefined=True)
    assert len(exported) == 1 and statements(parse(exported)) == statements(difference)
    for flavor in ("pandas", "polars", "duckdb"):
        assert as_flavor(parse(exported), flavor).content_hash() == as_flavor(parse(exported), flavor).content_hash()


# ── cim-diff --output ─────────────────────────────────────────────────────────
SCHEMA = "ENTSOE_CGMES_3.0.0_552_ED1"
CHANGED = FULL.replace("ACLineSegment.r>1<", "ACLineSegment.r>2<").replace("_old", "_new")
SSH = FULL.replace("CoreEquipment", "SteadyStateHypothesis").replace("IdentifiedObject.name>Old</cim:IdentifiedObject.name", "Switch.open>true</cim:Switch.open")


@pytest.fixture
def cim_diff(tmp_path, monkeypatch, capsys):
    """Run cim-diff in an empty directory on the files *old* and *new* (XML text, or a list for a ZIP archive); gives the
    exit code and stderr."""
    from triplets.cli import cim_diff

    def run(old, new, *options):
        monkeypatch.chdir(tmp_path)
        paths = []
        for name, content in (("old", old), ("new", new)):
            paths.append(f"{name}.xml" if isinstance(content, str) else f"{name}.zip")
            if isinstance(content, str):
                Path(paths[-1]).write_text(content)
            else:
                with zipfile.ZipFile(paths[-1], "w") as archive:
                    for number, xml in enumerate(content):
                        archive.writestr(f"{number}.xml", xml)
        monkeypatch.setattr("sys.argv", ["cim-diff", *paths, *options])
        with pytest.raises(SystemExit) as stop:
            cim_diff.main()
        return stop.value.code, capsys.readouterr().err
    return run


@pytest.mark.parametrize("new_ID", ["model-1", "model-2"])
def test_cim_diff_writes_a_difference_model(cim_diff, caplog, new_ID):
    """One model in each file: compared whatever the headers refer to."""
    changed = CHANGED.replace("model-1", new_ID)
    assert cim_diff(FULL, changed, "-o", "diff.xml", "-r", SCHEMA)[0] == 1 and not caplog.text
    difference = parse("diff.xml")
    assert header(difference)["Model.Supersedes"] == "model-1"
    assert objects(cgmes_tools.apply_difference_model(read(FULL), difference)) == objects(read(changed))


def test_cim_diff_of_several_models(cim_diff):
    """A .zip archive has a file for each difference model, one XML file has no place for them."""
    old, new = [FULL, SSH], [CHANGED, SSH.replace("true", "false")]
    assert cim_diff(old, new, "-o", "diff.zip", "-r", SCHEMA)[0] == 1
    assert len(zipfile.ZipFile("diff.zip").namelist()) == 2
    assert objects(cgmes_tools.apply_difference_model(read(*old), parse("diff.zip"))) == objects(read(*new))
    code, error = cim_diff(old, new, "-o", "diff.xml", "-r", SCHEMA)
    assert code == 2 and "2 difference models" in error and not Path("diff.xml").exists()


def test_cim_diff_names_what_the_schema_does_not_have(cim_diff, caplog):
    assert cim_diff(FULL, CHANGED.replace("IdentifiedObject.name>Old</cim:IdentifiedObject.name", "Own.key>1</cim:Own.key"),
                    "-o", "diff.xml", "-r", SCHEMA)[0] == 1
    assert "1 triplets are not in diff.xml" in caplog.text and caplog.text.rstrip().endswith("value: Own.key")


def test_cim_diff_of_an_object_that_moved(cim_diff):
    """All models together have the same triplets, each model has a change."""
    breaker = BREAKER.format("old", "Old")
    first, second = FULL, FULL.replace("model-1", "model-2").replace(breaker, "")
    new = [first.replace(breaker, ""), second.replace("</rdf:RDF>", breaker + "</rdf:RDF>")]
    assert cim_diff([first, second], new, "-o", "diff.zip", "-r", SCHEMA)[0] == 1
    assert len(zipfile.ZipFile("diff.zip").namelist()) == 2


def test_cim_diff_of_different_profiles(cim_diff, caplog):
    assert cim_diff(FULL, CHANGED.replace("CoreEquipment", "Operation"), "-o", "diff.xml", "-r", SCHEMA)[0] == 1
    assert "no profile in common" in caplog.text


def test_cim_diff_of_two_difference_files(cim_diff):
    """The new IDs of the named graphs are no difference."""
    assert cim_diff(SECOND, SECOND)[0] == 0
    assert cim_diff(SECOND, SECOND.replace(">New<", ">Newer<"))[0] == 1
    empty = '<dm:preconditions rdf:parseType="Statements"/>'
    assert cim_diff(SECOND, SECOND.replace("</dm:DifferenceModel>", empty + "</dm:DifferenceModel>"))[0] == 1


def test_cim_diff_without_changes_writes_nothing(cim_diff):
    assert cim_diff(FULL, FULL, "-o", "diff.xml", "-r", SCHEMA)[0] == 0
    assert not Path("diff.xml").exists()


@pytest.mark.parametrize("old, new, options, message", [
    (FULL, CHANGED, [], "--output needs --rdf-map"),
    (FULL, CHANGED, ["-r", SCHEMA, "-ex", "Breaker"], "do not go with --output"),
    (FULL, CHANGED, ["-r", "missing.json"], "No such file"),
    (FULL, CHANGED, ["-r", "ENTSOE_NC_2.5.0_552_ED1"], "does not have the class of the difference model header"),
    (FULL, FULL.replace("version>1<", "version>2<"), ["-r", SCHEMA], "only header values differ"),
    ([FULL, SSH], [CHANGED.replace("model-1", "model-2"), SSH], ["-r", SCHEMA], "no changed model is a version"),
], ids=["no_schema", "filtered", "schema_not_found", "schema_without_the_header", "only_header_values", "no_old_version"])
def test_cim_diff_output_errors(cim_diff, old, new, options, message):
    code, error = cim_diff(old, new, "-o", "diff.xml", *options)
    assert code == 2 and message in error and not Path("diff.xml").exists()
