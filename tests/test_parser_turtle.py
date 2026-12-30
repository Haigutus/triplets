"""triplets.parser.turtle: Turtle and N-Triples as a table with full IRIs and a CONTEXT, the same from both engines."""
import pandas
import pytest

import triplets
from triplets.parser.turtle import CONTEXT_FIELDS, _REGISTRY, read_statements

XSD = "http://www.w3.org/2001/XMLSchema#"
BASE = "file:///models/shapes.ttl"
TURTLE = """@prefix ex: <http://ex.org/#> .
@prefix : <http://ex.org/none#> .
ex:S a ex:Type , <#local> ;
    ex:text "a \\"b\\"\\n\\u00c4" , "a"@en-GB , '''long
text''' ;
    ex:number 5 , 1.0 , true , "x"^^ex:own ;
    ex:list ( ex:a [ ex:p "nested" ] ) ;
    ex:named _:other .
_:other :p <../up?q=1> .
"""


@pytest.fixture(params=["cython_serd_arrow", "python_rdflib"])
def engine(request):
    for library in _REGISTRY.requires[request.param]:
        pytest.importorskip(library)
    if not _REGISTRY.available(request.param):
        pytest.skip("the extension is not built")
    return request.param


def read(text, engine, syntax="turtle", blank_prefix="file1"):
    content = text if isinstance(text, bytes) else text.encode()
    return read_statements(content, syntax, BASE, blank_prefix, engine=engine)


def rows(table):
    """The rows as tuples, each blank node numbered in the order in which the rows name it."""
    listed = [column.to_numpy(object, na_value=None).tolist() for column in (table["ID"], table["KEY"], table["VALUE"])]
    contexts = [tuple(context[field] for field in CONTEXT_FIELDS) for context in table["CONTEXT"]]
    numbers = {}
    number = lambda text: f"_:{numbers.setdefault(text, len(numbers))}" if text.startswith("_:") else text  # noqa: E731
    return [(number(ID), KEY, number(VALUE), *context) for ID, KEY, VALUE, context in zip(*listed, contexts)]


def test_every_kind_of_term(engine):
    table, prefixes = read(TURTLE, engine)
    assert list(table.columns) == ["ID", "KEY", "VALUE", "INSTANCE_ID", "CONTEXT"]
    assert table["INSTANCE_ID"].nunique() == 1
    assert {prefix: str(prefixes[prefix]) for prefix in ("ex", "")} == {"ex": "http://ex.org/#", "": "http://ex.org/none#"}
    ex, iri, blank, rdf = "http://ex.org/#", ("iri", None, None), ("blank", None, None), "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
    found = rows(table)
    assert [row for row in found if row[0] == ex + "S" and row[3] != "blank"] == [
        (ex + "S", rdf + "type", ex + "Type", *iri),
        (ex + "S", rdf + "type", BASE + "#local", *iri),
        (ex + "S", ex + "text", 'a "b"\nÄ', "literal", None, None),
        (ex + "S", ex + "text", "a", "literal", None, "en-GB"),
        (ex + "S", ex + "text", "long\ntext", "literal", None, None),
        (ex + "S", ex + "number", "5", "literal", XSD + "integer", None),
        (ex + "S", ex + "number", "1.0", "literal", XSD + "decimal", None),
        (ex + "S", ex + "number", "true", "literal", XSD + "boolean", None),
        (ex + "S", ex + "number", "x", "literal", ex + "own", None)]
    stated = {(ID, KEY): (VALUE, kind) for ID, KEY, VALUE, kind, *_ in found}
    first, _ = stated[ex + "S", ex + "list"]
    second, _ = stated[first, rdf + "rest"]
    nested, _ = stated[second, rdf + "first"]
    named, _ = stated[ex + "S", ex + "named"]
    assert len({first, second, nested, named}) == 4 and all(ID.startswith("_:") for ID in (first, second, nested, named))
    assert stated[first, rdf + "first"] == (ex + "a", "iri") and stated[second, rdf + "rest"] == (rdf + "nil", "iri")
    assert stated[nested, ex + "p"] == ("nested", "literal")
    assert stated[named, "http://ex.org/none#p"] == ("file:///up?q=1", "iri")
    assert len(found) == 17


def test_ntriples(engine):
    table, _ = read('<http://a#1> <http://a#p> "x"@en .\n_:n <http://a#p> _:n .\n', engine, syntax="nt")
    assert rows(table) == [("http://a#1", "http://a#p", "x", "literal", None, "en"), ("_:0", "http://a#p", "_:0", "blank", None, None)]


