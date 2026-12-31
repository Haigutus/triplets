"""Arrow-ingest tests for the embedded qlever engine.

The index is built straight from Arrow columns through an injected parser
(_qlever_arrow_parser.cpp). The parity target is the N-Quads text path: the
same data indexed via export_to_nquads + build_index must answer the full
quad dump identically to build_index_from_arrow (same engine, same decode —
a pure ingest differential). A torture frame exercises every term-mapping
rule; flavor tests run the same data through polars and duckdb encodings
(large_utf8, dictionary, chunk offsets).
"""
import tempfile
from pathlib import Path

import pytest

pytest.importorskip("triplets.sparql._qlever", reason="qlever extension not built (setup_qlever.py)")

import pandas
import triplets
from triplets.sparql import _qlever
from triplets.iri import CIM_NS

from _parity import SVEDALA_DIR

UUID_A = "11111111-2222-3333-4444-555555555555"
UUID_B = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
INSTANCE_1 = "99999999-0000-1111-2222-333333333333"
INSTANCE_2 = "http://example.com/instances/profile2"

# Inline export schema exercising every schema-driven rule.
RDF_MAP = {"Profile": {
    "Test.float":    {"type": "Attribute", "xsd:type": "xsd:float"},
    "Test.integer":  {"type": "Attribute", "xsd:type": "xsd:integer"},
    "Test.boolean":  {"type": "Attribute", "xsd:type": "xsd:boolean"},
    "Test.dateTime": {"type": "Attribute", "xsd:type": "xsd:dateTime"},
    "Test.string":   {"type": "Attribute", "xsd:type": "xsd:string"},
    "Test.anyURI":   {"type": "Attribute", "xsd:type": "xsd:anyURI"},   # a literal — the entry type decides, not xsd
    "Test.enum":     {"type": "Enumeration"},
    "Test.assoc":    {"type": "Association"},       # reference by schema, whatever the value looks like
    "Test.other":    {"namespace": "http://example.com/ns#"},           # no type: an undefined KEY with a namespace
    "Test.custom":   {"type": "Attribute", "xsd:type": "ex:Custom"},    # any datatype IRI, prefix from the map
    # value_prefix: the values' own namespace; "" on an Association makes its values names; an ID form changes nothing
    "Test.prefixed": {"type": "Enumeration", "attrib": {"attribute": "resource", "value_prefix": "http://example.com/enum#"}},
    "Test.named":    {"type": "Association", "attrib": {"attribute": "resource", "value_prefix": ""}},
    "Test.idForm":   {"type": "Association", "attrib": {"attribute": "resource", "value_prefix": "#_"}},
    "ProfileNamespaceMap": {"ex": "http://example.com/ns#"},
}}


