"""Tests for the SHACL IR compiler (triplets.validation.shacl_ir)."""
import io
import json
import os
import sys
import importlib.util

import pandas
import pytest

pytest.importorskip("rdflib")

import triplets

from pathlib import Path

from triplets import validation
from triplets.validation.shacl import compile as compile_shapes
from triplets.validation.shacl_ir import IR_COLUMNS, KNOWN_COMPONENTS

# One shape exercising most IR components: scalars, RDF lists, inverse path,
# logical operator, node-level closed, sparql constraint.
RICH_SHAPE = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix cim: <http://iec.ch/TC57/CIM100#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .

cim:BreakerShape a sh:NodeShape ;
    sh:targetClass cim:Breaker ;
    sh:closed true ;
    sh:ignoredProperties ( cim:IdentifiedObject.mRID ) ;
    sh:property [
        sh:path cim:IdentifiedObject.name ;
        sh:name "name-required" ;
        sh:message "Breaker must have exactly one name" ;
        sh:severity sh:Violation ;
        sh:minCount 1 ; sh:maxCount 1 ;
        sh:minLength 1 ; sh:maxLength 128 ;
        sh:pattern "^[^\\\\s].*" ;
        sh:datatype xsd:string ;
    ] ;
    sh:property [
        sh:path cim:Switch.normalOpen ;
        sh:datatype xsd:boolean ;
        sh:in ( true false ) ;
    ] ;
    sh:property [
        sh:path cim:Equipment.EquipmentContainer ;
        sh:class cim:VoltageLevel ;
        sh:nodeKind sh:IRI ;
    ] ;
    sh:property [
        sh:path [ sh:inversePath cim:Terminal.ConductingEquipment ] ;
        sh:minCount 1 ;
        sh:severity sh:Warning ;
    ] ;
    sh:or ( [ sh:path cim:IdentifiedObject.description ; sh:minLength 1 ]
            [ sh:path cim:IdentifiedObject.name ; sh:minLength 1 ] ) ;
    sh:sparql [
        sh:message "custom sparql message" ;
        sh:prefixes <http://example.org/prefixes> ;
        sh:select "SELECT ?this WHERE { ?this ?p ?o }" ;
    ] .

<http://example.org/prefixes>
    sh:declare [ sh:prefix "cim" ; sh:namespace "http://iec.ch/TC57/CIM100#"^^xsd:anyURI ] .
"""

CGMES_SHACL_DIR = Path(os.environ.get(
    "TRIPLETS_CGMES_SHACL",
    "test_data/CGMES-AP/CGMES/SHACL"))
# the ENTSO-E profiles split constraints: Simple carries datatype/nodeKind,
# Complex carries sparql/range/cardinality — real validation uses both
CGMES_EQ_SHACL_FILES = [
    CGMES_SHACL_DIR / "61970-600-2_Equipment-AP-Con-Simple-SHACL.ttl",
    CGMES_SHACL_DIR / "61970-301_Equipment-AP-Con-Complex-SHACL.ttl",
]


@pytest.fixture()
def shape_file(tmp_path):
    path = tmp_path / "rich.ttl"
    path.write_text(RICH_SHAPE)
    return str(path)


def test_ir_columns_and_components(shape_file):
    ir = compile_shapes(shape_file).ir
    assert list(ir.columns) == IR_COLUMNS
    assert set(ir["component"]) <= KNOWN_COMPONENTS
    assert (ir["target_on"] == "Breaker").all()

    by_component = ir.set_index("component")
    # closed params = compile-time allowed list: ignoredProperties + this shape's
    # DIRECT property paths (inverse paths and paths nested in sh:or don't count)
    assert set(by_component.loc["sh:closed", "params"]) == {
        "IdentifiedObject.mRID", "IdentifiedObject.name", "Switch.normalOpen",
        "Equipment.EquipmentContainer"}
    # sh:in members keep their rdflib term: the text and the term kind
    assert [(str(member), type(member).__name__) for member in by_component.loc["sh:in", "params"]] \
        == [("true", "Literal"), ("false", "Literal")]
    assert by_component.loc["sh:class", "params"] == "VoltageLevel"
    assert sorted(by_component.loc["sh:datatype", "params"]) == ["xsd:boolean", "xsd:string"]
    sparql = by_component.loc["sh:sparql", "params"]
    assert sparql["select"].startswith("SELECT ?this")
    assert sparql["prefixes"] == "PREFIX cim: <http://iec.ch/TC57/CIM100#>\n"
    assert by_component.loc["sh:sparql", "message"] == "custom sparql message"


def test_ir_shape_metadata(shape_file):
    ir = compile_shapes(shape_file).ir
    name_rows = ir[ir["path"] == "IdentifiedObject.name"]
    assert (name_rows["name"] == "name-required").all()
    assert (name_rows["message"] == "Breaker must have exactly one name").all()
    # one row per component on the same property shape
    assert set(name_rows["component"]) == {"sh:minCount", "sh:maxCount", "sh:minLength",
                                           "sh:maxLength", "sh:pattern", "sh:datatype"}


def test_ir_inverse_path_and_severity(shape_file):
    ir = compile_shapes(shape_file).ir
    stepped = ir["steps"].astype(bool)
    assert ir.loc[stepped, ["path", "steps", "severity"]].values.tolist() == [
        ["Terminal.ConductingEquipment", ((("Terminal.ConductingEquipment", True),),), "Warning"]]
    assert (ir.loc[~stepped, "severity"] == "Violation").all()  # declared or default


def test_ir_logical_operator_nesting(shape_file):
    ir = compile_shapes(shape_file).ir
    or_params = ir.set_index("component").loc["sh:or", "params"]
    assert len(or_params) == 2                       # two alternatives
    first_alternative = or_params[0]
    assert first_alternative[0]["path"] == "IdentifiedObject.description"
    assert first_alternative[0]["component"] == "sh:minLength"


def test_compile_cache_hits_by_content(shape_file, tmp_path):
    compiled = compile_shapes(shape_file)
    assert compile_shapes(shape_file) is compiled          # same path → cache hit

    copy = tmp_path / "copy" / os.path.basename(shape_file)   # same content and name, other directory
    copy.parent.mkdir()
    copy.write_text(RICH_SHAPE)
    assert compile_shapes(copy) is compiled

    assert compiled.plans == {}                            # engines fill this lazily


def test_same_content_reports_its_own_file_names(tmp_path):
    """Shape files with the same content under other names: every run's
    ``references`` are the names it was given, the content hash is shared."""
    first, second = tmp_path / "first.ttl", tmp_path / "second.ttl"
    for path in (first, second):
        path.write_text(RICH_SHAPE)
    data = pandas.DataFrame([("b1", "Type", "Breaker", "i1")], columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    runs = [validation.shacl.validate(data, shapes, engine="pandas").attrs["validation"]
            for shapes in (str(first), str(second), [str(first), str(second)])]
    assert [run["references"] for run in runs] == [["first.ttl"], ["second.ttl"], ["first.ttl", "second.ttl"]]
    assert len({run["compiled_hash"] for run in runs}) == 1


@pytest.mark.skipif(not all(f.exists() for f in CGMES_EQ_SHACL_FILES),
                    reason="external CGMES SHACL shapes not available")
def test_ir_real_cgmes_eq_shapes():
    """The real CGMES Equipment SHACL profiles compile to a non-trivial IR."""
    ir = compile_shapes([str(f) for f in CGMES_EQ_SHACL_FILES]).ir
    assert len(ir) > 500
    assert {"sh:minCount", "sh:datatype", "sh:nodeKind", "sh:sparql", "sh:minExclusive"} <= set(ir["component"])
    unknown = set(ir["component"]) - KNOWN_COMPONENTS
    assert not unknown, f"unexpected components in real shapes: {unknown}"
    # the Complex file's SPARQL target (PowerTransformer-twoWinding) compiles
    assert "SPARQL" in set(ir["target_by"])
    assert not [entry for entry in compile_shapes([str(f) for f in CGMES_EQ_SHACL_FILES]).stats["skipped_shapes"]
                if "sh:target not walked" in entry]


def test_target_node_and_objects_of_compile(tmp_path):
    """sh:targetNode → target_by="ID" (the ID as the data spells it: decoded, as the report
    reader decodes a focus node), sh:targetObjectsOf → target_by="VALUE" (the KEY); one row
    per target."""
    path = tmp_path / "targets.ttl"
    path.write_text("""
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix cim: <http://iec.ch/TC57/CIM100#> .

cim:Picked a sh:NodeShape ;
    sh:targetNode <urn:uuid:11111111-2222-3333-4444-555555555555>, cim:IDuniqueness, <urn:uuid:a%20b>,
        <http://example.org/c%20d> ;
    sh:targetObjectsOf cim:Equipment.EquipmentContainer ;
    sh:property [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] .
""")
    compiled = compile_shapes(str(path))
    assert set(zip(compiled.ir["target_by"], compiled.ir["target_on"])) == {
        ("ID", "11111111-2222-3333-4444-555555555555"), ("ID", "http://iec.ch/TC57/CIM100#IDuniqueness"),
        ("ID", "a b"), ("ID", "http://example.org/c d"), ("VALUE", "Equipment.EquipmentContainer")}
    assert compiled.stats["skipped_shapes"] == []


def test_not_walked_declarations_warn_at_compile(caplog, tmp_path):
    """Shapes reached only through declarations the IR does not walk (custom
    sh:target, sh:rule) must warn and land in skipped_shapes — the vectorized
    engines would otherwise silently under-validate."""
    import logging
    path = tmp_path / "invisible.ttl"
    path.write_text("""
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix cim: <http://iec.ch/TC57/CIM100#> .
@prefix ex: <http://example.org/> .

cim:Custom a sh:NodeShape ;
    sh:target ex:NotSparql ;
    sh:rule [ a sh:SPARQLRule ; sh:construct "CONSTRUCT { $this cim:x 1 } WHERE { $this a cim:Breaker }" ] ;
    sh:property [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] .
