"""Parity tests for the embedded qlever SPARQL engine (vs the rdflib reference).

Skip entirely when the compiled extension (setup_qlever.py) is not built —
the registry then auto-falls back to rdflib and nothing else changes.
"""
import pytest

pytest.importorskip("rdflib")
pytest.importorskip("triplets.sparql._qlever", reason="qlever extension not built (setup_qlever.py)")

import pandas
import triplets

from _parity import SVEDALA_DIR, SVEDALA_FILES, SKIP_REASON

PREFIXES = ("PREFIX cim: <http://iec.ch/TC57/CIM100#> "
            "PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> ")


@pytest.fixture(scope="module")
def svedala():
    if not SVEDALA_DIR.exists():
        pytest.skip(SKIP_REASON)
    return pandas.read_RDF(SVEDALA_FILES)


def test_auto_prefers_qlever():
    assert triplets.sparql.get_engine("auto")[0] == "qlever"
    assert triplets.sparql.get_engine("performance")[0] == "qlever"


def test_select_parity(svedala):
    q = PREFIXES + "SELECT (COUNT(?s) AS ?n) WHERE { ?s rdf:type cim:ACLineSegment }"
    reference = int(triplets.sparql.query(svedala, q, engine="rdflib")["n"].iloc[0])
    fast = int(triplets.sparql.query(svedala, q, engine="qlever")["n"].iloc[0])
    assert fast == reference > 0


def test_select_columns_and_rows(svedala):
    result = triplets.sparql.query(
        svedala, PREFIXES + "SELECT ?s ?name WHERE { ?s cim:IdentifiedObject.name ?name } LIMIT 5",
        engine="qlever")
    assert list(result.columns) == ["s", "name"]
    assert len(result) == 5


def test_ask(svedala):
    assert triplets.sparql.query(svedala, PREFIXES + "ASK { ?s rdf:type cim:Substation }",
                                 engine="qlever") is True
    assert triplets.sparql.query(svedala, PREFIXES + "ASK { ?s rdf:type cim:NoSuchClass }",
                                 engine="qlever") is False


def test_values_are_lexical_strings(svedala):
    """All SELECT values are strings (triplets are all-string; consumers
    cast) — typed literals keep their lexical form, no dtype inference."""
    from triplets.export_schema import schemas
    result = triplets.sparql.query(
        svedala, PREFIXES + "SELECT ?l WHERE { ?s cim:Conductor.length ?l } LIMIT 1",
        rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1, engine="qlever")
    value = result["l"].iloc[0]
    assert isinstance(value, str)
    assert float(value) > 0


def test_return_type_flavors(svedala):
    """return_type: "auto" matches the input flavor; explicit "polars" /
    "arrow" / "pandas" honored — all zero-copy wraps of the same arrow data."""
    polars = pytest.importorskip("polars")
    import pyarrow
    q = PREFIXES + "SELECT ?s ?name WHERE { ?s cim:IdentifiedObject.name ?name } LIMIT 5"
    assert isinstance(triplets.sparql.query(svedala, q, engine="qlever"), pandas.DataFrame)
    assert isinstance(triplets.sparql.query(svedala, q, return_type="polars", engine="qlever"),
                      polars.DataFrame)
    assert isinstance(triplets.sparql.query(svedala, q, return_type="arrow", engine="qlever"),
                      pyarrow.Table)
    auto = triplets.sparql.query(polars.from_pandas(svedala), q, engine="qlever")
    assert isinstance(auto, polars.DataFrame)
    assert auto.height == 5


def test_arrow_input(svedala):
    """A bare pyarrow table (no registered methods) is accepted as data —
    converted at the engine boundary, same answers as the pandas input."""
    import pyarrow
    table = pyarrow.Table.from_pandas(svedala, preserve_index=False)
    q = PREFIXES + "SELECT (COUNT(?s) AS ?n) WHERE { ?s rdf:type cim:ACLineSegment }"
    via_arrow = int(triplets.sparql.query(table, q, engine="qlever")["n"].iloc[0])
    via_pandas = int(triplets.sparql.query(svedala, q, engine="qlever")["n"].iloc[0])
    assert via_arrow == via_pandas > 0