def torture_frame():
    """One row per term-mapping rule (see _qlever_arrow_parser.cpp)."""
    rows = [
        # S1/G1: UUID and URI subjects/graphs; P1/O1/O2: Type objects
        (UUID_A, "Type", "ACLineSegment", INSTANCE_1),                      # bare class → CIM_NS
        ("http://example.com/thing", "Type", "http://example.com/Class", INSTANCE_2),
        (UUID_B, "Type", f"{CIM_NS}Terminal", INSTANCE_1),                  # http class as-is
        ("urn:example:id1", "Type", "urn:example:Class", INSTANCE_1),       # urn passthrough
        ("urn:example:d1", "Type", "Description", INSTANCE_1),             # rdf:Description: no rdf:type
        # P2: full-URI KEY (http and urn pass through, like iri.absolute_key)
        (UUID_A, "http://example.com/ns#pred", "plain", INSTANCE_1),
        (UUID_A, "urn:example:pred", "plain", INSTANCE_1),
        # P3 + schema namespace
        (UUID_A, "Test.other", "otherval", INSTANCE_1),
        # O3: URI VALUE under unmapped KEY
        (UUID_A, "SomeRef", "https://example.com/target", INSTANCE_1),
        # O4: enum
        (UUID_A, "Test.enum", "UnitSymbol.A", INSTANCE_1),
        # O4b: association — schema-typed reference, no UUID look required
        (UUID_A, "Test.assoc", "_notuuid", INSTANCE_1),
        (UUID_A, "Test.assoc", UUID_B.upper(), INSTANCE_1),
        (UUID_A, "Test.assoc", 'has space <and> "quotes"', INSTANCE_1),   # still an IRI: percent-encoded
        # O4c: value_prefix
        (UUID_A, "Test.prefixed", "Kind.a", INSTANCE_1),
        (UUID_A, "Test.prefixed", "http://example.com/other#Kind.b", INSTANCE_1),
        (UUID_A, "Test.named", "Test.other", INSTANCE_1),                   # the name's schema namespace
        (UUID_A, "Test.named", "Unknown.name", INSTANCE_1),                 # undeclared: CIM_NS here
        (UUID_A, "Test.idForm", "_x1", INSTANCE_1),                         # urn:uuid:, as any reference
        # O5: typed literals (incl. one that LOOKS like a UUID — schema beats heuristic)
        (UUID_A, "Test.float", "1.5", INSTANCE_1),
        (UUID_A, "Test.integer", "42", INSTANCE_1),
        (UUID_A, "Test.boolean", "true", INSTANCE_1),
        (UUID_A, "Test.dateTime", "2020-01-02T03:04:05", INSTANCE_1),
        (UUID_A, "Test.string", UUID_B, INSTANCE_1),
        (UUID_A, "Test.custom", "1.5", INSTANCE_1),                         # typed, but not numeric to qlever
        # O6: anyURI attribute — a typed literal even when the text looks like an IRI / UUID
        (UUID_A, "Test.anyURI", UUID_B, INSTANCE_1),
        (UUID_A, "Test.anyURI", "http://example.com/literal", INSTANCE_1),
        (UUID_A, "Test.string", "https://example.com/also-literal", INSTANCE_1),
        # O7: UUID reference under unmapped KEY (lowercase only)
        (UUID_A, "RefKey", UUID_B, INSTANCE_1),
        (UUID_A, "NotRef", UUID_B.upper(), INSTANCE_1),                     # stays literal
        # O8/E1: plain literals with characters the text path escapes
        (UUID_A, "IdentifiedObject.name", 'q"uo\\te\nnew\rreturn', INSTANCE_1),
        (UUID_A, "Desc", "tab\there", INSTANCE_1),
        (UUID_A, "Unicode", "õäöü€", INSTANCE_2),
        (UUID_A, "Empty", "", INSTANCE_1),
        # N1: null VALUE row must be dropped
        (UUID_A, "Dropped", None, INSTANCE_1),
    ]
    return pandas.DataFrame(rows, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])


DUMP = "SELECT ?g ?s ?p ?o WHERE { GRAPH ?g { ?s ?p ?o } }"


def quad_dump(index):
    frame = index.select_arrow(DUMP).to_pandas()
    return frame.sort_values(["g", "s", "p", "o"]).reset_index(drop=True)


def build_via_nquads(data, rdf_map, directory):
    # the arrow ingest (a query-side loader) defaults undefined names to CIM100; match it here
    buffer = data.export_to_nquads(rdf_map=rdf_map, export_to_memory=True, undefined_namespace=CIM_NS)
    source = Path(directory, "data.nq")
    source.write_bytes(buffer.read())
    basename = str(Path(directory, "nq", "index"))
    Path(directory, "nq").mkdir()
    _qlever.build_index(str(source), basename)
    return _qlever.QleverIndex(basename)


def build_via_arrow(data, rdf_map, directory):
    from triplets.sparql.sparql_qlever import _build_index
    basename = str(Path(directory, "arrow", "index"))
    Path(directory, "arrow").mkdir()
    _build_index(data.export_to_arrow(), rdf_map, basename)
    return _qlever.QleverIndex(basename)


@pytest.mark.parametrize("rdf_map", [None, RDF_MAP], ids=["schema-less", "typed"])
def test_arrow_ingest_matches_nquads_ingest(rdf_map):
    """The full quad dump is identical whichever way the index was fed."""
    data = torture_frame()
    with tempfile.TemporaryDirectory() as directory:
        via_nquads = quad_dump(build_via_nquads(data, rdf_map, directory))
        via_arrow = quad_dump(build_via_arrow(data, rdf_map, directory))
    pandas.testing.assert_frame_equal(via_arrow, via_nquads)
    assert len(via_arrow) == len(data) - 2        # the null-VALUE row and Type Description are dropped