""")
    with caplog.at_level(logging.WARNING, logger="triplets.validation.shacl_ir"):
        compiled = compile_shapes(str(path))
    assert len(compiled.ir) == 0                           # invisible to the IR
    assert any("sh:target" in record.getMessage()
               for record in caplog.records if record.levelname == "WARNING")
    assert compiled.stats["skipped_shapes"] == ["http://iec.ch/TC57/CIM100#Custom: sh:rule not applied",
                                                "http://iec.ch/TC57/CIM100#Custom: sh:target not walked (no sh:select)"]


SPARQL_TARGET = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix cim: <http://iec.ch/TC57/CIM100#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .

cim: sh:declare [ sh:prefix "rdf" ; sh:namespace "http://www.w3.org/1999/02/22-rdf-syntax-ns#"^^xsd:anyURI ] ,
                [ sh:prefix "cim" ; sh:namespace "http://iec.ch/TC57/CIM100#"^^xsd:anyURI ] .
cim:Breakers a sh:NodeShape ;
    {targets}
    sh:property [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] .
"""
SELECT_BREAKERS = "SELECT ?this WHERE { ?this rdf:type cim:Breaker }"


def test_sparql_target_compiles(tmp_path):
    """sh:target with sh:select → target_by="SPARQL", target_on the executable
    query: the sh:prefixes declarations (sorted) + the sh:select text."""
    path = tmp_path / "sparql_target.ttl"
    path.write_text(SPARQL_TARGET.replace(
        "{targets}", f'sh:target [ a sh:SPARQLTarget ; sh:prefixes cim: ; sh:select "{SELECT_BREAKERS}" ] ;'))
    compiled = compile_shapes(str(path))
    assert list(zip(compiled.ir["target_by"], compiled.ir["target_on"])) == [
        ("SPARQL", "PREFIX cim: <http://iec.ch/TC57/CIM100#>\n"
                   "PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>\n" + SELECT_BREAKERS)]
    assert compiled.stats["skipped_shapes"] == []


def test_sparql_target_next_to_target_class(tmp_path):
    """Rows per target; switching the NodeShape off drops both."""
    path = tmp_path / "two_targets.ttl"
    path.write_text(SPARQL_TARGET.replace(
        "{targets}", f'sh:targetClass cim:Breaker ; sh:target [ sh:prefixes cim: ; sh:select "{SELECT_BREAKERS}" ] ;'))
    compiled = compile_shapes(str(path))
    assert sorted(compiled.ir["target_by"]) == ["SPARQL", "Type"]
    assert len(compiled.active(["http://iec.ch/TC57/CIM100#Breakers"]).ir) == 0


def test_component_registries_agree():
    """The stringly-typed component keys live in several registries — they must
    describe the same universe: pandas is complete; polars/duckdb + the shared
    fallback set cover everything; pyshacl's report vocabulary maps onto it."""
    from triplets.validation import shacl_ir, shacl_pandas, shacl_report

    known = set(shacl_ir.KNOWN_COMPONENTS)
    assert set(shacl_pandas.CONSTRAINT_VALIDATORS) == known
    assert shacl_ir.FALLBACK_COMPONENTS <= known
    # pyshacl's report vocabulary covers the SHACL components, plus the ones only
    # pyshacl evaluates; triplets:range and triplets:missing are schema-validation-only
    # (never emitted by pyshacl), and sh:property findings carry the nested
    # property shapes' own components
    pyshacl_only = {"sh:qualifiedMinCount", "sh:qualifiedMaxCount", "sh:qualifiedValueShape",
                    "sh:uniqueLang", "sh:languageIn"}
    assert set(shacl_report._COMPONENT_MAP.values()) - pyshacl_only == known - {
        "triplets:range", "triplets:missing", "sh:property"}
    assert set(shacl_ir.MESSAGES) == known - {"sh:property"} | {"triplets:lexicalForm"}

    if importlib.util.find_spec("polars"):
        from triplets.validation import shacl_polars
        assert set(shacl_polars.PLAN_BUILDERS) | set(shacl_polars.BATCH_BUILDERS) | shacl_ir.FALLBACK_COMPONENTS == known
        assert not set(shacl_polars.BATCH_BUILDERS) & set(shacl_polars.PLAN_BUILDERS)
    if importlib.util.find_spec("duckdb"):
        from triplets.validation import shacl_duckdb
        assert set(shacl_duckdb.SQL_BUILDERS) | set(shacl_duckdb._TABLE_COMPONENTS) | shacl_ir.FALLBACK_COMPONENTS == known


def test_logical_operator_cycle_dropped(caplog):
    """Shapes that refer back to each other through sh:or compile: the operators over the
    reference back are not evaluated and named, the other constraints stay."""
    with caplog.at_level("WARNING"):
        compiled = compile_shapes(_graph("""
cim:A a sh:NodeShape ; sh:targetClass cim:Thing ; sh:property cim:P1 .
cim:P1 sh:path cim:name ; sh:or ( cim:P2 ) ; sh:minCount 1 .
cim:P2 sh:path cim:name ; sh:or ( cim:P1 ) ."""))
    assert any("cycle" in record.message for record in caplog.records)
    assert list(compiled.ir["component"]) == ["sh:minCount"]
    assert compiled.stats["skipped_shapes"] == [
        f"{CIM}P1: sh:or member {CIM}P2 holds a part that was not evaluated",
        f"{CIM}P1: shape reference cycle, the reference back is not evaluated",
        f"{CIM}P2: sh:or member {CIM}P1 holds a part that was not evaluated"]
    assert compiled.active([CIM + "P2"]).stats["skipped_shapes"] == compiled.stats["skipped_shapes"][:1]


@pytest.mark.parametrize("path, text", [
    ("cim:a", "<http://iec.ch/TC57/CIM100#a>"),
    ("[ sh:inversePath cim:a ]", "(^<http://iec.ch/TC57/CIM100#a>)"),
    ("( cim:a <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> )",
     "(<http://iec.ch/TC57/CIM100#a>/<http://www.w3.org/1999/02/22-rdf-syntax-ns#type>)"),
    ("[ sh:alternativePath ( [ sh:inversePath cim:a ] [ sh:inversePath <http://cim16/#a> ] ) ]",
     "((^<http://iec.ch/TC57/CIM100#a>)|(^<http://cim16/#a>))"),
])
def test_sparql_path_is_filled_in(path, text):
    """$PATH in a sh:sparql is the sh:path of its shape as a SPARQL property path."""
    compiled = compile_shapes(_graph(f"""cim:S a sh:NodeShape ; sh:targetClass cim:Thing ; sh:property [ sh:path {path} ;
        sh:sparql [ sh:select "SELECT $this ?value WHERE {{ $this $PATH ?value }}" ] ] ."""))
    assert compiled.ir.iloc[0]["params"] == {"select": f"SELECT $this ?value WHERE {{ $this {text} ?value }}", "prefixes": ""}


def test_constraint_components_of_shacl_itself_are_no_custom_ones():
    """The SHACL vocabulary in the shapes graph defines the components the engines evaluate."""
    compiled = compile_shapes(_graph("""
sh:MinCountConstraintComponent a sh:ConstraintComponent ; sh:parameter [ sh:path sh:minCount ] .
cim:S a sh:NodeShape ; sh:targetClass cim:Thing ; sh:property [ sh:path cim:name ; sh:minCount 1 ] ."""))
    assert (list(compiled.ir["component"]), compiled.stats["skipped_shapes"]) == (["sh:minCount"], [])


@pytest.mark.parametrize("parameter", ["", "; sh:parameter [ sh:path cim:note ; sh:optional true ]"])
def test_constraint_component_without_a_required_parameter_is_no_part_of_a_shape(parameter):
    compiled = compile_shapes(_graph(f"""cim:Empty a sh:ConstraintComponent {parameter} .
cim:S a sh:NodeShape ; sh:targetClass cim:Thing ; sh:not [ sh:path cim:name ; sh:minCount 1 ] ."""))
    assert (list(compiled.ir["component"]), compiled.stats["skipped_shapes"]) == (["sh:not"], [])


@pytest.mark.parametrize("query, left_out", [
    ('SELECT $this WHERE { $this ?p ?o FILTER(STR(?o) != \'$PATH\') }', None),
    ("SELECT $this WHERE { $this ?p ?o } # uses no $currentShape, $shapesGraph or $PATH", None),
    ("SELECT $this WHERE { $this ?p ?o FILTER(BOUND($currentShape)) }", "$currentShape"),
])
def test_variable_names_in_texts_and_comments(query, left_out):
    compiled = compile_shapes(_graph(f"""cim:S a sh:NodeShape ; sh:targetClass cim:Thing ; sh:sparql [ sh:select \"\"\"{query}\"\"\" ] ."""))
    assert compiled.stats["skipped_shapes"] == ([f"{CIM}S: sh:sparql with {left_out} not evaluated"] if left_out else [])


# ── sh:deactivated: every shape compiles, active() filters ───────────────────

CIM = "http://iec.ch/TC57/CIM100#"


def _graph(turtle):
    import rdflib
    return rdflib.Graph().parse(data=f"""
        @prefix sh: <http://www.w3.org/ns/shacl#> .
        @prefix cim: <{CIM}> .
        @prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
        @prefix md: <http://iec.ch/TC57/61970-552/ModelDescription/1#> .
        {turtle}""", format="turtle")


@pytest.mark.parametrize("flag, off", [
    ("true", True),
    ('"false"^^xsd:boolean', False),
    ('"false"', True),   # pyshacl tests bool(literal.value): a plain "false" deactivates too
    ('"abc"^^xsd:integer', False),   # ill-typed: no value
])
def test_deactivated_shapes_compile_and_filter(flag, off):
    graph = _graph(f"""cim:BreakerShape a sh:NodeShape ; sh:targetClass cim:Breaker ; sh:deactivated {flag} ;
        sh:property [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] .""")
    compiled = compile_shapes(graph)
    assert len(compiled.ir) == 1
    assert compiled.deactivated == ({CIM + "BreakerShape"} if off else frozenset())
    assert compiled.active().ir.empty is off
    assert compiled.active().stats["node_shapes"] == int(not off)
    assert (compiled.active() is compiled) is not off
    assert compiled.active([]).ir.equals(compiled.ir)   # [] runs every shape, the declared ones included
    assert (compiled.active([]) is compiled) is not off


