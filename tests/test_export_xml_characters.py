"""Characters of an ID or a VALUE that XML escapes or cannot hold, the same on every CIM XML engine."""
import io

import pandas
import pytest

from triplets import export, parser

CIM, RDF = "http://iec.ch/TC57/CIM100#", "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
RDF_MAP = {
    "ProfileNamespaceMap": {"cim": CIM, "rdf": RDF},
    "Line": {"type": "Class", "namespace": CIM, "attrib": {"attribute": f"{{{RDF}}}ID", "value_prefix": "_"}},
    "name": {"type": "Attribute", "namespace": CIM},
    "Line.Region": {"type": "Association", "namespace": CIM,
                    "attrib": {"attribute": f"{{{RDF}}}resource", "value_prefix": "#_"}},
}
ENGINES = ["python_lxml", "cython_pugixml"]
PARSERS = ["python_lxml_pandas", "python_lxml_arrow", "cython_pugixml_arrow"]
FORBIDDEN = [chr(code) for code in range(0x20) if chr(code) not in "\t\n\r"] + ["\ufffe", "\uffff"]


def engine_or_skip(get, name):
    try:
        get(name)
    except Exception as error:      # extension not built in this environment
        pytest.skip(f"{name} not available: {error}")
    return name


def cimxml(engine, object_id="line", key="name", value="L1", type_name="Line", **options):
    """The file of one Line with one more row."""
    engine_or_skip(export.get_cimxml_engine, engine)
    data = pandas.DataFrame([(object_id, "Type", type_name, "i"), (object_id, key, value, "i")],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    file_object, = export.export_to_cimxml(data, **{"rdf_map": RDF_MAP, "engine": engine, "export_to_memory": True,
                                                    "export_type": "xml_per_instance", **options})
    return file_object


@pytest.mark.parametrize("parse_engine", PARSERS)
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("key", ["name", "Line.Region", "undefined"])
def test_line_ends_and_tabs_read_back(engine, key, parse_engine):
    engine_or_skip(parser.get_engine, parse_engine)
    value = "a\r\nb\rc\nd\te \uffee\u00ef\U0001ffff"
    file_object = cimxml(engine, object_id="x\r\n\ty", key=key, value=value, export_undefined=True)
    data = parser.parse(file_object, engine=parse_engine, return_type="pandas")
    row, = data[data["KEY"] == key][["ID", "VALUE"]].itertuples(index=False, name=None)
    assert row == ("x\r\n\ty", value)


@pytest.mark.parametrize("engine", ENGINES)
def test_carriage_return_is_a_character_reference(engine):
    assert b">a&#13;\nb</cim:name>" in cimxml(engine, value="a\r\nb").getvalue()


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("character", FORBIDDEN, ids=ascii)
@pytest.mark.parametrize("where", [{"object_id": "a{}b"}, {"value": "a{}b"}, {"key": "Line.Region", "value": "a{}b"},
                                   {"key": "undefined", "value": "a{}b"}, {"comment": "a{}b"},
                                   {"type_name": "a{}b"}, {"key": "a{}b"}],
                         ids=["ID", "text", "reference", "undefined KEY", "comment", "class", "KEY"])
def test_character_xml_cannot_hold_raises(engine, character, where):
    with pytest.raises(ValueError):
        cimxml(engine, export_undefined=True, **{name: text.format(character) for name, text in where.items()})


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("name", ["n m", "1a", "a:b", "a>b", "{a}b", ""])
@pytest.mark.parametrize("where", ["key", "type_name"])
def test_undefined_name_that_is_no_xml_name_raises(engine, name, where):
    with pytest.raises(ValueError, match="tag name"):
        cimxml(engine, export_undefined=True, **{where: name})


@pytest.mark.parametrize("engine", ENGINES)
def test_default_namespace_of_the_source_is_the_xmlns_of_the_root(engine):
    """The parsers write the default namespace as the KEY "" of the NamespaceMap object."""
    engine_or_skip(export.get_cimxml_engine, engine)
    source = io.BytesIO(f'''<rdf:RDF xmlns="{CIM}" xmlns:rdf="{RDF}">
        <Line rdf:about="urn:uuid:line"><name>L1</name></Line></rdf:RDF>'''.encode())
    source.name = "default.xml"
    data = parser.parse(source)
    assert data.loc[data["KEY"] == "", "VALUE"].tolist() == [CIM]
    file_object, = export.export_to_cimxml(data, export_undefined=True, engine=engine, export_to_memory=True,
                                           export_type="xml_per_instance")
    data = parser.parse(file_object, engine="python_lxml_pandas")
    assert data.loc[data["KEY"] == "", "VALUE"].tolist() == [CIM]


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("namespace", ["", "http://a\x01#"])
def test_undefined_namespace_xml_cannot_hold_raises(engine, namespace):
    with pytest.raises(ValueError):
        cimxml(engine, key="undefined", export_undefined=True, undefined_namespace=namespace)


def test_compiled_engine_names_the_row():
    with pytest.raises(ValueError, match=r"VALUE 'a\\x01b' \(ID 'line', KEY 'name'\)"):
        cimxml("cython_pugixml", value="a\x01b")


@pytest.mark.parametrize("engine", ENGINES)
def test_row_that_is_not_written_is_not_checked(engine):
    """An undefined KEY and a row without a Type row are dropped, whatever their VALUE."""
    assert b"undefined" not in cimxml(engine, key="undefined", value="a\x01b").getvalue()


@pytest.mark.parametrize("engine", ENGINES)
def test_comment_line_ends(engine):
    """A comment holds no character reference: its line ends read as line feeds."""
    from lxml import etree
    root = etree.fromstring(cimxml(engine, comment="a\r\nb").getvalue())
    assert root.getprevious().text == "a\nb"
