"""Parity tests for the pyoxigraph SPARQL engine (vs the rdflib reference).

Skip entirely when pyoxigraph is not installed — the registry then auto-falls
back to rdflib and nothing else changes.
"""
from concurrent.futures import ThreadPoolExecutor

import pytest

pytest.importorskip("rdflib")
pytest.importorskip("pyoxigraph")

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


@pytest.fixture
def no_qlever(monkeypatch):
    """Engine registry as seen by a pip-only install (no compiled extension)."""
    monkeypatch.setattr(triplets.sparql._REGISTRY, "auto",
                        [name for name in triplets.sparql._REGISTRY.auto if name != "qlever"])


def test_auto_order(no_qlever):
    """Without the qlever extension, auto upgrades from rdflib to oxigraph."""
    assert triplets.sparql.get_engine("auto")[0] == "oxigraph"


def test_select_parity(svedala):
    q = PREFIXES + "SELECT (COUNT(?s) AS ?n) WHERE { ?s rdf:type cim:ACLineSegment }"
    reference = int(triplets.sparql.query(svedala, q, engine="rdflib")["n"].iloc[0])
    fast = int(triplets.sparql.query(svedala, q, engine="oxigraph")["n"].iloc[0])
    assert fast == reference > 0


def test_select_columns_and_rows(svedala):
    result = triplets.sparql.query(
        svedala, PREFIXES + "SELECT ?s ?name WHERE { ?s cim:IdentifiedObject.name ?name } LIMIT 5",
        engine="oxigraph")
    assert list(result.columns) == ["s", "name"]
    assert len(result) == 5


def test_ask(svedala):
    assert triplets.sparql.query(svedala, PREFIXES + "ASK { ?s rdf:type cim:Substation }",
                                 engine="oxigraph") is True
    assert triplets.sparql.query(svedala, PREFIXES + "ASK { ?s rdf:type cim:NoSuchClass }",
                                 engine="oxigraph") is False


def test_values_are_lexical_strings(svedala):
    """All SELECT values are strings (triplets are all-string; consumers
    cast) — typed literals keep their lexical form, no dtype inference.
    The SPARQL-CSV serializer is lexical forms by definition."""
    from triplets.export_schema import schemas
    result = triplets.sparql.query(
        svedala, PREFIXES + "SELECT ?l WHERE { ?s cim:Conductor.length ?l } LIMIT 1",
        rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1, engine="oxigraph")
    value = result["l"].iloc[0]
    assert isinstance(value, str)
    assert float(value) > 0


def test_return_type_flavors(svedala):
    """return_type: "auto" matches the input flavor; explicit "polars" /
    "arrow" / "pandas" honored. The polars path decodes the SPARQL-CSV
    directly (no pandas hop)."""
    polars = pytest.importorskip("polars")
    import pyarrow
    q = PREFIXES + "SELECT ?s ?name WHERE { ?s cim:IdentifiedObject.name ?name } LIMIT 5"
    assert isinstance(triplets.sparql.query(svedala, q, engine="oxigraph"), pandas.DataFrame)
    assert isinstance(triplets.sparql.query(svedala, q, return_type="polars", engine="oxigraph"),
                      polars.DataFrame)
    assert isinstance(triplets.sparql.query(svedala, q, return_type="arrow", engine="oxigraph"),
                      pyarrow.Table)
    auto = triplets.sparql.query(polars.from_pandas(svedala), q, engine="oxigraph")
    assert isinstance(auto, polars.DataFrame)
    assert auto.height == 5


def test_arrow_input(svedala):
    """A bare pyarrow table (no registered methods) is accepted as data —
    converted at the engine boundary, same answers as the pandas input."""
    import pyarrow
    table = pyarrow.Table.from_pandas(svedala, preserve_index=False)
    q = PREFIXES + "SELECT (COUNT(?s) AS ?n) WHERE { ?s rdf:type cim:ACLineSegment }"
    via_arrow = int(triplets.sparql.query(table, q, engine="oxigraph")["n"].iloc[0])
    via_pandas = int(triplets.sparql.query(svedala, q, engine="oxigraph")["n"].iloc[0])
    assert via_arrow == via_pandas > 0


