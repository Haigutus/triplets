"""parse() of Turtle, TriG, N-Triples and N-Quads files: the rows and names of RDF/XML, one instance for each graph."""
import io
import zipfile

import pandas
import pytest

import triplets
from triplets import cgmes_tools
from triplets.parser import parse, parse_batches, read_nquads
from triplets.parser.turtle import CONTEXT_FIELDS

pytest.importorskip("pyarrow")
pytest.importorskip("triplets.parser.cython_serd_arrow")

COLUMNS = ["ID", "KEY", "VALUE"]
LINE, TERMINAL = "11111111-2222-3333-4444-555555555555", "99999999-8888-7777-6666-555555555555"
XML = f"""<?xml version="1.0" encoding="UTF-8"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns:cim="http://iec.ch/TC57/CIM100#">
  <cim:ACLineSegment rdf:about="urn:uuid:{LINE}">
    <cim:IdentifiedObject.name>Tartu "110" - Valga</cim:IdentifiedObject.name>
    <cim:ACLineSegment.r>01.50</cim:ACLineSegment.r>
  </cim:ACLineSegment>
  <cim:Terminal rdf:about="#_{TERMINAL}">
    <cim:Terminal.ConductingEquipment rdf:resource="#_{LINE}"/>
    <cim:Terminal.phases rdf:resource="http://iec.ch/TC57/CIM100#PhaseCode.ABC"/>
    <cim:Terminal.document rdf:resource="http://example.org/documents/1"/>
  </cim:Terminal>
</rdf:RDF>"""
PREFIXES = "@prefix cim: <http://iec.ch/TC57/CIM100#> .\n@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .\n"
STATEMENTS = f"""<urn:uuid:{LINE}> a cim:ACLineSegment ;
    cim:IdentifiedObject.name "Tartu \\"110\\" - Valga"@et ;
    cim:ACLineSegment.r "01.50"^^xsd:float .
<#_{TERMINAL}> a cim:Terminal ;
    cim:Terminal.ConductingEquipment <#_{LINE}> ;
    cim:Terminal.phases cim:PhaseCode.ABC ;
    cim:Terminal.document <http://example.org/documents/1> .
"""
LINES = f"""<urn:uuid:{LINE}> <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> <http://iec.ch/TC57/CIM100#ACLineSegment> GRAPH.
<urn:uuid:{LINE}> <http://iec.ch/TC57/CIM100#IdentifiedObject.name> "Tartu \\"110\\" - Valga"@et GRAPH.
<urn:uuid:{LINE}> <http://iec.ch/TC57/CIM100#ACLineSegment.r> "01.50"^^<http://www.w3.org/2001/XMLSchema#float> GRAPH.
<urn:uuid:{TERMINAL}> <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> <http://iec.ch/TC57/CIM100#Terminal> GRAPH.
<urn:uuid:{TERMINAL}> <http://iec.ch/TC57/CIM100#Terminal.ConductingEquipment> <urn:uuid:{LINE}> GRAPH.
<urn:uuid:{TERMINAL}> <http://iec.ch/TC57/CIM100#Terminal.phases> <http://iec.ch/TC57/CIM100#PhaseCode.ABC> GRAPH.
<urn:uuid:{TERMINAL}> <http://iec.ch/TC57/CIM100#Terminal.document> <http://example.org/documents/1> GRAPH.
"""
FILES = {"model.ttl": PREFIXES + STATEMENTS, "model.TRIG": PREFIXES + STATEMENTS, "model.nt": LINES.replace("GRAPH", ""),
         "model.nq": LINES.replace("GRAPH", "<urn:uuid:model-1> ")}
METADATA = ["Distribution", "NamespaceMap"]


def file(name, text):
    content = io.BytesIO(text if isinstance(text, bytes) else text.encode())
    content.name = name
    return content


def texts(data):
    """*data* of any flavor as a pandas table of texts."""
    data = data.to_pandas() if hasattr(data, "to_pandas") else data
    return data.astype(object)


def model(data):
    """The rows without the objects that the parser adds."""
    data = texts(data)
    added = data.loc[(data["KEY"] == "Type") & data["VALUE"].isin([*METADATA, "Graph"]), "ID"]
    return sorted(data.loc[~data["ID"].isin(added), COLUMNS].itertuples(index=False, name=None))