def test_schema_compile_has_no_shapes_to_switch_off():
    rdf_map = {"Breaker": {"type": "Class", "parameters": ["IdentifiedObject.name"]},
               "IdentifiedObject.name": {"type": "Attribute", "xsd:type": "xsd:string", "xsd:minOccours": "1"}}
    compiled = validation.schema.compile(rdf_map)
    assert compiled.active() is compiled
    with pytest.raises(ValueError, match="schema compile"):
        compiled.active(["urn:x"])


NESTED = """cim:BreakerShape a sh:NodeShape ; sh:targetClass cim:Breaker ;
        sh:property cim:AliasShape, cim:ContainerShape .
    cim:AliasShape sh:path cim:IdentifiedObject.aliasName ; sh:or ( cim:M [ sh:datatype xsd:boolean ] ) .
    cim:M sh:datatype xsd:integer .
    cim:ContainerShape sh:path cim:Equipment.EquipmentContainer ; sh:node cim:T .
    cim:T a sh:NodeShape ; sh:property cim:TName .
    cim:TName sh:path cim:IdentifiedObject.name ; sh:minCount 1 ."""


def test_ir_rows_carry_their_shape_chain():
    """shapes: the shape ids whose switch-off removes the row, outermost first."""
    breaker, alias, container = (CIM + name for name in ("BreakerShape", "AliasShape", "ContainerShape"))
    by_component = compile_shapes(_graph(NESTED)).ir.set_index("component")
    assert by_component.loc["sh:or", "shapes"] == (breaker, alias)
    first, second = by_component.loc["sh:or", "params"]
    assert first[0]["shapes"] == (breaker, alias, CIM + "M")
    assert second[0]["shapes"][:2] == (breaker, alias) and len(second[0]["shapes"]) == 3
    assert by_component.loc["sh:node", "shapes"] == (breaker, container)
    assert by_component.loc["sh:node", "params"]["rows"][0]["shapes"] == (breaker, container, CIM + "T", CIM + "TName")


def test_active_prunes_nested_rows():
    """A switched-off member or sh:node target empties; the operator row stays."""
    compiled = compile_shapes(_graph(NESTED))
    active = compiled.active([CIM + "M", CIM + "T"])
    by_component = active.ir.set_index("component")
    first, second = by_component.loc["sh:or", "params"]
    assert first == [] and len(second) == 1
    assert by_component.loc["sh:node", "params"]["rows"] == []
    assert len(compiled.ir.set_index("component").loc["sh:or", "params"][0]) == 1   # the base keeps them
    assert active.active() is active                    # None keeps a filtered compile's own set
    assert "sh:or" not in set(compiled.active([CIM + "AliasShape"]).ir["component"])


def test_unknown_deactivated_shape_warns(caplog):
    compiled = compile_shapes(_graph(NESTED))
    with caplog.at_level("WARNING", logger="triplets.validation.shacl_ir"):
        active = compiled.active(["http://example.org/Typo", CIM + "M"])
    assert "http://example.org/Typo" in caplog.text and CIM + "M" not in caplog.text
    assert len(active.ir) == len(compiled.ir)


# ── per-file cache ────────────────────────────────────────────────────────────

SHARED_TTL = """@prefix sh:  <http://www.w3.org/ns/shacl#> .
@prefix cim: <http://iec.ch/TC57/CIM100#> .
cim:SharedShape a sh:NodeShape ; sh:targetClass cim:Breaker ;
    sh:property [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] .
"""
OTHER_TTL = """@prefix sh:  <http://www.w3.org/ns/shacl#> .
@prefix cim: <http://iec.ch/TC57/CIM100#> .
cim:OtherShape a sh:NodeShape ; sh:targetClass cim:Switch ;
    sh:property [ sh:path cim:Switch.normalOpen ; sh:maxCount 1 ] .
"""


def _shape_files(tmp_path):
    shared = tmp_path / "shared.ttl"
    shared.write_text(SHARED_TTL)
    other = tmp_path / "other.ttl"
    other.write_text(OTHER_TTL)
    return shared, other


def test_unions_share_per_file_parses(tmp_path, monkeypatch):
    """Two unions sharing a member file parse it once — the per-file
    cache is what makes many overlapping shape unions cheap."""
    import triplets
    from triplets.validation import shacl_ir

    triplets.clear_caches()
    shared, other = _shape_files(tmp_path)
    parsed, original = [], shacl_ir.read_statements

    def counting_read(content, syntax, base, blank_prefix):
        parsed.append(base)
        return original(content, syntax, base, blank_prefix)

    monkeypatch.setattr(shacl_ir, "read_statements", counting_read)
    shacl_ir.compile([str(shared)])
    shacl_ir.compile([str(shared), str(other)])   # shared.ttl must not be read again
    assert parsed == [shared.as_uri(), other.as_uri()]


def _read_with(engine, *paths):
    """The compile of the files, their Turtle read with this engine."""
    import triplets
    from triplets.parser.turtle import _REGISTRY
    if not _REGISTRY.available(engine):
        pytest.skip(f"{engine} is not available")
    triplets.clear_caches()
    triplets.set_engine(parser_turtle=engine)
    try:
        return compile_shapes([str(path) for path in paths])
    finally:
        triplets.set_engine(parser_turtle="auto")


# numbers, booleans and times that rdflib writes in another way
WRITTEN_SHAPES = SHARED_TTL + """@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
cim:S a sh:NodeShape ; sh:targetClass cim:Breaker ; sh:closed "1"^^xsd:boolean ; sh:property cim:P , cim:Q , cim:R ; cim:limit 01 .
cim:P sh:path cim:A.b ; sh:minCount 01 ; sh:maxCount "+2"^^xsd:integer ; sh:in ( 01 1.50 1e0 "1"^^xsd:boolean "x"@en ) .
cim:Q sh:path [ sh:inversePath cim:A.c ] ; sh:minInclusive "2020-01-01T00:00:00Z"^^xsd:dateTime ; sh:deactivated "0"^^xsd:boolean .
cim:R sh:path cim:A.d ; sh:minCount "one"^^xsd:integer .
cim:OwnComponent a sh:ConstraintComponent ; sh:parameter [ sh:path cim:limit ] , [ sh:path cim:own ; sh:optional "1"^^xsd:boolean ] .
"""


def test_both_readers_give_the_same_compile(tmp_path):
    """Also the same as from the rdflib graph of the file, which has no order of its rows."""
    from rdflib import Graph
    from rdflib.compare import isomorphic
    from triplets.validation._core import _definition_digest
    path = tmp_path / "written.ttl"
    path.write_text(WRITTEN_SHAPES)
    serd, rdflib = (_read_with(engine, path) for engine in ("cython_serd_arrow", "python_rdflib"))
    graph = Graph().parse(path)
    given = compile_shapes(graph)
    named = lambda compiled: compiled.ir[compiled.ir["shape_id"].str.startswith("http")].astype(str)   # noqa: E731
    assert serd.ir["component"].tolist() == ["sh:minCount", "sh:closed", "sh:minCount", "sh:maxCount", "sh:in", "sh:minInclusive"]
    pandas.testing.assert_frame_equal(named(serd), named(rdflib))
    assert sorted(map(tuple, named(serd).to_numpy())) == sorted(map(tuple, named(given).to_numpy()))
    assert serd.stats == rdflib.stats == given.stats
    assert _skipped_texts(serd) == [
        "R: the sh:minCount value one is not a non-negative xsd:integer", "S: constraint component OwnComponent not evaluated"]
    for compiled in (serd, rdflib, given):
        assert compiled.deactivated == frozenset() and isomorphic(compiled.graph, graph)
    # the shape without an IRI has another label in each, and one name in the report
    without_iri = [(compiled, compiled.ir["shape_id"][~compiled.ir["shape_id"].str.startswith("http")].item())
                   for compiled in (serd, rdflib, given)]
    assert len({label for _, label in without_iri}) == 3
    assert len({_definition_digest(compiled.shapes.definition(label)) for compiled, label in without_iri}) == 1


@pytest.mark.parametrize("engine", ["cython_serd_arrow", "python_rdflib"])
def test_files_of_several_formats(tmp_path, engine):
    """Turtle and RDF/XML in one compile. A triple that both files state counts once."""
    from rdflib import Graph
    turtle, xml = tmp_path / "shapes.ttl", tmp_path / "shapes.rdf"
    turtle.write_text(SHARED_TTL + "cim:N a sh:NodeShape ; sh:targetClass cim:Breaker ; sh:closed true .")
    Graph().parse(data=OTHER_TTL + "cim:N a sh:NodeShape ; sh:targetClass cim:Breaker ; sh:closed true .", format="turtle").serialize(xml, format="xml")
    for paths in ([turtle, xml], [xml, turtle]):
        compiled = _read_with(engine, *paths)
        assert sorted(zip(compiled.ir["target_on"], compiled.ir["component"])) == [
            ("Breaker", "sh:closed"), ("Breaker", "sh:minCount"), ("Switch", "sh:maxCount")]
        assert compiled.stats["skipped_shapes"] == []


@pytest.mark.parametrize("engine", ["cython_serd_arrow", "python_rdflib"])
def test_files_with_one_prefix_for_two_namespaces(tmp_path, engine):
    """The graph has a name for both."""
    paths = [tmp_path / "one.ttl", tmp_path / "two.ttl"]
    for path in paths:
        path.write_text(f"@prefix ex: <http://{path.stem}#> . ex:S a ex:Shape .")
    namespaces = {prefix: str(namespace) for prefix, namespace in _read_with(engine, *paths).graph.namespaces()}
    assert (namespaces["ex"], namespaces["ex1"]) == ("http://one#", "http://two#")