def test_polars_select_parity(svedala):
    """The direct polars CSV decode returns the same values as the pandas path."""
    polars = pytest.importorskip("polars")
    q = PREFIXES + "SELECT ?s ?name WHERE { ?s cim:IdentifiedObject.name ?name }"
    via_pandas = triplets.sparql.query(svedala, q, engine="oxigraph")
    via_polars = triplets.sparql.query(svedala, q, return_type="polars", engine="oxigraph")
    assert sorted(map(tuple, via_pandas.values.tolist())) == sorted(map(tuple, via_polars.rows()))


def test_unbound_values_are_null(svedala):
    """An OPTIONAL variable with no binding is null. Caveat pinned here: the
    SPARQL-CSV empty field cannot distinguish unbound from an empty-string
    literal — both decode to null (the W3C CSV-results tradeoff)."""
    q = PREFIXES + ("SELECT ?s ?missing WHERE { ?s rdf:type cim:ACLineSegment "
                    "OPTIONAL { ?s cim:NoSuch.key ?missing } } LIMIT 3")
    result = triplets.sparql.query(svedala, q, return_type="arrow", engine="oxigraph")
    assert result["missing"].null_count == 3


def test_construct_returns_triplets(svedala):
    result = triplets.sparql.query(
        svedala,
        PREFIXES + "CONSTRUCT { ?s rdf:type cim:ACLineSegment } WHERE { ?s rdf:type cim:ACLineSegment }",
        engine="oxigraph")
    assert list(result.columns) == ["ID", "KEY", "VALUE", "INSTANCE_ID"]
    assert (result["KEY"] == "Type").all()


def test_construct_parity_with_rdflib(svedala):
    """The N-Quads round-trip CONSTRUCT conversion (serialize Rust-side,
    decode via read_nquads) produces the same triplet frame as the rdflib
    engine: uuid stripped, CIM shortened, literal values in lexical form."""
    q = PREFIXES + ("CONSTRUCT { ?s cim:IdentifiedObject.name ?n } "
                    "WHERE { ?s rdf:type cim:ACLineSegment . ?s cim:IdentifiedObject.name ?n }")
    order = ["ID", "KEY", "VALUE"]
    oxigraph = triplets.sparql.query(svedala, q, engine="oxigraph").sort_values(order).reset_index(drop=True)
    rdflib = triplets.sparql.query(svedala, q, engine="rdflib").sort_values(order).reset_index(drop=True)
    pandas.testing.assert_frame_equal(oxigraph, rdflib, check_dtype=False)


def test_scope_parity(svedala):
    instances = svedala[(svedala["KEY"] == "Type") & (svedala["VALUE"] == "ACLineSegment")]["INSTANCE_ID"]
    eq_instance = str(instances.astype(str).iloc[0])
    other = next(i for i in set(svedala["INSTANCE_ID"].astype(str).unique()) if i != eq_instance)

    q = PREFIXES + "SELECT (COUNT(?s) AS ?n) WHERE { ?s rdf:type cim:ACLineSegment }"
    in_scope = int(triplets.sparql.query(svedala, q, data_scope=[eq_instance], engine="oxigraph")["n"].iloc[0])
    out_scope = int(triplets.sparql.query(svedala, q, data_scope=[other], engine="oxigraph")["n"].iloc[0])
    reference = int(triplets.sparql.query(svedala, q, data_scope=[eq_instance], engine="rdflib")["n"].iloc[0])
    assert in_scope == reference > 0
    assert out_scope == 0