def test_custom_datatype_reaches_the_index():
    """The quad dump shows lexical forms only; the datatype itself is checked here, on both paths."""
    query = f"SELECT (DATATYPE(?o) AS ?datatype) WHERE {{ ?s <{CIM_NS}Test.custom> ?o }}"
    with tempfile.TemporaryDirectory() as directory:
        for build in (build_via_nquads, build_via_arrow):
            result = build(torture_frame(), RDF_MAP, directory).select_arrow(query).to_pandas()
            assert result["datatype"].tolist() == ["http://example.com/ns#Custom"]


def test_value_prefix_iris():
    """value_prefix decides the value IRIs, on both paths (the dump only shows they agree)."""
    query = (f"SELECT ?o WHERE {{ ?s ?p ?o FILTER(?p IN (<{CIM_NS}Test.prefixed>, <{CIM_NS}Test.named>, "
             f"<{CIM_NS}Test.idForm>)) }}")
    expected = sorted(["http://example.com/enum#Kind.a", "http://example.com/other#Kind.b",
                       "http://example.com/ns#Test.other", f"{CIM_NS}Unknown.name", "urn:uuid:_x1"])
    with tempfile.TemporaryDirectory() as directory:
        for build in (build_via_nquads, build_via_arrow):
            result = build(torture_frame(), RDF_MAP, directory).select_arrow(query).to_pandas()
            assert sorted(result["o"].tolist()) == expected


def test_characters_beyond_the_escape_set():
    """Raw \\t is legal in N-Quads strings and \\r is escaped since the
    exporter fix — both paths ingest them losslessly."""
    data = pandas.DataFrame({
        "ID": [UUID_A], "KEY": ["Desc"], "VALUE": ["tab\there\rreturn"],
        "INSTANCE_ID": [INSTANCE_1]})
    with tempfile.TemporaryDirectory() as directory:
        index = build_via_arrow(data, None, directory)
        result = index.select_arrow("SELECT ?o WHERE { ?s ?p ?o }").to_pandas()
    assert result["o"].iloc[0] == "tab\there\rreturn"


def test_rows_without_id_or_key_are_skipped():
    """A null ID, KEY or VALUE states nothing: the arrow ingest skips the row, as the
    N-Quads exporters do, and both ingests give the same graph (#293)."""
    data = pandas.DataFrame({
        "ID": [UUID_A, None, UUID_A, UUID_A], "KEY": ["a", "b", None, "d"], "VALUE": ["1", "2", "3", None],
        "INSTANCE_ID": [INSTANCE_1] * 4})
    with tempfile.TemporaryDirectory() as directory:
        arrow = quad_dump(build_via_arrow(data, None, directory))
        nquads = quad_dump(build_via_nquads(data, None, directory))
    assert len(arrow) == 1
    pandas.testing.assert_frame_equal(arrow, nquads)


def test_null_instance_id_is_the_default_graph():
    """A null INSTANCE_ID is an N-Triples line for every engine: the arrow ingest
    puts it in the default graph, like qlever's own N-Quads parser does."""
    data = pandas.DataFrame({
        "ID": [UUID_A, UUID_A], "KEY": ["a", "b"], "VALUE": ["1", "2"],
        "INSTANCE_ID": [INSTANCE_1, None]})
    with tempfile.TemporaryDirectory() as directory:
        index = build_via_arrow(data, None, directory)
        total = index.select_arrow("SELECT (COUNT(*) AS ?n) WHERE { ?s ?p ?o }").to_pandas()
        named = index.select_arrow("SELECT (COUNT(*) AS ?n) WHERE { GRAPH ?g { ?s ?p ?o } }").to_pandas()
    assert int(total["n"].iloc[0]) == 2 and int(named["n"].iloc[0]) == 1


@pytest.mark.parametrize("dtype", [object, "str"])
def test_no_instance_id_at_all(dtype):
    """An INSTANCE_ID column without a value has the arrow type null."""
    data = pandas.DataFrame({"ID": [UUID_A], "KEY": ["a"], "VALUE": ["1"]}).astype(dtype).assign(INSTANCE_ID=None)
    with tempfile.TemporaryDirectory() as directory:
        rows = build_via_arrow(data, None, directory).select_arrow("SELECT ?o WHERE { ?s ?p ?o }").to_pandas()
    assert len(rows) == 1