@pytest.mark.parametrize("engine", ["cython_serd_arrow", "python_rdflib"])
def test_language_tags_in_other_letters_are_one(tmp_path, engine):
    path = tmp_path / "shapes.ttl"
    path.write_text(SHARED_TTL.replace("sh:minCount 1", 'sh:minCount 1 ; sh:message "Too few"@en , "Too few"@EN'))
    assert _read_with(engine, path).ir["message"].tolist() == ["Too few"]


def test_no_shape_files():
    assert len(compile_shapes([]).ir) == 0


def test_named_graph_in_json_ld_has_no_shapes(tmp_path):
    """Only the statements outside the graphs with a name count."""
    shape = lambda name: {"@id": f"http://ex#{name}", "@type": "sh:NodeShape", "sh:targetClass": {"@id": "http://ex#A"}, "sh:closed": True}   # noqa: E731
    path = tmp_path / "shapes.jsonld"
    path.write_text(json.dumps({"@context": {"sh": "http://www.w3.org/ns/shacl#"}, "@graph": [
        shape("S"), {"@id": "http://ex#G", "@graph": [shape("InGraph")]}]}))
    assert compile_shapes(str(path)).ir["shape_id"].tolist() == ["http://ex#S"]


def test_union_key_ignores_order_and_duplicates(tmp_path):
    import triplets
    from triplets.validation import shacl_ir

    triplets.clear_caches()
    shared, other = _shape_files(tmp_path)
    forward = shacl_ir.compile([str(shared), str(other)])
    backward = shacl_ir.compile([str(other), str(shared), str(shared)])
    assert forward is backward                            # same cache entry


def test_union_sources_are_sorted_whatever_was_compiled_first(tmp_path):
    """The file names a compile reports do not depend on the order of the paths, nor on which
    order filled the cache."""
    import triplets
    from triplets.validation import shacl_ir

    shared, other = _shape_files(tmp_path)
    orders = [[str(shared), str(other)], [str(other), str(shared), str(shared)]]
    for first, second in (orders, orders[::-1]):
        triplets.clear_caches()
        for paths in (first, second):                     # the second compile meets the first one's cache entry
            assert shacl_ir.compile(paths).sources == ("other.ttl", "shared.ttl")


def test_cached_graphs_survive_compiled_graph_mutation(tmp_path):
    """pyshacl (advanced=True) may add triples to compiled.graph — that must
    not leak into other unions sharing the cached per-file graphs."""
    import rdflib
    import triplets
    from triplets.validation import shacl_ir

    triplets.clear_caches()
    shared, other = _shape_files(tmp_path)
    first = shacl_ir.compile([str(shared)])
    first.graph.add((rdflib.URIRef("urn:x"), rdflib.URIRef("urn:y"), rdflib.URIRef("urn:z")))
    second = shacl_ir.compile([str(shared), str(other)])
    assert (rdflib.URIRef("urn:x"), rdflib.URIRef("urn:y"), rdflib.URIRef("urn:z")) \
        not in second.graph


def test_node_level_logical_operators_compile():
    """sh:or / sh:and / sh:not on the NodeShape itself judge its focus nodes."""
    compiled = compile_shapes(_graph("""
cim:N a sh:NodeShape ; sh:targetClass cim:Breaker ;
    sh:or ( [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ]
            [ sh:path cim:IdentifiedObject.description ; sh:minCount 1 ] ) ;
    sh:not [ sh:path cim:Switch.state ; sh:hasValue "banned" ] ."""))
    rows = compiled.ir.set_index("component")
    assert set(rows.index) == {"sh:or", "sh:not"}
    assert rows["path"].isna().all()                                # focus-level
    assert [member[0]["path"] for member in rows.loc["sh:or", "params"]] == [
        "IdentifiedObject.name", "IdentifiedObject.description"]
    assert compiled.stats["skipped_shapes"] == []


def test_member_with_property_shapes_expands():
    """A NodeShape used as a logical member: its sh:property rows judge the focus
    node, which under a path is each value node."""
    compiled = compile_shapes(_graph("""
cim:Named a sh:NodeShape ; sh:property [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] .
cim:N a sh:NodeShape ; sh:targetClass cim:Breaker ;
    sh:not cim:Named ;
    sh:property [ sh:path cim:Equipment.EquipmentContainer ; sh:or ( cim:Named [ sh:hasValue "x" ] ) ] ."""))
    rows = compiled.ir.set_index("component")
    negated = rows.loc["sh:not", "params"]
    assert [(row["component"], row["path"]) for row in negated] == [("sh:minCount", "IdentifiedObject.name")]
    first, second = rows.loc["sh:or", "params"]
    assert [(row["component"], row["path"]) for row in first] == [("sh:minCount", "IdentifiedObject.name")]
    assert [(row["component"], row["path"], row["focus_path"]) for row in second] == [
        ("sh:hasValue", None, ("Equipment.EquipmentContainer", ()))]


def test_unknown_components_are_rows_and_reported():
    """Terms no engine implements compile to rows with params None (top level and
    nested), so the run metadata can name them."""
    compiled = compile_shapes(_graph("""
cim:N a sh:NodeShape ; sh:targetClass cim:Breaker ;
    sh:property [ sh:path cim:IdentifiedObject.name ;
        sh:qualifiedValueShape [ sh:hasValue "n" ] ; sh:qualifiedMinCount 1 ] ;
    sh:property [ sh:path cim:IdentifiedObject.description ;
        sh:and ( [ sh:languageIn ( "en" ) ] ) ] ."""))
    rows = compiled.ir.set_index("component")
    assert rows.loc["sh:qualifiedValueShape", "params"] is None
    assert compiled.stats["unknown_components"] == ["sh:qualifiedMinCount", "sh:qualifiedValueShape"]
    assert "sh:and" not in rows.index                                # its member is not expressible: skipped, named
    assert [entry[entry.index("sh:and"):] for entry in compiled.stats["skipped_shapes"]] == [
        "sh:and member %s uses sh:languageIn — not evaluated" % entry_member(compiled)]


def entry_member(compiled):
    """The blank-node id of the one sh:and member in *compiled*'s graph."""
    import rdflib
    SH = rdflib.Namespace("http://www.w3.org/ns/shacl#")
    head = next(compiled.graph.objects(None, SH["and"]))
    return str(compiled.graph.value(head, rdflib.RDF.first))


def test_logical_member_with_unknown_component_drops_the_operator(caplog):
    """sh:or ( [ sh:not <shape with sh:qualifiedValueShape> ] [...] ): judged on
    the member's expressible part, sh:not [] would fire on every focus node —
    the operator is skipped and named instead."""
    with caplog.at_level("WARNING", logger="triplets.validation.shacl_ir"):
        compiled = compile_shapes(_graph("""
cim:Q a sh:NodeShape ;
    sh:property [ sh:path cim:IdentifiedObject.name ; sh:qualifiedValueShape [ sh:hasValue "n" ] ; sh:qualifiedMinCount 1 ] .
cim:N a sh:NodeShape ; sh:targetClass cim:Breaker ;
    sh:or ( [ sh:not cim:Q ] [ sh:path cim:IdentifiedObject.description ; sh:minCount 1 ] ) ;
    sh:property [ sh:path cim:IdentifiedObject.name ; sh:maxCount 1 ] ."""))
    assert list(compiled.ir["component"]) == ["sh:maxCount"]        # the sibling still runs
    outer, inner = sorted(compiled.stats["skipped_shapes"])       # the member is a blank node
    assert inner.endswith("sh:not member http://iec.ch/TC57/CIM100#Q uses sh:qualifiedMinCount, "
                          "sh:qualifiedValueShape — not evaluated")
    assert outer.startswith("http://iec.ch/TC57/CIM100#N: sh:or member ")
    assert outer.endswith(" holds a part that was not evaluated")
    assert any("not evaluated" in record.getMessage() for record in caplog.records)


def test_logical_member_without_shape_is_skipped():
    """A bare IRI in the member list (no shape triples) cannot be judged."""
    compiled = compile_shapes(_graph("""
cim:N a sh:NodeShape ; sh:targetClass cim:Breaker ;
    sh:property [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] ;
    sh:or ( md:FullModel md:DifferenceModel ) ."""))
    assert list(compiled.ir["component"]) == ["sh:minCount"]
    assert compiled.stats["skipped_shapes"] == [
        "http://iec.ch/TC57/CIM100#N: sh:or member http://iec.ch/TC57/61970-552/ModelDescription/1#DifferenceModel has no shape — not evaluated",
        "http://iec.ch/TC57/CIM100#N: sh:or member http://iec.ch/TC57/61970-552/ModelDescription/1#FullModel has no shape — not evaluated"]


def test_sh_node_expands_closed_and_logical_operators():
    """A shape referenced through sh:node is walked like a targeted one: its
    sh:closed and node-level operators judge the referenced value nodes."""
    compiled = compile_shapes(_graph("""
cim:N a sh:NodeShape ; sh:targetClass cim:Breaker ;
    sh:property [ sh:path cim:Equipment.EquipmentContainer ; sh:node cim:C ] .
cim:C a sh:NodeShape ; sh:closed true ;
    sh:property [ sh:path cim:IdentifiedObject.name ] ;
    sh:not [ sh:path cim:IdentifiedObject.name ; sh:hasValue "banned" ] ."""))
    nested = compiled.ir.iloc[0]["params"]["rows"]
    assert {row["component"] for row in nested} == {"sh:closed", "sh:not"}
    assert next(row["params"] for row in nested if row["component"] == "sh:closed") == ["IdentifiedObject.name"]