def test_each_scope_and_form_loads_once(svedala):
    """A store holds the rows of one data_scope, with or without the graph of each instance."""
    from triplets.sparql import sparql_oxigraph
    triplets.clear_caches()
    first, second = svedala["INSTANCE_ID"].astype(str).unique()[:2]
    count, by_graph = "SELECT (COUNT(*) AS ?n) WHERE { ?s ?p ?o }", "SELECT (COUNT(*) AS ?n) WHERE { GRAPH ?g { ?s ?p ?o } }"
    for query, scope, stores in ((count, None, 1), (count, [first], 2), (count, [first, second], 3), (count, [second, first], 3),
                                 (by_graph, None, 4), (by_graph, None, 4), (count, None, 4)):
        rows = svedala if scope is None else svedala[svedala["INSTANCE_ID"].astype(str).isin(scope)]
        columns = ["ID", "KEY", "VALUE", "INSTANCE_ID"] if query is by_graph else ["ID", "KEY", "VALUE"]
        found = int(triplets.sparql.query(svedala, query, data_scope=scope, engine="oxigraph")["n"].iloc[0])
        assert (found, len(sparql_oxigraph._STORES)) == (len(rows.drop_duplicates(columns)), stores)


def test_threads_load_the_data_once(svedala, monkeypatch):
    from triplets.sparql import sparql_oxigraph
    triplets.clear_caches()
    loads, load = [], sparql_oxigraph._load
    monkeypatch.setattr(sparql_oxigraph, "_load", lambda *args: loads.append(1) or load(*args))
    with ThreadPoolExecutor(4) as pool:
        found = list(pool.map(lambda _: triplets.sparql.query(svedala, "ASK { ?s ?p ?o }", engine="oxigraph"), range(4)))
    assert (found, len(loads)) == ([True] * 4, 1)


def test_scope_overrides_own_from(svedala):
    """Per the SPARQL protocol, an externally supplied dataset (scope) takes
    precedence over FROM inside the query — the query's own FROM cannot
    broaden a scoped query."""
    instances = svedala[(svedala["KEY"] == "Type") & (svedala["VALUE"] == "ACLineSegment")]["INSTANCE_ID"]
    eq_instance = str(instances.astype(str).iloc[0])
    other = next(i for i in set(svedala["INSTANCE_ID"].astype(str).unique()) if i != eq_instance)

    q = PREFIXES + (f"SELECT (COUNT(?s) AS ?n) FROM <urn:uuid:{eq_instance}> "
                    "WHERE { ?s rdf:type cim:ACLineSegment }")
    unscoped = int(triplets.sparql.query(svedala, q, engine="oxigraph")["n"].iloc[0])
    scoped = int(triplets.sparql.query(svedala, q, data_scope=[other], engine="oxigraph")["n"].iloc[0])
    assert unscoped > 0        # the query's own FROM sees the EQ instance
    assert scoped == 0         # scope replaces it entirely


def test_store_cache_reused(svedala):
    from triplets.sparql import sparql_oxigraph
    q = PREFIXES + "ASK { ?s rdf:type cim:Substation }"
    triplets.sparql.query(svedala, q, engine="oxigraph")
    cached = len(sparql_oxigraph._STORES)
    triplets.sparql.query(svedala, q, engine="oxigraph")   # same data → same store object
    assert len(sparql_oxigraph._STORES) == cached


def test_store_shared_across_row_order(svedala):
    """content_hash is row-order-invariant → shuffled input of the same flavor
    resolves to the same cached store."""
    from triplets.sparql import sparql_oxigraph
    q = PREFIXES + "ASK { ?s rdf:type cim:Substation }"
    triplets.sparql.query(svedala, q, engine="oxigraph")
    cached = len(sparql_oxigraph._STORES)
    shuffled = svedala.sample(frac=1, random_state=3).reset_index(drop=True)
    triplets.sparql.query(shuffled, q, engine="oxigraph")
    assert len(sparql_oxigraph._STORES) == cached


