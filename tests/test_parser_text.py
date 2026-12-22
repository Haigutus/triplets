"""Text and ID forms that every parser engine reads alike: CDATA, comments, processing instructions, DTD entities.

Not alike: white space alone between two comments, CDATA sections or processing instructions
(``a<!-- c --> <!-- d -->b``) — the compiled engine drops it, lxml keeps it."""
import io

import pytest

import triplets

ENGINES = ["cython_pugixml_arrow", "python_lxml_arrow", "python_lxml_pandas"]


def parse(body, engine, head="", name_rows=True):
    if engine != "python_lxml_pandas":
        pytest.importorskip("pyarrow")
    if engine == "cython_pugixml_arrow":
        pytest.importorskip("triplets.parser.cython_pugixml_arrow")
    source = io.BytesIO(f'''<?xml version="1.0" encoding="UTF-8"?>{head}
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns:cim="http://c#">{body}</rdf:RDF>'''.encode())
    source.name = "a.xml"
    data = triplets.parse(source, engine=engine)
    return data[data["KEY"].astype(str) == "name"] if name_rows else data


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("text, expected", [
    ("<![CDATA[A & B]]>", "A & B"),
    ("one <![CDATA[<two>]]> three", "one <two> three"),
    ("foo<!-- comment -->bar", "foobar"),
    ("foo<?pi x?>bar", "foobar"),
    ("<!-- comment -->", ""),
    ("plain &amp; simple", "plain & simple"),
    ("", ""),
])
def test_element_text(engine, text, expected):
    rows = parse(f'<cim:A rdf:ID="_a"><cim:name>{text}</cim:name></cim:A><cim:A rdf:ID="_b"><cim:name>next</cim:name></cim:A>', engine)
    assert [value or "" for value in rows["VALUE"]] == [expected, "next"]


@pytest.mark.parametrize("engine", ENGINES)
def test_processing_instruction_is_not_an_object_or_a_property(engine):
    rows = parse('<?pi x?><cim:A rdf:ID="_a"><?pi x?><cim:name>v</cim:name><?pi x?></cim:A><?pi x?>', engine)
    assert rows[["ID", "VALUE"]].astype(str).values.tolist() == [["a", "v"]]


ENTITIES = '<!DOCTYPE rdf:RDF [<!ENTITY ex "http://example.org/x/">]>'


@pytest.mark.parametrize("engine", ENGINES)
def test_dtd_entities_are_expanded(engine):
    assert parse('<cim:A rdf:about="&ex;a"><cim:name>&ex;</cim:name></cim:A>', engine, ENTITIES)[["ID", "VALUE"]].astype(
        str).values.tolist() == [["http://example.org/x/a", "http://example.org/x/"]]


@pytest.mark.parametrize("string_type", ["large_utf8", "utf8", "string_view"])
def test_compiled_engine_gives_one_schema(string_type):
    """A file with DTD entities, which lxml reads, joins the batches of the other files."""
    compiled = pytest.importorskip("triplets.parser.cython_pugixml_arrow")
    head = '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns:cim="http://c#">'
    body = head + '<cim:A rdf:ID="_a"><cim:name>v</cim:name></cim:A></rdf:RDF>'
    plain, entities = (compiled.load_rdf_to_dataframe(io.BytesIO(text.encode()), string_type=string_type)
                       for text in (body, ENTITIES + body))
    assert plain.schema.equals(entities.schema)


@pytest.mark.parametrize("engine", ENGINES)
def test_cdata_between_elements_is_no_row(engine):
    data = parse('<![CDATA[x]]><cim:A rdf:ID="_a"><![CDATA[x]]><cim:name>v</cim:name><![CDATA[x]]></cim:A><![CDATA[x]]>',
                 engine, name_rows=False)
    data = data[data["ID"].astype(str) == "a"]
    assert data[["KEY", "VALUE"]].astype(str).values.tolist() == [["Type", "A"], ["name", "v"]]


@pytest.mark.parametrize("engine", ENGINES)
def test_doctype_without_entities(engine):
    assert len(parse('<cim:A rdf:ID="_a"><cim:name>v</cim:name></cim:A>', engine, "<!DOCTYPE rdf:RDF>")) == 1