def test_node_level_value_constraints():
    """sh:in / sh:class on a node shape judge the focus node itself: rows without a path,
    on the shape and in its logical members. Below a property shape's sh:node they judge
    that path's value nodes: the row records the path as its focus_path. The counts and
    property pairs need a path."""
    compiled = compile_shapes(_graph("""
cim:N a sh:NodeShape ; sh:targetClass cim:Breaker ; sh:in ( cim:x ) ; sh:equals cim:IdentifiedObject.name ;
    sh:property [ sh:path cim:Equipment.EquipmentContainer ; sh:node cim:T ] ;
    sh:or ( [ sh:class cim:Breaker ] [ sh:property [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] ] ) .
cim:T a sh:NodeShape ; sh:class cim:VoltageLevel ."""))
    assert sorted(compiled.ir["component"]) == ["sh:in", "sh:node", "sh:or"]
    by_component = compiled.ir.set_index("component")
    assert by_component["path"].dropna().to_dict() == {"sh:node": "Equipment.EquipmentContainer"}
    assert by_component.loc["sh:or", "params"][0][0]["component"] == "sh:class"
    assert "focus_path" not in by_component.loc["sh:or", "params"][0][0]
    [target] = by_component.loc["sh:node", "params"]["rows"]
    assert (target["component"], target["path"], target["focus_path"]) == (
        "sh:class", None, ("Equipment.EquipmentContainer", ()))
    assert compiled.stats["skipped_shapes"] == [CIM + "N: node-level sh:equals not evaluated"]


def test_skipped_shapes_follow_the_switch_off():
    """skipped_shapes entries carry their lineage: switching off the node shape
    above an inexpressible path, or the shape holding a dropped operator, takes
    the entry along — and only that entry."""
    compiled = compile_shapes(_graph("""
cim:A a sh:NodeShape ; sh:targetClass cim:Breaker ; sh:property cim:Deep .
cim:B a sh:NodeShape ; sh:targetClass cim:Disconnector ; sh:property cim:Deep .
cim:Deep sh:path [ sh:zeroOrMorePath cim:a ] ; sh:minCount 1 .
cim:C a sh:NodeShape ; sh:targetClass cim:Switch ; sh:or ( md:FullModel ) ."""))
    deep = CIM + "Deep: unsupported sh:path form"
    bare = CIM + "C: sh:or member http://iec.ch/TC57/61970-552/ModelDescription/1#FullModel has no shape — not evaluated"
    assert compiled.stats["skipped_shapes"] == [bare, deep]
    assert compiled.active([CIM + "A"]).stats["skipped_shapes"] == [bare, deep]   # still reached through B
    assert compiled.active([CIM + "A", CIM + "B"]).stats["skipped_shapes"] == [bare]
    assert compiled.active([CIM + "C"]).stats["skipped_shapes"] == [deep]


def test_xone_compiles_like_or():
    compiled = compile_shapes(_graph("""cim:N a sh:NodeShape ; sh:targetClass cim:Breaker ;
        sh:xone ( [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] cim:M ) .
        cim:M sh:path cim:IdentifiedObject.description ; sh:minCount 1 ."""))
    (row,) = compiled.ir.to_dict("records")
    assert (row["component"], row["path"]) == ("sh:xone", None)
    assert [[(member["component"], member["path"]) for member in alternative] for alternative in row["params"]] == [
        [("sh:minCount", "IdentifiedObject.name")], [("sh:minCount", "IdentifiedObject.description")]]
    assert compiled.active([CIM + "M"]).ir["params"][0][1] == []     # a switched-off member empties
    assert compiled.stats["skipped_shapes"] == []



def test_every_parameter_value_compiles_to_a_row():
    """Each value of a repeatable parameter is a constraint of its own (#163)."""
    compiled = compile_shapes(_graph("""
cim:Named a sh:NodeShape ; sh:property [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] .
cim:Desc a sh:NodeShape ; sh:property [ sh:path cim:IdentifiedObject.description ; sh:minCount 1 ] .
cim:N a sh:NodeShape ; sh:targetClass cim:Breaker ;
    sh:node cim:Named, cim:Desc ;
    sh:or ( cim:Named ), ( cim:Desc ) ;
    sh:property [ sh:path cim:IdentifiedObject.name ; sh:pattern "^B", "1$" ] ."""))
    rows = compiled.ir
    assert sorted(params["shape"] for params in rows.loc[rows["component"] == "sh:node", "params"]) == ["Desc", "Named"]
    assert sorted(params[0][0]["path"] for params in rows.loc[rows["component"] == "sh:or", "params"]) == [
        "IdentifiedObject.description", "IdentifiedObject.name"]
    assert sorted(rows.loc[rows["component"] == "sh:pattern", "params"]) == ["1$", "^B"]


@pytest.mark.parametrize("flags, regex", [("i", "(?i)a.b"), ("sm", "(?ms)a.b"), ("q", r"a\.b"), ("iq", r"(?i)a\.b")])
def test_pattern_flags_compile_into_the_regex(flags, regex):
    """sh:flags folds into the sh:pattern text: q quotes it, i m s are an inline prefix (#177)."""
    compiled = compile_shapes(_graph(f"""cim:N a sh:NodeShape ; sh:targetClass cim:Breaker ;
    sh:property [ sh:path cim:IdentifiedObject.name ; sh:pattern "a.b" ; sh:flags "{flags}" ] ."""))
    assert list(compiled.ir["params"]) == [regex]


def test_unsupported_pattern_flag_skips_the_shape():
    compiled = compile_shapes(_graph("""cim:N a sh:NodeShape ; sh:targetClass cim:Breaker ;
    sh:property cim:P, [ sh:path cim:IdentifiedObject.description ; sh:minCount 1 ] .
cim:P sh:path cim:IdentifiedObject.name ; sh:pattern "a b" ; sh:flags "x" ."""))
    assert list(compiled.ir["component"]) == ["sh:minCount"]
    assert compiled.stats["skipped_shapes"] == [f'{CIM}P: sh:flags "x" not supported']


RANGE_TERMS = ["minInclusive", "maxInclusive", "minExclusive", "maxExclusive"]


@pytest.mark.parametrize("term", ["lessThan", "lessThanOrEquals"])
@pytest.mark.parametrize("datatype, params", [
    ("", "Switch.retiredDate"),                                   # the other KEY, as every real shape compiles
    ("sh:datatype xsd:date ;", ("Switch.retiredDate", "date")),
    ("sh:datatype xsd:dateTimeStamp ;", ("Switch.retiredDate", "dateTime")),
    ("sh:datatype xsd:int ;", ("Switch.retiredDate", "number")),
    ("sh:datatype xsd:string ;", ("Switch.retiredDate", "")),   # an XSD type in no value space
    ("sh:datatype cim:Date ;", "Switch.retiredDate"),            # not XSD: the space stays unknown
])
def test_pair_path_space_from_shape_datatype(term, datatype, params):
    """A sh:datatype beside a pair gives the path operand's value space; the IR row
    keeps the bare other KEY without one."""
    compiled = compile_shapes(_graph(f"cim:N a sh:NodeShape ; sh:targetClass cim:Breaker ; "
                                     f"sh:property [ sh:path cim:Switch.installationDate ; {datatype} "
                                     f"sh:{term} cim:Switch.retiredDate ] ."))
    ir = compiled.ir
    assert list(ir.loc[ir["component"] == f"sh:{term}", "params"]) == [params]


@pytest.mark.parametrize("term", RANGE_TERMS)
@pytest.mark.parametrize("bound, params", [
    ("2", 2.0),
    ('"1.5"^^xsd:decimal', 1.5),
    ('"7"^^xsd:unsignedInt', 7.0),
    ('"2020-01-01"^^xsd:date', ("date", "2020-01-01")),
    # the lexical form as the parsed graph holds it: rdflib drops a date's zone,
    # writes Z as +00:00 and six fraction digits (it reads no xsd:dateTimeStamp)
    ('"2020-01-01-14:00"^^xsd:date', ("date", "2020-01-01")),
    ('"2020-01-01T00:00:00"^^xsd:dateTime', ("dateTime", "2020-01-01T00:00:00")),
    ('"2020-01-01T00:00:00Z"^^xsd:dateTime', ("dateTime", "2020-01-01T00:00:00+00:00")),
    ('"2020-01-01T23:59:59.5+02:00"^^xsd:dateTime', ("dateTime", "2020-01-01T23:59:59.500000+02:00")),
    ('"0001-01-01T00:00:00Z"^^xsd:dateTimeStamp', ("dateTime", "0001-01-01T00:00:00Z")),
])
def test_range_bound_value_space(term, bound, params):
    """A number bound compiles to its float; a date or dateTime bound to its
    (value space, lexical form) pair — the engines parse it like the values."""
    compiled = compile_shapes(_graph(f"cim:N a sh:NodeShape ; sh:targetClass cim:Breaker ; "
                                     f"sh:property [ sh:path cim:Conductor.length ; sh:{term} {bound} ] ."))
    assert list(zip(compiled.ir["component"], compiled.ir["params"])) == [(f"sh:{term}", params)]
    assert compiled.stats["skipped_shapes"] == []


@pytest.mark.parametrize("term", RANGE_TERMS)
@pytest.mark.parametrize("bound", ['"abc"', '"3"', '"abc"^^xsd:integer', '"12:00:00"^^xsd:time', '"P1D"^^xsd:duration',
                                   # outside the lexical form, the comparable form or the calendar
                                   '"2020-02-30"^^xsd:date', '"2020-6-1"^^xsd:date', '"10000-01-01"^^xsd:date',
                                   '"2020-01-01T23:59:60"^^xsd:dateTime', '"2020-01-01T00:00:00"^^xsd:dateTimeStamp'])
def test_unsupported_range_bound_skips_that_constraint(term, bound):
    """A range bound in no value space the engines compare compiles (#215): that
    one constraint is skipped, not malformed (pyshacl evaluates it); a logical
    operator over it is not evaluated; a numeric bound next to it still compiles."""
    compiled = compile_shapes(_graph(f"""cim:N a sh:NodeShape ; sh:targetClass cim:Breaker ;
    sh:property cim:P ; sh:or ( [ sh:path cim:Conductor.length ; sh:{term} {bound} ] ) .
cim:P sh:path cim:Conductor.length ; sh:{term} {bound}, 1 ; sh:minCount 1 ."""))
    assert set(zip(compiled.ir["component"], compiled.ir["params"])) == {("sh:minCount", 1), (f"sh:{term}", 1.0)}
    skipped = compiled.stats["skipped_shapes"]
    assert f"{CIM}P: sh:{term} {bound} not evaluated" in skipped
    assert any(entry.startswith(f"{CIM}N: sh:or member ") for entry in skipped)
    assert compiled.stats["malformed_shapes"] == []