def test_invalid_query_error_carries_query_text(svedala):
    """No query fixing: a rejected query raises with oxigraph's message + the
    query. (The ENTSO-E bare-HAVING shape is *accepted* by oxigraph —
    implicit grouping — so the probe here is a syntax error.)"""
    bad = PREFIXES + "SELECT ?s WHERE { ?s rdf:type cim:Substation"
    with pytest.raises(ValueError, match="(?s)oxigraph rejected the query.*Substation"):
        triplets.sparql.query(svedala, bad, engine="oxigraph")


# ── union / duplicate semantics (the reason the default graph is projected) ──

DUPLICATED = pandas.DataFrame(
    [
        ("11111111-2222-3333-4444-555555555555", "Type", "ACLineSegment", "g1"),
        ("11111111-2222-3333-4444-555555555555", "IdentifiedObject.name", "Line 1", "g1"),
        ("11111111-2222-3333-4444-555555555555", "IdentifiedObject.name", "Line 1", "g2"),
        ("22222222-2222-3333-4444-555555555555", "Type", "Substation", "g2"),
    ],
    columns=["ID", "KEY", "VALUE", "INSTANCE_ID"],
)


def test_union_deduplicates():
    """A triple present in several named graphs is one solution in an
    unscoped query — the load-time default-graph projection gives rdflib's
    default_union set semantics (oxigraph's own union keeps one solution
    per graph)."""
    q = PREFIXES + "SELECT ?name WHERE { ?s cim:IdentifiedObject.name ?name }"
    result = triplets.sparql.query(DUPLICATED, q, engine="oxigraph")
    reference = triplets.sparql.query(DUPLICATED, q, engine="rdflib")
    assert len(result) == len(reference) == 1


@pytest.mark.parametrize("scope, names, graphs", [(None, 1, 2), (["g1", "g2"], 1, 2), (["urn:uuid:g1", "g2"], 1, 2), (["g1"], 1, 1), (["g3"], 0, 0)])
def test_a_triple_of_several_instances_counts_once(scope, names, graphs):
    """Line 1 has the same name in g1 and g2: one triple in a scope of both, also beside a GRAPH pattern."""
    count = PREFIXES + "SELECT (COUNT(?name) AS ?n) WHERE { ?s cim:IdentifiedObject.name ?name }"
    found = [int(triplets.sparql.query(DUPLICATED, count, data_scope=scope, engine=engine)["n"].iloc[0]) for engine in ("oxigraph", "rdflib")]
    assert found == [names, names]
    beside = PREFIXES + "SELECT ?g WHERE { ?s cim:IdentifiedObject.name ?name . GRAPH ?g { ?s cim:IdentifiedObject.name ?same } }"
    assert len(triplets.sparql.query(DUPLICATED, beside, data_scope=scope, engine="oxigraph")) == graphs


def test_single_instance_queries_its_graph_without_projection(svedala):
    """A single-instance store is queried with its one named graph as the
    protocol default graph (no default-graph copy): unscoped SELECT, COUNT
    and CONSTRUCT match rdflib."""
    from triplets.sparql import sparql_oxigraph
    instance = svedala["INSTANCE_ID"].astype(str).iloc[0]
    single = svedala[svedala["INSTANCE_ID"].astype(str) == instance].reset_index(drop=True)
    store, default_graph = sparql_oxigraph._store_for(single, None)
    assert [graph.value for graph in default_graph] == [f"urn:uuid:{instance}"]
    assert len(store) == len(single.drop_duplicates())        # named-graph quads only

    count = PREFIXES + "SELECT (COUNT(*) AS ?n) WHERE { ?s ?p ?o }"
    assert (triplets.sparql.query(single, count, engine="oxigraph")["n"].tolist()
            == triplets.sparql.query(single, count, engine="rdflib")["n"].tolist())

    select = PREFIXES + "SELECT ?s ?name WHERE { ?s cim:IdentifiedObject.name ?name }"
    oxigraph = triplets.sparql.query(single, select, engine="oxigraph")
    rdflib = triplets.sparql.query(single, select, engine="rdflib")
    assert len(oxigraph) > 0
    assert sorted(map(tuple, oxigraph.values.tolist())) == sorted(map(tuple, rdflib.values.tolist()))

    construct = PREFIXES + ("CONSTRUCT { ?s cim:IdentifiedObject.name ?n } "
                            "WHERE { ?s rdf:type cim:ACLineSegment . ?s cim:IdentifiedObject.name ?n }")
    order = ["ID", "KEY", "VALUE"]
    pandas.testing.assert_frame_equal(
        triplets.sparql.query(single, construct, engine="oxigraph").sort_values(order).reset_index(drop=True),
        triplets.sparql.query(single, construct, engine="rdflib").sort_values(order).reset_index(drop=True),
        check_dtype=False)