def types(data):
    """{INSTANCE_ID: its (ID, Type) without the objects for the file}"""
    data = texts(data)
    rows = data[(data["KEY"] == "Type") & ~data["VALUE"].isin(METADATA)]
    return {INSTANCE_ID: sorted(zip(graph["ID"], graph["VALUE"])) for INSTANCE_ID, graph in rows.groupby("INSTANCE_ID")}


@pytest.mark.parametrize("return_type", ["pandas", "polars", "arrow"])
@pytest.mark.parametrize("name", FILES)
def test_same_rows_as_rdf_xml(name, return_type):
    if return_type == "polars":
        pytest.importorskip("polars")
    expected, data = (parse(source, return_type=return_type) for source in (file("model.xml", XML), file(name, FILES[name])))
    assert model(data) == model(expected) and len(model(data)) == 7
    if return_type == "arrow":
        assert data.schema == expected.schema


@pytest.mark.parametrize("engine", ["python_lxml_pandas", "python_lxml_arrow", "cython_pugixml_arrow"])
@pytest.mark.parametrize("max_workers", [None, 4])
def test_files_of_both_kinds_in_one_call(engine, max_workers):
    if not triplets.parser._REGISTRY.available(engine):
        pytest.skip("the engine is not installed")
    sources = [file("model.xml", XML), *(file(name, text) for name, text in FILES.items()), file("last.xml", XML)]
    data = parse(sources, engine=engine, max_workers=max_workers)
    assert model(data) == sorted(6 * model(parse(sources[0])))
    assert data["INSTANCE_ID"].nunique() == 6 and list(data.columns) == [*COLUMNS, "INSTANCE_ID"]
    labels = texts(data)[data["KEY"] == "label"]["VALUE"]
    assert labels.tolist() == ["model.xml", *FILES, "last.xml"]


@pytest.mark.parametrize("literal", ["<urn:uuid:a>", "_:b1", "http://a.org/x#Kind.value", "urn:uuid:a", '"quoted"', "a%20b", "#_a", " a\n", ""])
def test_a_literal_stays_as_written(literal):
    written = literal.replace('"', '\\"').replace("\n", "\\n")
    data = parse(file("a.nt", f'<urn:uuid:x> <http://a.org/x#name> "{written}" .\n'))
    assert texts(data)[data["KEY"] == "name"]["VALUE"].tolist() == [literal]


def test_what_the_parser_adds():
    """The same objects as from RDF/XML: the names of the file, its prefixes and its base."""
    data = texts(parse(file("folder/model.ttl", "@base <http://a.org/model> .\n@prefix : <http://a.org/none#> .\n" + PREFIXES + "<#line> a cim:Line .")))
    added = {name: dict(rows[["KEY", "VALUE"]].values.tolist()) for ID, rows in data.groupby("ID", sort=False)
             for name in rows.loc[rows["KEY"] == "Type", "VALUE"]}
    assert added["Distribution"] == {"Type": "Distribution", "label": "folder/model.ttl", "fileName": "model.ttl"}
    assert added["NamespaceMap"] == {"Type": "NamespaceMap", "": "http://a.org/none#", "cim": "http://iec.ch/TC57/CIM100#",
                                     "xsd": "http://www.w3.org/2001/XMLSchema#", "xml_base": "http://a.org/model"}
    assert data.loc[data["VALUE"] == "Line", "ID"].tolist() == ["http://a.org/model#line"]
    assert data["INSTANCE_ID"].nunique() == 1


@pytest.mark.parametrize("name, text", [("a.ttl", ""), ("a.trig", "# nothing"), ("a.nt", ""), ("a.nq", "\n")])
def test_file_without_statements(name, text):
    data = texts(parse(file(name, text)))
    assert data.loc[data["KEY"] == "Type", "VALUE"].tolist() == METADATA and data["INSTANCE_ID"].nunique() == 1