def test_flavors_reach_the_same_graph():
    """The same data through pandas (utf8 / arrow-backed), polars
    (large_utf8, categorical→dictionary) and duckdb (its native arrow
    encoding) produces identical query results — exercises every column
    encoding the C++ accessors support."""
    q = "SELECT (COUNT(?s) AS ?n) WHERE { ?s ?p ?o }"
    data = torture_frame()
    reference = triplets.sparql.query(data, q, engine="qlever")["n"].iloc[0]

    polars = pytest.importorskip("polars")
    as_polars = polars.from_pandas(data).with_columns(
        polars.col("KEY").cast(polars.Categorical),
        polars.col("INSTANCE_ID").cast(polars.Categorical))
    assert triplets.sparql.query(as_polars, q, engine="qlever")["n"][0] == reference

    duckdb = pytest.importorskip("duckdb")
    connection = duckdb.connect()
    connection.register("src", data)
    connection.execute("CREATE TABLE triplets AS SELECT * FROM src")
    connection.unregister("src")
    assert triplets.sparql.query(connection, q, engine="qlever")["n"].iloc[0] == reference


def test_chunked_batches():
    """Multi-chunk tables reach the builder as sliced batches (nonzero array
    offsets) — the accessors must be offset-aware."""
    import pyarrow
    data = torture_frame().dropna(subset=["VALUE"]).reset_index(drop=True)
    table = pyarrow.Table.from_pandas(data, preserve_index=False)
    chunked = pyarrow.concat_tables([table.slice(0, 7), table.slice(7)])
    with tempfile.TemporaryDirectory() as directory:
        from triplets.sparql.sparql_qlever import _build_index
        basename = str(Path(directory, "index"))
        _build_index(chunked, None, basename)
        count = _qlever.QleverIndex(basename).select_arrow(
            "SELECT (COUNT(?s) AS ?n) WHERE { ?s ?p ?o }").to_pandas()
    descriptions = ((data["KEY"] == "Type") & (data["VALUE"] == "Description")).sum()   # no rdf:type for them
    assert int(count["n"].iloc[0]) == len(data) - descriptions


def test_export_to_arrow():
    """The columnar interchange: fixed column order, dictionary/categorical
    passthrough, clear failure on non-triplet input."""
    import pyarrow
    data = torture_frame()
    table = data.export_to_arrow()
    assert table.column_names == ["ID", "KEY", "VALUE", "INSTANCE_ID"]
    assert table.num_rows == len(data)

    polars = pytest.importorskip("polars")
    as_polars = polars.from_pandas(data).with_columns(polars.col("KEY").cast(polars.Categorical))
    table = as_polars.export_to_arrow()
    assert pyarrow.types.is_dictionary(table.schema.field("KEY").type)

    with pytest.raises(ValueError, match="missing columns"):
        pandas.DataFrame({"ID": ["x"]}).export_to_arrow()


def test_svedala_parity_smoke():
    """Realistic CGMES frame (dictionary<int32,string> KEY/INSTANCE_ID from
    read_RDF) — arrow ingest answers identically to the nquads text path."""
    if not SVEDALA_DIR.exists():
        pytest.skip("Svedala test data not available (needs git submodule)")
    data = pandas.read_RDF([str(p) for p in sorted(SVEDALA_DIR.glob("*.xml"))])
    q = "SELECT (COUNT(?s) AS ?n) WHERE { ?s ?p ?o }"
    with tempfile.TemporaryDirectory() as directory:
        via_nquads = quad_dump(build_via_nquads(data, None, directory))
        via_arrow = quad_dump(build_via_arrow(data, None, directory))
    pandas.testing.assert_frame_equal(via_arrow, via_nquads)


def test_ill_typed_value_error_names_the_offender():
    """A value that cannot be parsed under its schema datatype fails the build
    (strict by design — data-vs-schema errors are reported, not fixed) and the
    error names key, value and datatype so it is directly actionable."""
    data = pandas.DataFrame({
        "ID": [UUID_A], "KEY": ["Test.float"], "VALUE": ["abc"],
        "INSTANCE_ID": [INSTANCE_1]})
    with tempfile.TemporaryDirectory() as directory:
        with pytest.raises(RuntimeError, match=r'Test\.float.*"abc".*XMLSchema#float'):
            build_via_arrow(data, RDF_MAP, directory)