def test_unbound_values_are_null(svedala):
    """An OPTIONAL variable with no binding is a real null (the C++ decode
    appends validity-bitmap nulls), distinguishable from an empty string."""
    q = PREFIXES + ("SELECT ?s ?missing WHERE { ?s rdf:type cim:ACLineSegment "
                    "OPTIONAL { ?s cim:NoSuch.key ?missing } } LIMIT 3")
    result = triplets.sparql.query(svedala, q, return_type="arrow", engine="qlever")
    assert result["missing"].null_count == 3


def test_construct_returns_triplets(svedala):
    result = triplets.sparql.query(
        svedala,
        PREFIXES + "CONSTRUCT { ?s rdf:type cim:ACLineSegment } WHERE { ?s rdf:type cim:ACLineSegment }",
        engine="qlever")
    assert list(result.columns) == ["ID", "KEY", "VALUE", "INSTANCE_ID"]
    assert (result["KEY"] == "Type").all()


def test_construct_parity_with_rdflib(svedala):
    """The CSV-based CONSTRUCT conversion (no rdflib round-trip) produces the
    same triplet frame as the rdflib engine: uuid stripped, CIM shortened,
    literal values in lexical form."""
    q = PREFIXES + ("CONSTRUCT { ?s cim:IdentifiedObject.name ?n } "
                    "WHERE { ?s rdf:type cim:ACLineSegment . ?s cim:IdentifiedObject.name ?n }")
    order = ["ID", "KEY", "VALUE"]
    qlever = triplets.sparql.query(svedala, q, engine="qlever").sort_values(order).reset_index(drop=True)
    rdflib = triplets.sparql.query(svedala, q, engine="rdflib").sort_values(order).reset_index(drop=True)
    pandas.testing.assert_frame_equal(qlever, rdflib, check_dtype=False)