GRAPHS = PREFIXES + """@prefix md: <http://iec.ch/TC57/61970-552/ModelDescription/1#> .
<urn:uuid:catalog> a cim:Catalog ; cim:Catalog.model <urn:uuid:model-1> , <http://a.org/graphs#two> , _:three .
<urn:uuid:model-1> { <urn:uuid:model-1> a md:FullModel . <urn:uuid:line> a cim:Line }
GRAPH <http://a.org/graphs#two> { <urn:uuid:line> cim:Line.length 2 . <http://a.org/graphs#two> cim:created "today" }
_:three { <urn:uuid:line> cim:Line.length 3 }
<urn:uuid:model-1> { <urn:uuid:line> cim:Line.length 1 }
"""


def test_each_graph_is_an_instance():
    data = texts(parse(file("graphs.trig", GRAPHS)))
    assert data["INSTANCE_ID"].nunique() == 4
    assert data.loc[data["KEY"] == "label", "INSTANCE_ID"].nunique() == 4
    lengths = data[data["KEY"] == "Line.length"].set_index("VALUE")["INSTANCE_ID"]
    root, = set(data["INSTANCE_ID"]) - set(lengths)
    models = data[data["KEY"] == "Catalog.model"]
    assert models["INSTANCE_ID"].tolist() == 3 * [root]
    found, names = types(data), dict(zip("123", models["VALUE"]))
    assert names["1"] == "model-1" and names["2"] == "http://a.org/graphs#two"      # the reference is the ID, not only its last part
    assert found == {root: [("catalog", "Catalog")],
                     lengths["1"]: [("line", "Line"), ("model-1", "FullModel")],    # the header has the name of the graph
                     lengths["2"]: [(names["2"], "Graph")],
                     lengths["3"]: [(names["3"], "Graph")]}


def test_graphs_of_nquads():
    """No instance for the default graph when all statements are in named graphs."""
    data = texts(parse(file("model.nq", FILES["model.nq"])))
    assert data["INSTANCE_ID"].nunique() == 1 and "model-1" not in set(data["INSTANCE_ID"])
    assert data.loc[data["VALUE"] == "Graph", "ID"].tolist() == ["model-1"]


def test_nquads_export_reads_back(tmp_path):
    """read_nquads gives the INSTANCE_IDs back, parse makes new ones and keeps the old as the ID of the Graph."""
    data = parse([file("one.xml", XML), file("two.xml", XML)])
    data.export_to_nquads(str(tmp_path / "data.nq"))
    parsed, same = texts(parse(str(tmp_path / "data.nq"))), texts(read_nquads(tmp_path / "data.nq"))
    assert set(same["INSTANCE_ID"]) == set(data["INSTANCE_ID"].astype(str)) == set(parsed.loc[parsed["VALUE"] == "Graph", "ID"])
    assert set(parsed["INSTANCE_ID"]).isdisjoint(same["INSTANCE_ID"]) and parsed["INSTANCE_ID"].nunique() == 2
    assert model(parsed) == model(same)


DIFFERENCE_XML = """<?xml version="1.0" encoding="UTF-8"?><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
 xmlns:cim="http://iec.ch/TC57/CIM100#" xmlns:md="http://iec.ch/TC57/61970-552/ModelDescription/1#"
 xmlns:dm="http://iec.ch/TC57/61970-552/DifferenceModel/1#">
<dm:DifferenceModel rdf:about="urn:uuid:model-2"><md:Model.profile>EQ</md:Model.profile><md:Model.Supersedes rdf:resource="urn:uuid:model-1"/>
<dm:reverseDifferences rdf:parseType="Statements"><rdf:Description rdf:about="urn:uuid:line"><cim:Line.length>1</cim:Line.length></rdf:Description></dm:reverseDifferences>
<dm:forwardDifferences rdf:parseType="Statements"><rdf:Description rdf:about="urn:uuid:line"><cim:Line.length>2</cim:Line.length></rdf:Description></dm:forwardDifferences>
</dm:DifferenceModel></rdf:RDF>"""
DIFFERENCE_TRIG = PREFIXES + """@prefix md: <http://iec.ch/TC57/61970-552/ModelDescription/1#> .
@prefix dm: <http://iec.ch/TC57/61970-552/DifferenceModel/1#> .
<urn:uuid:model-2> a dm:DifferenceModel ; md:Model.profile "EQ" ; md:Model.Supersedes <urn:uuid:model-1> ;
  dm:reverseDifferences <urn:uuid:reverse> ; dm:forwardDifferences <urn:uuid:forward> .
GRAPH <urn:uuid:reverse> { <urn:uuid:line> cim:Line.length "1" }
GRAPH <urn:uuid:forward> { <urn:uuid:line> cim:Line.length "2" }
"""
FULL_TRIG = PREFIXES + """@prefix md: <http://iec.ch/TC57/61970-552/ModelDescription/1#> .
GRAPH <urn:uuid:model-1> { <urn:uuid:model-1> a md:FullModel ; md:Model.profile "EQ" . <urn:uuid:line> a cim:Line ; cim:Line.length "1" }
"""