def test_single_instance_graph_overrides_own_from(svedala):
    """A single-instance store runs unscoped queries with its one graph as
    the protocol default graph — like a scope, it takes precedence over the
    query's own FROM; GRAPH patterns still see the named graph."""
    instance = svedala["INSTANCE_ID"].astype(str).iloc[0]
    other = next(i for i in svedala["INSTANCE_ID"].astype(str).unique() if i != instance)
    single = svedala[svedala["INSTANCE_ID"].astype(str) == instance].reset_index(drop=True)

    def rows(query):
        return sorted(map(tuple, triplets.sparql.query(single, PREFIXES + query, engine="oxigraph").values.tolist()))

    plain = rows("SELECT ?s ?name WHERE { ?s cim:IdentifiedObject.name ?name }")
    assert len(plain) > 0
    assert rows(f"SELECT ?s ?name FROM <urn:uuid:{other}> WHERE {{ ?s cim:IdentifiedObject.name ?name }}") == plain
    assert rows("SELECT ?s ?name WHERE { GRAPH ?g { ?s cim:IdentifiedObject.name ?name } }") == plain
    assert rows(f"SELECT ?s ?name WHERE {{ GRAPH <urn:uuid:{instance}> "
                "{ ?s cim:IdentifiedObject.name ?name } }") == plain


def test_multi_instance_projects_union():
    """Several named graphs → the deduplicated union is projected into the
    store's default graph; a triple present in two instances counts once."""
    from triplets.sparql import sparql_oxigraph
    _store, default_graph = sparql_oxigraph._store_for(DUPLICATED, None)
    assert default_graph is None
    count = PREFIXES + "SELECT (COUNT(*) AS ?n) WHERE { ?s ?p ?o }"
    assert (triplets.sparql.query(DUPLICATED, count, engine="oxigraph")["n"].tolist()
            == triplets.sparql.query(DUPLICATED, count, engine="rdflib")["n"].tolist() == ["3"])


def test_default_graph_rows_keep_the_projection():
    """Rows without INSTANCE_ID load into the default graph: with one named
    graph beside them the union is still projected, so an unscoped query
    sees both."""
    from triplets.sparql import sparql_oxigraph
    mixed = DUPLICATED[DUPLICATED["INSTANCE_ID"] == "g1"].copy()
    mixed.loc[len(mixed)] = ["22222222-2222-3333-4444-555555555555", "Type", "Substation", None]
    _store, default_graph = sparql_oxigraph._store_for(mixed, None)
    assert default_graph is None
    q = PREFIXES + "SELECT ?s ?t WHERE { ?s rdf:type ?t }"
    oxigraph = triplets.sparql.query(mixed, q, engine="oxigraph")
    rdflib = triplets.sparql.query(mixed, q, engine="rdflib")
    assert len(oxigraph) == 2
    assert sorted(map(tuple, oxigraph.values.tolist())) == sorted(map(tuple, rdflib.values.tolist()))

# ── sh:sparql delegation (the SHACL engines ride the auto SPARQL engine) ────