def test_hour_24_bound_follows_rdflib():
    """The compile sees the bound as rdflib holds it, which depends on Python:
    from 3.14 on fromisoformat reads hour 24 as the next day's midnight and rdflib
    writes it so (a next-day bound); before, the literal is ill-typed and the
    constraint skipped."""
    compiled = compile_shapes(_graph('cim:N a sh:NodeShape ; sh:targetClass cim:Breaker ; sh:property [ '
                                     'sh:path cim:Conductor.length ; sh:minInclusive "2020-01-01T24:00:00Z"^^xsd:dateTime ] .'))
    if sys.version_info >= (3, 14):
        assert list(compiled.ir["params"]) == [("dateTime", "2020-01-02T00:00:00+00:00")]
        assert compiled.stats["skipped_shapes"] == []
    else:
        assert compiled.ir.empty
        assert [entry.split(": ", 1)[1] for entry in compiled.stats["skipped_shapes"]] == [
            'sh:minInclusive "2020-01-01T24:00:00Z"^^xsd:dateTime not evaluated']


@pytest.mark.parametrize("operator", ["or", "and", "xone"])
def test_empty_member_list_skips_the_node_shape(operator):
    """An empty sh:or / sh:and / sh:xone list (pyshacl: ShapeLoadError): the node
    shape holding it is skipped with its property shapes, the others compile."""
    compiled = compile_shapes(_graph(f"""
cim:E a sh:NodeShape ; sh:targetClass cim:Breaker ; sh:{operator} ( ) ;
    sh:property [ sh:path cim:IdentifiedObject.description ; sh:minCount 1 ] .
cim:N a sh:NodeShape ; sh:targetClass cim:Breaker ; sh:property [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] ."""))
    assert {shapes[0] for shapes in compiled.ir["shapes"]} == {CIM + "N"}
    assert compiled.stats["skipped_shapes"] == [f"{CIM}E: empty sh:{operator} list"]


def test_member_with_its_own_path_under_a_path_judges_the_value_nodes():
    """Under a path, a member with its own sh:path keeps it: the operator runs its
    rows on the value nodes (#166)."""
    compiled = compile_shapes(_graph("""cim:N a sh:NodeShape ; sh:targetClass cim:Breaker ;
        sh:property [ sh:path cim:Equipment.EquipmentContainer ; sh:or ( cim:M ) ] .
        cim:M sh:path cim:IdentifiedObject.name ; sh:minCount 1 ."""))
    ((member,),) = compiled.ir["params"][0]
    assert (member["component"], member["path"]) == ("sh:minCount", "IdentifiedObject.name")
    assert compiled.active([CIM + "M"]).ir["params"][0] == [[]]


def test_property_on_a_property_shape_compiles_by_context():
    """sh:property on a property shape: reached from the targeted NodeShape it
    is a sh:property row (its rows report on the value nodes); below a sh:node
    target or a logical member it stays a sh:node conformance row."""
    on_value = "sh:path cim:Equipment.EquipmentContainer ; sh:property [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ]"
    compiled = compile_shapes(_graph(f"""
cim:N a sh:NodeShape ; sh:targetClass cim:Breaker ; sh:property [ {on_value} ] ; sh:node cim:X ;
    sh:or ( [ {on_value} ] ) .
cim:X a sh:NodeShape ; sh:property [ {on_value} ] ."""))
    rows = compiled.ir.set_index("component")
    direct = rows.loc["sh:property"]
    assert direct["path"] == "Equipment.EquipmentContainer"
    assert [(row["component"], row["path"]) for row in direct["params"]["rows"]] == [("sh:minCount", "IdentifiedObject.name")]
    for nested in (rows.loc["sh:node", "params"]["rows"], rows.loc["sh:or", "params"][0]):
        assert [(row["component"], row["path"]) for row in nested] == [("sh:node", "Equipment.EquipmentContainer")]


@pytest.mark.parametrize("term, values", [
    ("minCount", "1, 2"), ("maxCount", "1, 2"), ("datatype", "xsd:float, xsd:integer"), ("nodeKind", "sh:IRI, sh:Literal"),
    ("in", '( "a" ), ( "b" )'), ("minLength", "1, 2"), ("maxLength", "1, 2"), ("closed", "true, false"),
    ("path", "cim:IdentifiedObject.name, cim:IdentifiedObject.description"), ("deactivated", "true, false"),
    ("uniqueLang", "true, false"), ("languageIn", '( "en" ), ( "de" )'), ("qualifiedMinCount", "1, 2"),
    ("qualifiedMaxCount", "1, 2"),
])
def test_single_value_parameter_given_twice_skips_the_property_shape(term, values):
    """A parameter pyshacl takes once, given twice (pyshacl: ConstraintLoadError /
    ShapeLoadError): that property shape is skipped with a reason, the node
    shape's other property shape compiles."""
    path = "" if term == "path" else "sh:path cim:IdentifiedObject.name ;"
    compiled = compile_shapes(_graph(f"""cim:N a sh:NodeShape ; sh:targetClass cim:Breaker ;
    sh:property cim:P, [ sh:path cim:IdentifiedObject.description ; sh:minCount 1 ] .
cim:P {path} sh:{term} {values} ."""))
    assert list(zip(compiled.ir["component"], compiled.ir["path"])) == [("sh:minCount", "IdentifiedObject.description")]
    kind = "lists" if term in ("in", "languageIn") else "values"
    assert compiled.stats["skipped_shapes"] == [f"{CIM}P: two sh:{term} {kind}"]
    assert compiled.deactivated == frozenset()

CGMES_DY_COMPLEX = CGMES_SHACL_DIR / "61970-302_Dynamics-AP-Con-Complex-SHACL.ttl"


@pytest.mark.skipif(not CGMES_DY_COMPLEX.exists(), reason="CGMES-AP submodule not checked out")
def test_dynamics_shapes_compile_xone():
    """CGMES-AP Dynamics: the two sh:xone shapes compile, nothing unknown."""
    compiled = compile_shapes(str(CGMES_DY_COMPLEX))
    xone = compiled.ir[compiled.ir["component"] == "sh:xone"]
    assert xone["shape_id"].nunique() == 2
    assert len(xone) == 35                                            # one row per sh:targetClass
    assert xone["path"].isna().all()
    assert compiled.stats["unknown_components"] == []
    assert not any("xone" in entry for entry in compiled.stats["skipped_shapes"])


CGMES24_SHACL_DIR = Path("test_data/application-profiles-library-cgmes-v2-4/CGMES/Enhanced/SHACL")
# DifferenceModel.forwardDifferences / reverseDifferences → Statements.* sequence paths; the
# DifferenceModel statements are blank nodes (sh:nodeKind sh:BlankNode)
CONTAINER = "Equipment.EquipmentContainer"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
FILE_HEADER_BLANK_NODES = {
    f"http://iec.ch/TC57/61970-552/ModelDescription/Constraints#{name}-datatype: sh:nodeKind sh:BlankNode not evaluated"
    for name in ("DifferenceModel.preconditions", "DifferenceModel.forwardDifferences", "DifferenceModel.reverseDifferences",
                 "Statements.subject", "Statements.predicate", "Statements.object")}


@pytest.mark.skipif(not CGMES24_SHACL_DIR.exists(), reason="application-profiles-library-cgmes-v2-4 submodule not checked out")
def test_cgmes24_enhanced_shapes_compile():
    """CGMES 2.4 Enhanced SHACL: every file compiles without unknown components and
    loads in pyshacl; only the FileHeader blank-node kinds are skipped."""
    pyshacl = pytest.importorskip("pyshacl")
    import rdflib
    files = sorted(CGMES24_SHACL_DIR.glob("*.ttl"))
    assert len(files) == 13
    for path in files:
        compiled = compile_shapes(str(path))
        assert compiled.stats["unknown_components"] == [], path.name
        assert set(compiled.stats["skipped_shapes"]) == (
            FILE_HEADER_BLANK_NODES if path.name == "FileHeaderProfile.ttl" else set()), path.name
        conforms, _, _ = pyshacl.validate(rdflib.Graph(), shacl_graph=compiled.graph)
        assert conforms, path.name


@pytest.mark.parametrize("path, key, steps, text", [
    ("cim:A.b", "A.b", (), "A.b"),
    (f"<{RDF_TYPE}>", "Type", (), "Type"),
    ("[ sh:inversePath cim:A.b ]", "A.b", ((("A.b", True),),), "^A.b"),
    (f"( cim:A.b <{RDF_TYPE}> )", "A.b", ((("A.b", False), ("Type", False)),), "A.b/Type"),
    ("( cim:A.b cim:C.d cim:E.f )", "A.b", ((("A.b", False), ("C.d", False), ("E.f", False)),), "A.b/C.d/E.f"),
    ("( ( cim:A.b cim:C.d ) cim:E.f )", "A.b", ((("A.b", False), ("C.d", False), ("E.f", False)),), "A.b/C.d/E.f"),
    ("[ sh:inversePath ( cim:A.b [ sh:inversePath cim:C.d ] ) ]", "C.d", ((("C.d", False), ("A.b", True)),), "C.d/^A.b"),
    # alternatives: the KEY of the first that is not inverse; one KEY in two namespaces is one
    ("[ sh:alternativePath ( cim:A.b cim:C.d ) ]", "A.b", ((("A.b", False),), (("C.d", False),)), "A.b|C.d"),
    ("[ sh:alternativePath ( [ sh:inversePath cim:A.b ] cim:C.d ) ]", "C.d", ((("A.b", True),), (("C.d", False),)), "^A.b|C.d"),
    ("[ sh:alternativePath ( cim:A.b md:A.b ) ]", "A.b", (), "A.b"),
    ("( [ sh:alternativePath ( cim:A.b cim:C.d ) ] cim:E.f )", "A.b",
     ((("A.b", False), ("E.f", False)), (("C.d", False), ("E.f", False))), "A.b/E.f|C.d/E.f"),
])
def test_path_steps(path, key, steps, text):
    """A sh:path as the KEY its findings name, its steps (none when it is this KEY) and its text."""
    from triplets.validation.shacl_ir import path_key
    (rule,) = compile_shapes(_graph(f"cim:N a sh:NodeShape ; sh:targetClass cim:A ; "
                                    f"sh:property [ sh:path {path} ; sh:minCount 1 ] .")).ir.itertuples()
    assert (rule.path, rule.steps, path_key(rule)) == (key, steps, text)