REVERSE = """GRAPH <urn:uuid:reverse> { <urn:uuid:line> cim:Line.length "1" }"""


@pytest.mark.parametrize("flavor", ["pandas", "polars"])
@pytest.mark.parametrize("files", [
    pytest.param([DIFFERENCE_TRIG], id="one file"),
    pytest.param([DIFFERENCE_TRIG.replace(REVERSE, ""), PREFIXES + REVERSE], id="a graph in its own file"),
    pytest.param([DIFFERENCE_TRIG.replace(REVERSE, REVERSE.replace("{", "{ <urn:uuid:reverse> a <http://www.w3.org/ns/prov#Entity> ."))],
                 id="a graph with its own Type"),
    pytest.param([DIFFERENCE_TRIG + "<urn:uuid:reverse> a <http://www.w3.org/ns/prov#Entity> ."], id="a graph that the header describes"),
    pytest.param([DIFFERENCE_TRIG + "<urn:uuid:model-2> dm:preconditions <urn:uuid:none> ."], id="preconditions without statements")])
def test_difference_model(files, flavor, caplog):
    """The KEY in the header finds the graph, so a difference model is applied and written like the CIM XML one."""
    if flavor == "polars":
        pytest.importorskip("polars")
    difference = parse([file(f"{number}.trig", text) for number, text in enumerate(files)], return_type=flavor)
    full, from_xml = parse(file("full.trig", FULL_TRIG)), parse(file("difference.xml", DIFFERENCE_XML))
    changed = model(cgmes_tools.apply_difference_model(full, difference))
    line = [row for row in changed if row[0] == "line"]
    assert line == [row for row in model(cgmes_tools.apply_difference_model(full, from_xml)) if row[0] == "line"]
    assert ("line", "Line.length", "2") in line and ("line", "Line.length", "1") not in line
    exported = difference.export_to_cimxml(export_to_memory=True, export_type="xml_per_instance")
    assert len(exported) == 1
    assert sum(types(parse(exported)).values(), []).count(("line", "Description")) == 2
    assert not [record for record in caplog.records if "No rdf_map" not in record.message]


def test_difference_model_without_its_statements(caplog):
    """A graph without statements is not in the file: the model stays as it is."""
    full = parse(file("full.trig", FULL_TRIG))
    for text in (DIFFERENCE_TRIG.replace(REVERSE, ""), DIFFERENCE_TRIG.replace(REVERSE, "GRAPH <urn:uuid:reverse> { }")):
        caplog.clear()
        assert model(cgmes_tools.apply_difference_model(full, parse(file("a.trig", text)))) == model(full)
        assert "model-2 is left out: the data does not have its statements: reverseDifferences" in caplog.text
        only_added = text.replace("dm:reverseDifferences <urn:uuid:reverse> ;", "")
        assert ("line", "Line.length", "2") in model(cgmes_tools.apply_difference_model(full, parse(file("a.trig", only_added))))


def test_difference_model_after_export_to_nquads():
    """The graphs have the name of the INSTANCE_ID there, so the graph of a Statements object has two names."""
    from_xml, full = parse(file("difference.xml", DIFFERENCE_XML)), parse(file("full.trig", FULL_TRIG))
    from_nquads = parse(file("difference.nq", from_xml.export_to_nquads(export_to_memory=True).getvalue()))
    assert from_nquads["INSTANCE_ID"].nunique() == 3 and (texts(from_nquads)["VALUE"] == "Graph").sum() == 3
    changed = [sorted(texts(cgmes_tools.apply_difference_model(full, difference))[COLUMNS].itertuples(index=False, name=None))
               for difference in (from_xml, from_nquads)]
    assert changed[0] == changed[1]