def shape_graph(select):
    rdflib = pytest.importorskip("rdflib")
    graph = rdflib.Graph()
    graph.parse(data=f"""
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix cim: <http://iec.ch/TC57/CIM100#> .

cim:ACLineSegmentShape a sh:NodeShape ;
    sh:targetClass cim:ACLineSegment ;
    sh:property [
        sh:path cim:IdentifiedObject.name ;
        sh:sparql [ sh:select '{select}' ] ;
    ] .
""", format="turtle")
    return graph


def test_shacl_sparql_delegation_via_oxigraph(no_qlever, svedala):
    """sh:sparql constraints in the vectorized SHACL engines ride on oxigraph
    automatically when it is the auto engine (clean data → 0 violations,
    but the query executed)."""
    pytest.importorskip("pyshacl")
    assert triplets.sparql.get_engine("auto")[0] == "oxigraph"
    graph = shape_graph('SELECT $this ?value WHERE { $this $PATH ?value . '
                        'FILTER (str(?value) = "no-such-name") }')
    violations = triplets.validation.shacl.validate(svedala, graph, engine="pandas")
    assert len(violations.loc[violations["VIOLATION_TYPE"] == "sh:sparql"]) == 0


def test_shacl_sparql_scoped_validation_uses_single_graph(no_qlever, svedala, monkeypatch):
    """shacl.validate with a one-instance data_scope hands sh:sparql a frame
    filtered to that instance — its store holds the merged graph only (no union copy)."""
    pytest.importorskip("pyshacl")
    from triplets.sparql import sparql_oxigraph
    instances = svedala[(svedala["KEY"] == "Type") & (svedala["VALUE"] == "ACLineSegment")]["INSTANCE_ID"]
    instance = str(instances.astype(str).iloc[0])
    seen = []
    store_for = sparql_oxigraph._store_for
    monkeypatch.setattr(sparql_oxigraph, "_store_for",
                        lambda *args, **kwargs: seen.append(store_for(*args, **kwargs)) or seen[-1])
    graph = shape_graph("SELECT $this ?value WHERE { $this $PATH ?value }")
    violations = triplets.validation.shacl.validate(svedala, graph, engine="pandas", data_scope=[instance])
    assert (violations["VIOLATION_TYPE"] == "sh:sparql").sum() > 0
    assert seen and not any(list(store.named_graphs()) for store, _default_graph in seen)


def test_shacl_sparql_positive_violations_parity(no_qlever, svedala):
    """A rule that *finds* rows: the oxigraph CSV path produces the same
    violation IDs as the rdflib reference path (urn:uuid: stripping included)."""
    pytest.importorskip("pyshacl")
    graph = shape_graph("SELECT $this ?value WHERE { $this $PATH ?value }")

    via_oxigraph = triplets.validation.shacl.validate(svedala, graph, engine="pandas")
    import triplets.sparql as sparql_registry
    saved = sparql_registry._REGISTRY.auto
    sparql_registry._REGISTRY.auto = ["rdflib"]
    try:
        via_rdflib = triplets.validation.shacl.validate(svedala, graph, engine="pandas")
    finally:
        sparql_registry._REGISTRY.auto = saved

    key = ["ID", "VIOLATION_TYPE", "VALUE"]
    left = via_oxigraph[via_oxigraph["VIOLATION_TYPE"] == "sh:sparql"].sort_values(key)
    right = via_rdflib[via_rdflib["VIOLATION_TYPE"] == "sh:sparql"].sort_values(key)
    assert len(left) > 0
    assert left[key].reset_index(drop=True).equals(right[key].reset_index(drop=True))


SPARQL_HEAVY_SHAPE = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix cim: <http://iec.ch/TC57/CIM100#> .