@pytest.mark.parametrize("path", ["[ sh:zeroOrMorePath cim:A.b ]", "[ sh:oneOrMorePath cim:A.b ]", "[ sh:zeroOrOnePath cim:A.b ]",
                                  "( cim:A.b [ sh:zeroOrMorePath cim:C.d ] )", "[ sh:inversePath [ sh:oneOrMorePath cim:A.b ] ]",
                                  "[ sh:alternativePath ( cim:A.b [ sh:zeroOrOnePath cim:C.d ] ) ]",
                                  "( cim:A.b )", "_:p . _:p sh:inversePath _:p", "_:p . _:p sh:alternativePath ( cim:A.b _:p )"])
def test_repeating_path_is_skipped(path, caplog):
    """A path without a fixed number of steps, a sequence of one and a path that holds itself stay out of
    the IR: warned about and named."""
    compiled = compile_shapes(_graph(f"cim:N a sh:NodeShape ; sh:targetClass cim:A ; sh:property cim:P . "
                                     f"cim:P sh:minCount 1 ; sh:path {path} ."))
    assert compiled.ir.empty
    assert compiled.stats["skipped_shapes"] == [CIM + "P: unsupported sh:path form"]
    assert "unsupported sh:path form" in caplog.text


def test_alternatives_of_different_keys_run_the_counts():
    """A rule that reads the VALUEs of alternatives with different last KEYs is left out and named; the counts and
    sh:sparql beside it are not, nor any rule on ways that end in one KEY."""
    compiled = compile_shapes(_graph("""
cim:A a sh:NodeShape ; sh:targetClass cim:Breaker ; sh:property cim:Either, cim:One .
cim:Either sh:path [ sh:alternativePath ( cim:A.b cim:C.d ) ] ; sh:minCount 1 ; sh:maxCount 1 ; sh:pattern "x" ;
    sh:node cim:Named ; sh:sparql [ sh:select "SELECT $this WHERE { $this $PATH ?value }" ] .
cim:One sh:path ( [ sh:alternativePath ( cim:A.b cim:C.d ) ] cim:E.f ) ; sh:pattern "x" .
cim:Named a sh:NodeShape ; sh:property [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] ."""))
    assert sorted(zip(compiled.ir["shape_id"].str.removeprefix(CIM), compiled.ir["component"])) == [
        ("Either", "sh:maxCount"), ("Either", "sh:minCount"), ("Either", "sh:sparql"), ("One", "sh:pattern")]
    assert compiled.stats["skipped_shapes"] == [
        f"{CIM}Either: {component} on alternatives of different KEYs not evaluated" for component in ("sh:node", "sh:pattern")]


def test_evaluable_leaves_out_steps_that_do_not_fit():
    """A path that goes on from the VALUE of an Attribute, or from an object to one, is left out where the schema
    says so, in a logical operator with the operator; an inverse step from a text to its Attribute stays."""
    from triplets.validation.shacl_ir import evaluable
    compiled = compile_shapes(_graph("""
cim:A a sh:NodeShape ; sh:targetClass cim:Location ; sh:property cim:Deep, cim:Name, cim:Same, cim:Whose ; sh:or ( cim:Deep cim:Name ) .
cim:Deep sh:path ( cim:Location.mainAddress cim:StreetAddress.town ) ; sh:minCount 1 .
cim:Name sh:path cim:IdentifiedObject.name ; sh:minCount 1 .
cim:Same sh:path ( cim:IdentifiedObject.name [ sh:inversePath cim:IdentifiedObject.name ] ) ; sh:maxCount 1 .
cim:Whose sh:path [ sh:inversePath cim:IdentifiedObject.name ] ; sh:maxCount 1 ."""))
    assert evaluable(compiled, {}, {}) is compiled                    # no schema: the KEYs are unknown, each path is followed
    types = {"Location.mainAddress": "literal", "IdentifiedObject.name": "literal"}
    left = evaluable(compiled, types, {})
    assert sorted(left.ir["shape_id"].str.rsplit("#").str[-1]) == ["Name", "Same"]
    assert f"{CIM}Deep: sh:path step StreetAddress.town from a VALUE (literal) not evaluated" in left.stats["skipped_shapes"]
    assert f"{CIM}Whose: sh:path step ^IdentifiedObject.name from a VALUE (reference) not evaluated" in left.stats["skipped_shapes"]
    assert evaluable(compiled, types, {}) is left                     # and its plans are kept


def test_evaluable_reads_the_schema_of_each_run():
    """One compile, two schemas: each run leaves out the sh:sparql on the VALUEs that its schema says are text."""
    from triplets.validation.shacl_ir import evaluable
    compiled = compile_shapes(_graph("""
cim:S a sh:NodeShape ; sh:targetObjectsOf cim:K.one, cim:K.two ; sh:sparql [ sh:select "SELECT $this WHERE { $this ?p ?o }" ] ."""))
    kinds = {"K.one": "literal", "K.two": "reference"}
    for types in (kinds, {"K.one": "reference", "K.two": "literal"}, kinds):
        kept = evaluable(compiled, types, {})
        assert kept.ir["target_on"].tolist() == [key for key, kind in types.items() if kind == "reference"]
        assert evaluable(compiled, dict(types), {}) is kept


@pytest.mark.parametrize("path, steps, kind", [
    ("Type", (), "class"),                                                    # rdf:type: classes
    (CONTAINER, (((CONTAINER, False), ("Type", False)),), "class"),           # ( assoc rdf:type ): the object's classes
    (CONTAINER, (((CONTAINER, True),),), "reference"),                        # inverse: the subjects
    ("Type", ((("Type", True),),), "reference"),                              # inverse rdf:type: the instances
    (CONTAINER, (), "reference"),                                             # the KEY's schema entry
    ("Switch.kind", (), "enum"),
    ("IdentifiedObject.name", (), "literal"),
    ("Foo.bar", (), None),                                                    # a KEY the schema lacks
    (CONTAINER, (((CONTAINER, False), ("IdentifiedObject.name", False)),), "literal"),   # the last step decides
    (CONTAINER, (((CONTAINER, False), ("Switch.kind", False)), (("Switch.kind", False),)), "enum"),
])
def test_path_kind(path, steps, kind):
    """The kind of a path's VALUEs, by its last step."""
    from types import SimpleNamespace
    from triplets.validation.shacl_ir import path_kind
    value_types = {CONTAINER: "reference", "Switch.kind": "enum", "IdentifiedObject.name": "literal"}
    assert path_kind(SimpleNamespace(path=path, steps=steps), value_types) == kind


def test_member_values():
    """sh:in / sh:hasValue members as the VALUE texts they are on a path of each kind."""
    import rdflib
    from triplets.validation.shacl_ir import member_values
    other, cim16 = "http://example.org/other#", "http://iec.ch/TC57/2013/CIM-schema-cim16#"
    namespaces = {"Breaker": CIM, "SwitchKind.open": CIM}
    members = [rdflib.URIRef(CIM + "Breaker"), rdflib.URIRef(other + "Breaker"), rdflib.URIRef(cim16 + "Bay"),
               rdflib.Literal(CIM + "Breaker"), rdflib.Literal("5", datatype=rdflib.XSD.integer)]
    values = lambda kind: member_values(members, kind, namespaces, CIM)  # noqa: E731
    # class: every class IRI by its name, in the schema namespace or not;
    # a literal is its text, also when it reads as an IRI
    assert values("class") == ["Breaker", "Breaker", "Bay", CIM + "Breaker", "5"]
    # literal path: every member is its text
    assert values("literal") == [CIM + "Breaker", other + "Breaker", cim16 + "Bay", CIM + "Breaker", "5"]
    # a KEY the schema lacks: the guessed local VALUE of an IRI
    assert values(None) == ["Breaker", "Breaker", "Bay", CIM + "Breaker", "5"]
    enums = [rdflib.URIRef(CIM + "SwitchKind.open"), rdflib.URIRef(other + "SwitchKind.open"), "SwitchKind.open"]
    assert member_values(enums, "enum", namespaces, CIM) == ["SwitchKind.open", other + "SwitchKind.open", "SwitchKind.open"]
    nodes = [rdflib.URIRef("urn:uuid:b1"), rdflib.URIRef("http://example.org/x#b2")]
    assert member_values(nodes, "reference", namespaces, CIM) == ["b1", "http://example.org/x#b2"]


# ── the shapes as a table, and the rules the compile makes of it ─────────────

JOINED_SHAPES = """
cim:A a sh:NodeShape ; sh:targetClass cim:Breaker, cim:Switch ; sh:property cim:P ; sh:name "a"@en .
cim:B a sh:NodeShape ; sh:targetClass cim:Breaker ; sh:property cim:P ; sh:not cim:N ; sh:node cim:A .
cim:P a sh:PropertyShape ; sh:path ( cim:A.b [ sh:inversePath cim:C.d ] ) ; sh:minCount 1 ;
    sh:in ( cim:x "x"@en "x"@EN "1"^^xsd:integer "x" ) ; sh:property cim:Q .
cim:Q sh:path cim:E.f ; sh:minCount 2 ; sh:name "q" .
cim:N sh:class cim:Bay ; sh:not cim:B ."""


def _shapes_table(graph):
    from triplets.parser.python_rdflib import statements
    return statements((ID, *stated) for ID in sorted(set(graph.subjects())) for stated in graph.predicate_objects(ID))


def _skipped_texts(compiled):
    return [text.replace(CIM, "") for text in compiled.stats["skipped_shapes"]]