def test_content_hash_leaves_out_the_graph_object():
    named = parse(file("a.trig", "GRAPH <urn:uuid:g> { " + LINES.replace("GRAPH", "") + "}"))
    assert named.content_hash() == parse(file("a.nt", LINES.replace("GRAPH", ""))).content_hash()


@pytest.mark.parametrize("engine", ["pandas", "polars", "duckdb", "pyshacl"])
def test_shacl_does_not_see_the_graph_object(engine, tmp_path):
    """An object that the parser adds is not validated. One with other statements is data."""
    pytest.importorskip("rdflib")
    pytest.importorskip(engine)
    shapes = """@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
        @prefix cim: <http://iec.ch/TC57/CIM100#> .
        <http://a.org/Shape> a sh:NodeShape ; sh:targetSubjectsOf rdf:type ; sh:property [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] ."""
    (tmp_path / "shapes.ttl").write_text(shapes)
    graph = PREFIXES + "GRAPH <urn:uuid:g> { <urn:uuid:a> a cim:Line ; cim:IdentifiedObject.name 'a' . MORE }"
    for more, found in (("", []), ("<urn:uuid:g> cim:IdentifiedObject.description 'b' .", ["g"])):
        data = parse(file("a.trig", graph.replace("MORE", more)))
        findings = triplets.validation.shacl.validate(data, tmp_path / "shapes.ttl", engine=engine)
        assert texts(findings)["ID"].tolist() == found


@pytest.mark.parametrize("return_type", ["pandas", "polars", "arrow"])
def test_context(return_type, caplog):
    if return_type == "polars":
        pytest.importorskip("polars")
    text = PREFIXES + '<urn:uuid:a> a cim:Line ; cim:length 5 ; cim:name "a"@en ; cim:other [ cim:name "b" ] .'
    data = parse(file("a.ttl", text), return_type=return_type, context=True)
    rows = data.to_pylist() if return_type == "arrow" else data.to_dicts() if return_type == "polars" else data.to_dict("records")
    contexts = {row["KEY"] + " " + row["VALUE"][:3]: row["CONTEXT"] and tuple(row["CONTEXT"][field] for field in CONTEXT_FIELDS)
                for row in rows if row["VALUE"] and row["KEY"] in ("Type", "length", "name", "other")}
    other, = (row["VALUE"] for row in rows if row["KEY"] == "other")
    assert contexts == {"Type Dis": None, "Type Nam": None, "Type Lin": ("iri", None, None), "name a": ("literal", None, "en"),
                        "length 5": ("literal", "http://www.w3.org/2001/XMLSchema#integer", None),
                        "other " + other[:3]: ("blank", None, None), "name b": ("literal", None, None)}
    assert "CONTEXT" not in caplog.text


@pytest.mark.parametrize("engine", ["python_lxml_pandas", "python_lxml_arrow", "auto"])
@pytest.mark.parametrize("return_type", ["pandas", "polars", "arrow"])
def test_context_with_rdf_xml(engine, return_type, caplog):
    """No CONTEXT for the rows of an RDF/XML file, and a warning."""
    if return_type == "polars":
        pytest.importorskip("polars")
    for sources in ([file("a.xml", XML)], [file("a.xml", XML), file("a.ttl", FILES["model.ttl"])], []):
        caplog.clear()
        data = parse(sources, engine=engine, return_type=return_type, context=True)
        frame = texts(data)
        assert list(frame.columns) == [*COLUMNS, "INSTANCE_ID", "CONTEXT"]
        assert frame["CONTEXT"].notna().sum() == 7 * (len(sources) - 1) if sources else frame.empty
        assert ("CONTEXT is empty for the RDF/XML files" in caplog.text) == bool(sources)