cim:ACLineSegmentShape a sh:NodeShape ;
    sh:targetClass cim:ACLineSegment ;
    sh:property [ sh:path cim:IdentifiedObject.name ;
                  sh:sparql [ sh:select 'SELECT $this ?value WHERE { $this $PATH ?value . FILTER (str(?value) = "no-such-name") }' ] ] ;
    sh:property [ sh:path cim:Conductor.length ;
                  sh:sparql [ sh:select 'SELECT $this ?value WHERE { $this $PATH ?value . FILTER (<http://www.w3.org/2001/XMLSchema#float>(str(?value)) < 0) }' ] ] .

cim:TerminalShape a sh:NodeShape ;
    sh:targetClass cim:Terminal ;
    sh:property [ sh:path cim:Terminal.ConductingEquipment ;
                  sh:sparql [ sh:select 'SELECT $this WHERE { $this $PATH ?eq . FILTER NOT EXISTS { ?eq <http://iec.ch/TC57/CIM100#IdentifiedObject.name> ?n } }' ] ] .
"""


@pytest.mark.performance
@pytest.mark.benchmark(group="shacl-sparql-backend")
@pytest.mark.parametrize("sparql_engine", ["rdflib", "oxigraph", "qlever"])
def test_benchmark_shacl_sparql_backend(benchmark, svedala, monkeypatch, sparql_engine):
    """The same sh:sparql-heavy shape validated with each SPARQL backend
    forced as the auto engine — the numbers behind the sh:sparql section in
    docs/validation.md."""
    pytest.importorskip("pyshacl")
    if sparql_engine == "qlever":
        pytest.importorskip("triplets.sparql._qlever", reason="qlever extension not built")
    monkeypatch.setattr(triplets.sparql._REGISTRY, "auto",
                        [name for name in triplets.sparql._REGISTRY.auto
                         if name in (sparql_engine, "rdflib")])

    rdflib = pytest.importorskip("rdflib")
    graph = rdflib.Graph()
    graph.parse(data=SPARQL_HEAVY_SHAPE, format="turtle")
    compiled = triplets.validation.shacl.compile(graph)
    benchmark.extra_info.update({"sparql_engine": sparql_engine})
    benchmark(lambda: triplets.validation.shacl.validate(svedala, compiled, engine="pandas"))


def test_invalid_constraint_query_reported_not_fixed(no_qlever, svedala):
    """A shape oxigraph's strict parser rejects (ungrouped projection):
    results stay complete via the rdflib fallback, and the report carries a
    triplets:invalidSparql Warning row. (The ENTSO-E bare-HAVING defect is
    accepted by oxigraph — implicit grouping — so the probe here is an
    ungrouped projection.)"""
    pytest.importorskip("pyshacl")
    graph = shape_graph('SELECT $this ?value WHERE { $this $PATH ?value . '
                        'FILTER (str(?value) = "no-such-name") } GROUP BY $this')
    violations = triplets.validation.shacl.validate(svedala, graph, engine="pandas")
    flags = violations[violations["VIOLATION_TYPE"] == "triplets:invalidSparql"]
    assert len(flags) == 1                                       # flagged once, not per fanout
    assert flags["SEVERITY"].iloc[0] == "Warning"
    assert "oxigraph rejected the query" in flags["MESSAGE"].iloc[0]
    assert (violations["VIOLATION_TYPE"] != "sh:sparql").all()   # rdflib fallback found no hits


THREADED_SHAPES = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix cim: <http://iec.ch/TC57/CIM100#> .

cim:FuseShape a sh:NodeShape ;
    sh:targetClass cim:Fuse ;
    sh:property [ sh:path cim:IdentifiedObject.name ;
                  sh:sparql [ sh:select 'SELECT $this ?value WHERE { $this $PATH ?value }' ] ] .

cim:ACLineSegmentShape a sh:NodeShape ;
    sh:targetClass cim:ACLineSegment ;
    sh:property [ sh:path cim:IdentifiedObject.name ;
                  sh:sparql [ sh:select 'SELECT $this ?value WHERE { $this $PATH ?value }' ] ] ;
    sh:property [ sh:path cim:Conductor.length ;
                  sh:sparql [ sh:select 'SELECT $this ?value WHERE { $this $PATH ?value . FILTER (str(?value) = "no-such-length") } GROUP BY $this' ] ] .

cim:TerminalShape a sh:NodeShape ;
    sh:targetClass cim:Terminal ;
    sh:property [ sh:path cim:Terminal.ConductingEquipment ;
                  sh:sparql [ sh:select 'SELECT $this ?value WHERE { $this $PATH ?value }' ] ] .

cim:ConnectivityNodeShape a sh:NodeShape ;
    sh:targetClass cim:ConnectivityNode ;
    sh:sparql [ sh:select 'SELECT $this WHERE { FILTER NOT EXISTS { ?t <http://iec.ch/TC57/CIM100#Terminal.ConnectivityNode> $this } }' ] .
"""