@pytest.mark.parametrize("text", ["", "# only a comment\n", "@prefix ex: <http://ex.org/#> .", "\ufeff"])
def test_file_without_triples(engine, text):
    table, _ = read(text, engine)
    assert len(table) == 0 and list(table.columns) == ["ID", "KEY", "VALUE", "INSTANCE_ID", "CONTEXT"]


def test_file_from_windows(engine):
    """A BOM is not part of the text, and the line ends inside a VALUE stay."""
    table, _ = read('\ufeff<http://a#1> <http://a#p> """one\r\ntwo""" ;\r\n  <http://a#q> "x" .\r\n', engine)
    assert table["VALUE"].tolist() == ["one\r\ntwo", "x"]


@pytest.mark.parametrize("opened, closed", ["[]", "()"])
def test_nested_brackets(engine, opened, closed):
    depth = 100
    table, _ = read("<http://a> " + f"<http://b> {opened} " * depth + closed * depth + " ." if opened == "[" else
                    "<http://a> <http://b> " + f"{opened} " * depth + closed * depth + " .", engine)
    assert len(table) == (depth if opened == "[" else 2 * depth - 1)


def test_blank_nodes_of_two_files_are_not_the_same(engine):
    labels = [{ID for ID in read(TURTLE, engine, blank_prefix=prefix)[0]["ID"] if ID.startswith("_:")} for prefix in ("file1", "file2")]
    assert len(labels[0]) == len(labels[1]) == 4 and labels[0].isdisjoint(labels[1])


@pytest.mark.parametrize("engine", ["cython_serd_arrow"], indirect=True)
@pytest.mark.parametrize("text, reason", [
    (b"<http://a> <http://b>\n  <http://c d> .", r"^2:12: .*IRI"),
    (b'<http://a> <http://b> "x .', "^1:27: end of file in short string"),
    (b'<http://a> <http://b> "\xff" .', "^1:25: bad UTF-8"),
    (b"@prefix a: <http://a#> .\na:x a:y b:z .", "^the prefix of b:z is not declared"),
    (b"_:B1 <http://a> 1 . _:b1 <http://a> 2 .", "^blank nodes named as _:b1 and as _:B1"),
    (b"_:b1 <http://a> 1 . _:B1 <http://a> 2 .", "^blank nodes named as _:b1 and as _:B1"),
    (b"<http://a> <http://b> " + b"( " * 100_000, "^too many brackets inside each other"),
    (b"<http://a> <http://b> " + b"[ a " * 100_000, "^too many brackets inside each other"),
])
def test_wrong_file(engine, text, reason):
    """The reason, with line and column where serd gives them, and no crash."""
    with pytest.raises(ValueError, match=reason):
        read(text, engine)


@pytest.mark.parametrize("engine", ["cython_serd_arrow"], indirect=True)
def test_base_with_empty_authority_and_query(engine):
    """serd 0.32.10 writes one byte too many for such a base, which stops Python at some lengths. The fork has the fix."""
    for length in range(1, 65):
        table, _ = read(f"@base <{'a' * length}://?> .\n<http://a> <http://b> 1 .", engine)
        assert table["VALUE"].tolist() == ["1"]


@pytest.mark.parametrize("engine", ["cython_serd_arrow"], indirect=True)
def test_files_in_threads(engine):
    """The statements are read without the GIL: each file has its own columns."""
    from concurrent.futures import ThreadPoolExecutor
    texts = ["".join(f'<http://a#{file}-{row}> <http://a#p> "{file}" .\n' for row in range(5_000)) for file in range(16)]
    with ThreadPoolExecutor(8) as pool:
        tables = [*pool.map(lambda text: read(text, engine)[0], texts)]
    for file, table in enumerate(tables):
        assert table["VALUE"].unique().tolist() == [str(file)] and table["ID"].nunique() == 5_000


def test_columns_are_arrow():
    """From the compiled reader: what repeats is a dictionary, and CONTEXT a struct."""
    pyarrow = pytest.importorskip("pyarrow")
    reader = pytest.importorskip("triplets.parser.cython_serd_arrow")
    batch, _ = reader.read_statements(TURTLE.encode(), "turtle", BASE, "file1")
    batch.validate(full=True)
    names, text = pyarrow.dictionary(pyarrow.int32(), pyarrow.large_string()), pyarrow.large_string()
    assert [batch.schema.field(column).type for column in ("ID", "KEY", "VALUE")] == [text, names, text]
    assert [field.name for field in batch.schema.field("CONTEXT").type] == CONTEXT_FIELDS
    assert batch.column("CONTEXT").field(1).null_count == len(batch) - 4


def test_engine_is_listed():
    assert triplets.engines()["parser_turtle"]["engine"] in ("cython_serd_arrow", "python_rdflib", None)