def test_full_iris():
    """local_resources=False: IDs and references are full IRIs from default_base, a KEY and a Type are names."""
    data = parse(file("a.ttl", PREFIXES + "<#a> a cim:Line ; cim:Line.kind cim:Kind.x ; cim:Line.to <b> , _:c ; cim:name '_:c' ."),
                 engine="python_lxml_arrow", local_resources=False, default_base="http://base.org/model")
    data = texts(data)
    rows = data[data["ID"] == "http://base.org/model#a"][["KEY", "VALUE"]].values.tolist()
    assert rows[:3] == [["Type", "Line"], ["Line.kind", "http://iec.ch/TC57/CIM100#Kind.x"], ["Line.to", "http://base.org/b"]]
    assert rows[3][1].endswith("c") and not rows[3][1].startswith("_:") and rows[4] == ["name", "_:c"]
    assert "xml_base" not in set(data["KEY"])                    # the file declares none


def test_options_of_the_rdf_xml_engines():
    """local_resources=False stops the compiled engine only at an RDF/XML file. No option of an engine changes the columns."""
    turtle, xml = (lambda: file("a.ttl", FILES["model.ttl"])), (lambda: file("a.xml", XML))
    engine = {"engine": "cython_pugixml_arrow", "local_resources": False}
    assert len(parse(turtle(), **engine)) == triplets.parser.parse_batches(turtle(), **engine).read_all().num_rows
    for read in (parse, lambda *files, **options: triplets.parser.parse_batches(*files, **options).read_all()):
        with pytest.raises(ValueError, match="local_resources=False is not supported"):
            read([turtle(), xml()], **engine)
    for options in ({"engine": "python_lxml_pandas", "categorical_columns": None}, {"categorical_columns": ["ID", "VALUE"]},
                    {"categorical_columns": ["ID", "VALUE"], "string_type": "large_utf8"}):
        assert parse(turtle(), **options).dtypes.tolist() == parse(xml(), **options).dtypes.tolist()


def test_reference_to_an_id_of_another_file():
    """An IRI that ends with #_… is an ID, not the name of a value."""
    base = PREFIXES + "@prefix b: <http://base.org/m#> . "
    data = parse([file("EQ.ttl", base + "b:_1 a cim:BaseVoltage ."),
                  file("TP.ttl", base + "b:_2 cim:Node.BaseVoltage b:_1 ; cim:Node.kind cim:Kind.a .")])
    assert model(data) == [("http://base.org/m#_1", "Type", "BaseVoltage"),
                           ("http://base.org/m#_2", "Node.BaseVoltage", "http://base.org/m#_1"),
                           ("http://base.org/m#_2", "Node.kind", "Kind.a")]


def test_escapes_of_an_iri_stay():
    """As in RDF/XML, also in the name of a graph."""
    data = parse(file("a.trig", PREFIXES + """<urn:uuid:a%20b> cim:Line.doc <http://a.org/a%20b.pdf> ; cim:Line.graph <http://a.org/g#c%20d> .
        <http://a.org/g#c%20d> { <urn:uuid:x> cim:Line.r 1 }"""))
    assert model(data) == [("a%20b", "Line.doc", "http://a.org/a%20b.pdf"), ("a%20b", "Line.graph", "http://a.org/g#c%20d"),
                           ("x", "Line.r", "1")]
    assert (texts(data)["ID"] == "http://a.org/g#c%20d").sum() == 1            # the object of the graph


def test_blank_nodes_of_two_files_are_not_the_same():
    data = texts(parse(2 * [file("a.ttl", '_:a <http://a.org#to> _:b . _:b <http://a.org#name> "b" .')]))
    to = data[data["KEY"] == "to"]
    assert to["VALUE"].tolist() == data[data["KEY"] == "name"]["ID"].tolist() and to["VALUE"].nunique() == 2


def test_zip(tmp_path):
    path = tmp_path / "models.zip"
    with zipfile.ZipFile(path, "w") as archive:
        for name, text in {"folder/model.xml": XML, **FILES, "readme.txt": ""}.items():
            archive.writestr(name, text)
    data = texts(parse(path))
    assert data["INSTANCE_ID"].nunique() == 5 and (data[data["KEY"] == "belongsToContainer"]["VALUE"] == "models.zip").sum() == 5
    assert [batch.num_rows > 7 for batch in parse_batches(path)] == 5 * [True]
    assert model(parse_batches(path, max_workers=2).read_all()) == model(data)