@pytest.mark.parametrize("sparql_engine", ["oxigraph", "qlever"])
def test_shacl_sparql_threads_match_sequential(svedala, monkeypatch, sparql_engine):
    """The default runs the embedded engine's sh:sparql queries on threads: the
    report equals the sequential one — findings, a focus-less target (no Fuse
    in the data) and the rdflib-fallback note for a query the engine rejects."""
    import threading
    from triplets.validation import shacl_pandas
    if sparql_engine == "qlever":
        pytest.importorskip("triplets.sparql._qlever", reason="qlever extension not built")
    monkeypatch.setattr(triplets.sparql._REGISTRY, "auto", [sparql_engine, "rdflib"])
    rdflib = pytest.importorskip("rdflib")
    graph = rdflib.Graph()
    graph.parse(data=THREADED_SHAPES, format="turtle")
    compiled = triplets.validation.shacl.compile(graph)
    sequential = triplets.validation.shacl.validate(svedala, compiled, engine="pandas", max_workers=1)

    threads = set()
    run_one = shacl_pandas._sparql
    monkeypatch.setattr(shacl_pandas, "_sparql", lambda context, rule: (
        threads.add(threading.current_thread() is threading.main_thread()), run_one(context, rule))[1])
    parallel = triplets.validation.shacl.validate(svedala, compiled, engine="pandas")
    assert threads == {True, False}                   # first query alone, the rest on the pool
    threads.clear()
    triplets.validation.shacl.validate(svedala, compiled, engine="pandas", max_workers=1)
    assert threads == {True}
    key = list(sequential.columns)
    assert parallel.sort_values(key).reset_index(drop=True).equals(sequential.sort_values(key).reset_index(drop=True))
    assert (sequential["VIOLATION_TYPE"] == "sh:sparql").sum() > 0
    assert (sequential["VIOLATION_TYPE"] == "triplets:invalidSparql").sum() == 1


COLD_PARSER = """
import sys
from concurrent.futures import ThreadPoolExecutor
import pandas, triplets
sys.setswitchinterval(1e-6)          # switch threads often: the race shows in nearly every run
data = pandas.DataFrame([["b1", "Type", "Breaker", "i1"]], columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
queries = ["SELECT ?s (STR(?o) AS ?v) WHERE { ?s ?p ?o . FILTER (STR(?o) != 'n%d') } GROUP BY ?s ?o" % n for n in range(8)]
def rows(query):
    return len(triplets.sparql.query(data, query, engine="rdflib"))
with ThreadPoolExecutor(8) as pool:
    print(list(pool.map(rows, queries)), rows(queries[0]))
"""


def test_rdflib_parses_on_threads_in_a_fresh_process():
    """rdflib's first queries may come from several threads (max_workers: the queries a strict
    engine rejects). A fresh process, because a parser already used does not show the race."""
    import subprocess
    import sys
    pytest.importorskip("rdflib")
    run = subprocess.run([sys.executable, "-W", "ignore", "-c", COLD_PARSER], capture_output=True, text=True, timeout=120)
    assert run.stdout.strip() == f"{[1] * 8} 1", run.stderr[-2000:]