def test_shapes_table_is_the_graph():
    """One row for each triple: the texts, and in CONTEXT the kind, datatype and language of the VALUE. As n3: in rdflib
    "x"@en and "x"@EN are equal, and only a look-up by ID gives each its own spelling."""
    from rdflib import BNode, Literal, URIRef
    graph = _graph(JOINED_SHAPES)
    table = _shapes_table(graph)
    assert list(table.columns) == ["ID", "KEY", "VALUE", "INSTANCE_ID", "CONTEXT"]
    assert table["INSTANCE_ID"].nunique() == 1
    assert {tuple(context) for context in table["CONTEXT"]} == {("rdf_value_kind", "rdf_datatype", "rdf_language")}
    node = lambda text: BNode(text[2:]) if text.startswith("_:") else URIRef(text)  # noqa: E731
    triples = [(node(row.ID), URIRef(row.KEY),
                Literal(row.VALUE, datatype=row.CONTEXT["rdf_datatype"], lang=row.CONTEXT["rdf_language"])
                if row.CONTEXT["rdf_value_kind"] == "literal" else node(row.VALUE)) for row in table.itertuples()]
    texts = lambda triples: sorted(tuple(term.n3() for term in triple) for triple in triples)   # noqa: E731
    assert texts(triples) == texts((ID, KEY, VALUE) for ID in set(graph.subjects()) for KEY, VALUE in graph.predicate_objects(ID))
    kinds = table["VALUE"].str.startswith("_:").map({True: "blank", False: "iri"})
    assert {(kind, context["rdf_value_kind"]) for kind, context in zip(kinds, table["CONTEXT"])} == {
        ("blank", "blank"), ("iri", "iri"), ("iri", "literal")}


def test_empty_texts():
    """An empty sh:message is a message. An empty sh:name or sh:description is none: that of the shape around it counts."""
    from triplets.validation.shacl_ir import _unpacked, parse_ir
    graph = _graph("""cim:S a sh:NodeShape ; sh:targetClass cim:Breaker ; sh:message "outer" ; sh:name "outer" ; sh:description "outer" ;
        sh:sparql [ sh:select "SELECT $this WHERE { $this ?p ?o }" ; sh:message "" ] ;
        sh:property [ sh:path cim:A.b ; sh:minCount 1 ; sh:message "" ; sh:name "" ; sh:description "" ] .""")
    rules = parse_ir(_unpacked(_shapes_table(graph)), graph.namespace_manager)[0].set_index("component")
    assert rules.loc["sh:sparql", ["message", "name"]].tolist() == ["", "outer"]
    assert rules.loc["sh:minCount", ["message", "name", "description"]].tolist() == ["", "outer", "outer"]


def test_first_row_of_the_shapes_table_counts():
    """Of two VALUEs of a KEY that takes one, the compile reads the first row."""
    from triplets.validation.shacl_ir import SH_NS, _unpacked, parse_ir
    graph = _graph("""cim:S a sh:NodeShape ; sh:targetClass cim:Breaker ; sh:severity sh:Info, sh:Warning ;
        sh:property [ sh:path cim:A.b ; sh:minCount 1 ; sh:severity sh:Warning, sh:Info ; sh:name "a", "b" ] .""")
    table = _shapes_table(graph)
    for rows in (table, table[::-1]):
        first = rows.drop_duplicates(["ID", "KEY"]).set_index("KEY")["VALUE"]
        (rule,) = parse_ir(_unpacked(rows), graph.namespace_manager)[0].itertuples()
        severity = rows[(rows["KEY"] == SH_NS + "severity") & rows["ID"].str.startswith("_:")]["VALUE"].iloc[0]
        assert (rule.severity, rule.name) == (severity.removeprefix(SH_NS), first[SH_NS + "name"])


def test_compile_of_an_arrow_shapes_table():
    """The same rules when the texts are Arrow strings and CONTEXT is an Arrow struct."""
    pyarrow = pytest.importorskip("pyarrow")
    from triplets.validation.shacl_ir import _unpacked, parse_ir
    graph = _graph(JOINED_SHAPES)
    table = _shapes_table(graph)
    arrow = pyarrow.Table.from_pandas(table, preserve_index=False)
    assert pyarrow.types.is_struct(arrow.schema.field("CONTEXT").type)
    (ir, skipped), (arrow_ir, arrow_skipped) = (parse_ir(_unpacked(shapes), graph.namespace_manager)
                                                for shapes in (table, arrow.to_pandas(types_mapper=pandas.ArrowDtype)))
    assert len(ir) and skipped and arrow_skipped == skipped
    pandas.testing.assert_frame_equal(arrow_ir, ir)


COMPILE_WITHOUT_ARROW = """
import sys
class NotInstalled:
    def find_spec(self, name, *_):
        if name in ("pyarrow", "polars"):
            raise ModuleNotFoundError(name)
sys.meta_path.insert(0, NotInstalled())
from triplets.validation.shacl import compile
print(compile(sys.argv[1]).ir.astype(str).to_csv(index=False), end="")
"""


def test_compile_without_pyarrow_and_polars(shape_file):
    import subprocess
    run = subprocess.run([sys.executable, "-c", COMPILE_WITHOUT_ARROW, shape_file], capture_output=True, text=True,
                         cwd=Path(triplets.__file__).parents[1])   # -c imports from the working directory first
    assert run.returncode == 0, run.stderr
    components = compile_shapes(shape_file).ir["component"].tolist()
    assert pandas.read_csv(io.StringIO(run.stdout))["component"].tolist() == components


def test_every_way_to_a_shape_has_its_rules():
    """A shape gives its rules once for each way a target reaches it, with the shapes of that way as lineage: target by
    target in the order of the rows, a shape before its property shapes, its own rules before its operators."""
    compiled = compile_shapes(_graph(JOINED_SHAPES))
    rows = lambda rules: [(rule["target_on"], " ".join(rule["shapes"]).replace(CIM, ""), rule["component"]) for rule in rules]  # noqa: E731
    rules = compiled.ir.to_dict("records")
    assert rows(rules) == [
        ("Breaker", "A P", "sh:minCount"), ("Breaker", "A P", "sh:in"), ("Breaker", "A P", "sh:property"),
        ("Switch", "A P", "sh:minCount"), ("Switch", "A P", "sh:in"), ("Switch", "A P", "sh:property"),
        ("Breaker", "B", "sh:node"), ("Breaker", "B P", "sh:minCount"), ("Breaker", "B P", "sh:in"), ("Breaker", "B P", "sh:property")]
    path = ("A.b", ((("A.b", False), ("C.d", True)),))
    assert {(rule["path"], rule["steps"]) for rule in rules if rule["component"] != "sh:node"} == {path}

    # sh:property below a path: the rules on its value nodes, as nested rows
    nested = rules[2]["params"]["rows"]
    assert rows(nested) == [("Breaker", "A P Q", "sh:minCount")]
    assert (nested[0]["path"], nested[0]["params"], nested[0]["name"]) == ("E.f", 2, "q")
    # below sh:node the same property shape is judged: its own sh:property is a sh:node on each value node
    node = rules[6]["params"]
    assert node["shape"] == "A"
    assert rows(node["rows"]) == [("Breaker", "B A P", "sh:minCount"), ("Breaker", "B A P", "sh:in"), ("Breaker", "B A P", "sh:node")]
    assert rows(node["rows"][2]["params"]["rows"]) == [("Breaker", "B A P Q", "sh:minCount")]
    # the name of the shape around is that of a property shape without one
    assert compiled.ir["name"].isna().tolist() == [False] * 6 + [True] * 4
    assert _skipped_texts(compiled) == ["B: sh:not member N holds a part that was not evaluated",
                                        "B: shape reference cycle, the reference back is not evaluated",
                                        "N: sh:not member B holds a part that was not evaluated"]


@pytest.mark.parametrize("targets", ['"a" , cim:x', 'cim:x , "a"', 'cim:x ; sh:targetNode "a"'])
def test_each_target_is_judged_by_itself(targets):
    """A constraint that cannot be judged on a literal sh:targetNode is left out for that target only."""
    compiled = compile_shapes(_graph(f"cim:S a sh:NodeShape ; sh:targetNode {targets} ; sh:not [ sh:datatype xsd:string ] ."))
    assert list(zip(compiled.ir["target_on"], compiled.ir["component"])) == [(CIM + "x", "sh:not")]
    assert [text.split(": ")[1].split(" ")[0] for text in _skipped_texts(compiled)].count("node-level") == 1


def test_a_key_is_shacl_by_its_namespace():
    """The IRI <sh:minCount> is no term of SHACL (JSON-LD whose context lacks the prefix)."""
    from rdflib import Literal, URIRef
    graph = _graph("cim:S sh:targetClass cim:Breaker ; sh:path cim:A.b ; sh:maxCount 1 .")
    graph.add((URIRef(CIM + "S"), URIRef("sh:minCount"), Literal(1)))
    assert compile_shapes(graph).ir["component"].tolist() == ["sh:maxCount"]


def test_a_graph_changed_after_the_compile_changes_nothing():
    from rdflib import Literal, SH, URIRef
    graph = _graph("cim:S sh:targetClass cim:Breaker ; sh:path cim:A.b ; sh:maxCount 1 .")
    compiled = compile_shapes(graph)
    count = len(graph)
    graph.add((URIRef(CIM + "S"), SH.pattern, Literal("[")))
    assert len(compiled.graph) == count


def test_a_shape_with_a_type_only_is_named_and_the_others_run():
    """pyshacl refuses a sh:PropertyShape without a sh:path, also one that no target reaches."""
    pytest.importorskip("pyshacl")
    compiled = compile_shapes(_graph("""cim:P a sh:PropertyShape .
        cim:S sh:targetClass cim:Breaker ; sh:property [ sh:path cim:A.b ; sh:minCount 1 ] ."""))
    assert _skipped_texts(compiled) == ["P: sh:PropertyShape without sh:path"]
    data = pandas.DataFrame([("a", "Type", "Breaker", "x")], columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    for engine in ("pandas", "pyshacl"):
        assert len(triplets.validation.shacl.validate(data, compiled, engine=engine)) == 1