def test_duckdb(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    (tmp_path / "graphs.trig").write_text(GRAPHS)
    connection = duckdb.connect()
    connection.read_rdf([str(tmp_path / "graphs.trig")])
    assert connection.sql("SELECT count(DISTINCT INSTANCE_ID) FROM triplets").fetchall() == [(4,)]


def test_cim_xml_export_of_a_turtle_file():
    """The file is named .xml, and has the same rows."""
    exported, = parse(file("folder/SSH.ttl", FILES["model.ttl"])).export_to_cimxml(export_to_memory=True, export_type="xml_per_instance")
    assert exported.name == "folder/SSH.xml"
    assert model(parse(exported)) == model(parse(file("model.xml", XML)))


def test_wrong_file():
    """The error names the file, the line and the column."""
    with pytest.raises(ValueError, match=r"^folder/a\.trig: 2:\d+: "):
        parse(file("folder/a.trig", "<urn:a> <urn:b> <urn:c> .\n<urn:a> { <urn:a> <urn:b c> <urn:d> }"))
    with pytest.raises(ValueError, match="^a.trig: the graph <> has no name"):        # not a part of the default graph
        parse(file("a.trig", "<urn:a> <urn:b> 1 . <> { <urn:c> <urn:b> 2 }"))
    with pytest.raises(ValueError, match="serd would make them one"):
        parse(file("a.trig", "GRAPH <urn:g> { _:b1 <urn:a> 1 . _:B1 <urn:a> 2 }"))


QUAD = "<urn:x:a> <urn:x:b> <urn:x:c> <urn:x:g> .\n"


@pytest.mark.parametrize("text, statements", [
    ("}", 0), ('{"json": 1}', 0), ("foo " + QUAD, 0), (QUAD + "foo", 1), (QUAD + "\0\n" + QUAD, 1), (QUAD + "; .", 1),
    (QUAD.strip() + " foo bar\n" + QUAD, 1), (200 * QUAD + ")", 200)])
def test_text_in_nquads_that_starts_no_statement(text, statements):
    """The reader of serd for a whole file does not end here, or takes no notice of the text."""
    with pytest.raises(ValueError, match=f"^a.nq: no statement starts after statement {statements}$"):
        parse(file("a.nq", text))


@pytest.mark.parametrize("text", [QUAD.strip(), QUAD + "# end", "\ufeff" + QUAD + "\r\n \n", "#" * 4095 + "\n" + QUAD])
def test_end_of_nquads(text):
    assert model(parse(file("a.nq", text))) == [("urn:x:a", "b", "urn:x:c")]


@pytest.mark.parametrize("text", [rb'<urn:a> <urn:b> "\uD83D" .', b'<urn:a> <urn:b> "\xed\xa0\x80" .',
                                  b"@prefix a: <http://a.org/\xed\xa0\x80#> . <urn:a> <urn:b> 1 ."])
def test_text_that_is_not_utf8(text):
    """serd accepts it, and polars stops the program when it reads such a column."""
    with pytest.raises(ValueError, match="^a.ttl: "):
        parse(file("a.ttl", text))


def test_without_the_compiled_reader(monkeypatch):
    from triplets.parser import turtle
    monkeypatch.setitem(turtle._REGISTRY.modules, "cython_serd_arrow", ".no_such_module")
    monkeypatch.delitem(turtle._REGISTRY.loaded, "cython_serd_arrow", raising=False)
    with pytest.raises(ImportError, match="Build with"):
        parse(file("a.ttl", ""))


def test_sources_of_a_report_stay_rdf_xml():
    """find_all_xml without suffixes finds RDF/XML files only: the locations in a SARIF report need them."""
    sources = [file("a.xml", XML), file("a.ttl", "")]
    assert [source.name for source in triplets.parser.find_all_xml(sources)] == ["a.xml"]


def test_pandas_and_polars_readers():
    assert isinstance(pandas.read_RDF(file("a.ttl", FILES["model.ttl"])), pandas.DataFrame)
    polars = pytest.importorskip("polars")
    assert isinstance(polars.read_rdf(file("a.ttl", FILES["model.ttl"])), polars.DataFrame)