@pytest.mark.parametrize("written", [
    "'x'", '"x"', '"""x"""', "'''x'''", "'''a\nb'''", r"'it\'s'", r"""'a"b'""", r'"a\tb"', r'"a\\b"',
    "'x'@en-GB", "'01'^^xsd:integer", "'1'^^<http://www.w3.org/2001/XMLSchema#integer>", "1", "true",
    "'1234567.89'^^xsd:decimal", "''", "'a@b'@en", "'a>'", "'a^^<b>'^^<http://e/t>", "'''a'b'''@en",
])
def test_construct_template_literal(written):
    """A template literal comes back in its lexical form, as rdflib gives it,
    however the query writes it."""
    data = pandas.DataFrame([["a", "Type", "Thing", "i1"]], columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    q = ("PREFIX xsd: <http://www.w3.org/2001/XMLSchema#> "
         f"CONSTRUCT {{ ?s <http://e/p> {written} }} WHERE {{ ?s ?p ?o }}")
    qlever = triplets.sparql.query(data, q, engine="qlever")["VALUE"].tolist()
    assert qlever == triplets.sparql.query(data, q, engine="rdflib")["VALUE"].tolist()


def test_construct_bound_literal_keeps_backslash_and_quote():
    """A bound value comes back as stored: its backslash is not read as an escape."""
    value = 'q"uo\\te\nC:\\dir'
    data = pandas.DataFrame([["a", "Type", "Thing", "i1"], ["a", "IdentifiedObject.name", value, "i1"]],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    q = PREFIXES + ("CONSTRUCT { ?s <http://e/p> ?n ; <http://e/q> 'x' } "
                    "WHERE { ?s cim:IdentifiedObject.name ?n }")
    result = triplets.sparql.query(data, q, engine="qlever")
    assert dict(zip(result["KEY"], result["VALUE"])) == {"p": value, "q": "x"}


@pytest.mark.parametrize("bound", [r"STRLANG('a\\tb\"c', 'en')", r"STRDT('a\\tb\"c', <http://e/t>)"])
def test_construct_bound_literal_with_suffix(bound):
    """The language tag or datatype is dropped, the text before it comes back unchanged."""
    data = pandas.DataFrame([["a", "Type", "Thing", "i1"]], columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    q = f"CONSTRUCT {{ ?s <http://e/p> ?n }} WHERE {{ ?s ?p ?o BIND({bound} AS ?n) }}"
    assert triplets.sparql.query(data, q, engine="qlever")["VALUE"].tolist() == ['a\\tb"c']


@pytest.mark.parametrize("slot", ["0", "7"])
def test_construct_bound_iri_is_not_a_template_literal(slot):
    """A stored IRI shaped like a template literal's placeholder comes back as stored."""
    data = pandas.DataFrame([["b", "Type", f"urn:triplets:construct-literal:{slot}", "i1"]],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    q = "CONSTRUCT { ?s <http://e/p> ?n . ?s <http://e/q> 'lit' } WHERE { ?s ?k ?n }"
    result = triplets.sparql.query(data, q, engine="qlever")
    expected = triplets.sparql.query(data, q, engine="rdflib")
    assert sorted(zip(result["KEY"], result["VALUE"])) == sorted(zip(expected["KEY"], expected["VALUE"]))


def test_scope_parity(svedala):
    instances = svedala[(svedala["KEY"] == "Type") & (svedala["VALUE"] == "ACLineSegment")]["INSTANCE_ID"]
    eq_instance = str(instances.astype(str).iloc[0])
    other = next(i for i in set(svedala["INSTANCE_ID"].astype(str).unique()) if i != eq_instance)

    q = PREFIXES + "SELECT (COUNT(?s) AS ?n) WHERE { ?s rdf:type cim:ACLineSegment }"
    in_scope = int(triplets.sparql.query(svedala, q, data_scope=[eq_instance], engine="qlever")["n"].iloc[0])
    out_scope = int(triplets.sparql.query(svedala, q, data_scope=[other], engine="qlever")["n"].iloc[0])
    reference = int(triplets.sparql.query(svedala, q, data_scope=[eq_instance], engine="rdflib")["n"].iloc[0])
    assert in_scope == reference > 0
    assert out_scope == 0


def test_scope_shares_index(svedala):
    """Scope is SPARQL-protocol dataset clauses at query time, not a data
    operation — scoped and unscoped queries (ASK without WHERE included)
    resolve to the same cached index, and the query text is never modified."""
    from triplets.sparql import sparql_qlever
    q = PREFIXES + "ASK { ?s rdf:type cim:Substation }"
    triplets.sparql.query(svedala, q, engine="qlever")
    cached = len(sparql_qlever._INDEXES)
    instance = str(svedala["INSTANCE_ID"].astype(str).iloc[0])
    triplets.sparql.query(svedala, q, data_scope=[instance], engine="qlever")
    assert len(sparql_qlever._INDEXES) == cached


def test_scope_overrides_own_from(svedala):
    """Per the SPARQL protocol, an externally supplied dataset (scope) takes
    precedence over FROM inside the query — the query's own FROM cannot
    broaden a scoped query."""
    instances = svedala[(svedala["KEY"] == "Type") & (svedala["VALUE"] == "ACLineSegment")]["INSTANCE_ID"]
    eq_instance = str(instances.astype(str).iloc[0])
    other = next(i for i in set(svedala["INSTANCE_ID"].astype(str).unique()) if i != eq_instance)

    q = PREFIXES + (f"SELECT (COUNT(?s) AS ?n) FROM <urn:uuid:{eq_instance}> "
                    "WHERE { ?s rdf:type cim:ACLineSegment }")
    unscoped = int(triplets.sparql.query(svedala, q, engine="qlever")["n"].iloc[0])
    scoped = int(triplets.sparql.query(svedala, q, data_scope=[other], engine="qlever")["n"].iloc[0])
    assert unscoped > 0        # the query's own FROM sees the EQ instance
    assert scoped == 0         # scope replaces it entirely


def test_index_cache_reused(svedala):
    from triplets.sparql import sparql_qlever
    q = PREFIXES + "ASK { ?s rdf:type cim:Substation }"
    triplets.sparql.query(svedala, q, engine="qlever")
    cached = len(sparql_qlever._INDEXES)
    triplets.sparql.query(svedala, q, engine="qlever")   # same data → same index object
    assert len(sparql_qlever._INDEXES) == cached


def test_index_shared_across_row_order(svedala):
    """content_hash is row-order-invariant → shuffled input of the same flavor
    resolves to the same cached index (digests are engine-specific, so a
    polars frame of the same content builds its own index)."""
    from triplets.sparql import sparql_qlever
    q = PREFIXES + "ASK { ?s rdf:type cim:Substation }"
    triplets.sparql.query(svedala, q, engine="qlever")
    cached = len(sparql_qlever._INDEXES)
    shuffled = svedala.sample(frac=1, random_state=3).reset_index(drop=True)
    triplets.sparql.query(shuffled, q, engine="qlever")
    assert len(sparql_qlever._INDEXES) == cached


def test_invalid_query_error_carries_query_text(svedala):
    """No query fixing: a rejected query raises with qlever's message + the query.
    (qlever accepts the ENTSO-E bare HAVING — implicit grouping, like rdflib —
    so the probe here is an ungrouped projection.)"""
    bad = PREFIXES + "SELECT ?s ?n WHERE { ?s rdf:type cim:Substation } GROUP BY ?s HAVING(?n > 1)"
    with pytest.raises(ValueError, match="(?s)qlever rejected the query.*HAVING"):
        triplets.sparql.query(svedala, bad, engine="qlever")


def test_invalid_constraint_query_reported_not_fixed(svedala):
    """A shape qlever rejects (ungrouped projection): results stay complete via
    the rdflib fallback, and the report carries a triplets:invalidSparql Warning
    row. (qlever accepts the ENTSO-E bare HAVING — implicit grouping, like
    rdflib — so the probe here is an ungrouped projection.)"""
    pytest.importorskip("pyshacl")
    import rdflib
    shape = rdflib.Graph()
    shape.parse(data="""
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix cim: <http://iec.ch/TC57/CIM100#> .

cim:ACLineSegmentShape a sh:NodeShape ;
    sh:targetClass cim:ACLineSegment ;
    sh:property [
        sh:path cim:IdentifiedObject.name ;
        sh:sparql [ sh:select 'SELECT $this ?value WHERE { $this $PATH ?value . FILTER (str(?value) = "no-such-name") } GROUP BY $this' ] ;
    ] .
""", format="turtle")
    violations = triplets.validation.shacl.validate(svedala, shape, engine="pandas")
    flags = violations[violations["VIOLATION_TYPE"] == "triplets:invalidSparql"]
    assert len(flags) == 1                                       # flagged once, not per fanout
    assert flags["SEVERITY"].iloc[0] == "Warning"
    assert "qlever rejected the query" in flags["MESSAGE"].iloc[0]
    assert (violations["VIOLATION_TYPE"] != "sh:sparql").all()   # rdflib fallback found no hits


def test_shacl_sparql_delegation_via_qlever(svedala):
    """sh:sparql constraints in the vectorized SHACL engines ride on qlever automatically."""
    pytest.importorskip("pyshacl")
    shape = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix cim: <http://iec.ch/TC57/CIM100#> .

cim:ACLineSegmentShape a sh:NodeShape ;
    sh:targetClass cim:ACLineSegment ;
    sh:property [
        sh:path cim:IdentifiedObject.name ;
        sh:sparql [ sh:select 'SELECT $this ?value WHERE { $this $PATH ?value . FILTER (str(?value) = "no-such-name") }' ] ;
    ] .
"""
    import rdflib
    graph = rdflib.Graph()
    graph.parse(data=shape, format="turtle")
    violations = triplets.validation.shacl.validate(svedala, graph, engine="pandas")
    assert len(violations.loc[violations["VIOLATION_TYPE"] == "sh:sparql"]) == 0  # clean data, but executed
