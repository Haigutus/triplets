"""Raw-pyshacl check of the shapes compiler. pyshacl validates the shapes Turtle as
rdflib parses it — no triplets.validation.shacl.compile, no switch-off, no report reader —
and its rows are compared with the polars engine (the matrix shows the engines agree,
all of them through the compiler; this leg is the one the compiler cannot touch). The
compile gets a copy of the same parse, never the graph pyshacl runs on (pyshacl,
advanced=True, may mutate it); the copy keeps the blank-node labels, so anonymous
SOURCE_SHAPEs compare exactly. The data leg is the N-Quads export (roundtrip-tested,
what the pyshacl engine loads too), parsed with rdflib's literal normalisation off:
the frames hold lexical forms.

Key: (ID, KEY, VALUE, component, SEVERITY, SOURCE_SHAPE); MESSAGE is the matrix's.
An ours-only row fails. A pyshacl-only row fails unless the run metadata declares it:
its sh:sourceShape is a skipped_shapes id (for a skipped component of the shape, only
that component's rows), or its component is a skipped_components entry.
Known divergences are strict xfails: the matrix XFAIL for polars, and EXPECTED here.
Runtime deactivated_shapes are dropped: both sides run the graph's declared set.

Real data: each CGMES 3.0 Equipment-AP shape file on small relicapgrid EQ instances.
Not verified here: RegulatingControl-RegulatingEquipment and
ActivePowerLimit.normalValue-valueRange, which fire only on the Svedala-sized
instances, where raw pyshacl takes > 300 s per Complex shape file.
"""
import functools
import re
from pathlib import Path

import pytest

rdflib = pytest.importorskip("rdflib")
pyshacl = pytest.importorskip("pyshacl")
pytest.importorskip("polars")

import pandas
import triplets
from rdflib.collection import Collection

from triplets.export import export_to_nquads
from triplets.export_schema import schemas
from triplets.iri import load_rdf_map
from triplets.validation.schema_scope import scoped_rdf_map
from triplets.validation.shacl_report import violations_to_report_graph

from _parity import LEXICAL_ALLOWANCE
from test_parity_shacl_matrix import B, CASES, CIM, DEFAULTS, PREFIX, SCHEMA, SKIPPED, TRIO, XFAIL, frame

SH = rdflib.Namespace("http://www.w3.org/ns/shacl#")
UUID = "urn:uuid:"

# the matrix's polars divergences, and the numbers that are equal only with rdflib's literal normalisation
EXPECTED = {**{case: reason for (case, engine), reason in XFAIL.items() if engine == "polars"},
            **dict.fromkeys(("in_number_texts", "in_integer_texts", "in_number_reads_no_text", "in_number_or",
                             "hasValue_number_texts", "hasValue_integer_texts"),
                            "without the literal normalisation pyshacl compares sh:in / sh:hasValue numbers as texts")}
# skipped_shapes reasons that name one component of a shape otherwise evaluated
PART = re.compile(r"(?:node-level (sh:\w+)|(sh:node) target|(sh:(?:and|or|xone|not)) member|(sh:(?:(?:min|max)(?:In|Ex)clusive|nodeKind)) |(sh:\w+) on alternatives)")

CGMES_3 = Path("test_data/CGMES-AP/CGMES")
RELICAPGRID = Path("test_data/relicapgrid/Instance")
# (shape files, EQ data files, rdf_map, CIM namespace, RDFS vocabulary) per CGMES version
REAL_DATA = [(sorted((CGMES_3 / "SHACL").glob("*_Equipment-AP*.ttl")),
              [RELICAPGRID / "Belgovia/Grid/cimxml/20220615T2230Z__Belgovia_EQ_1.xml",
               RELICAPGRID / "Britheim/Grid/cimxml/20220615T2230Z__Britheim_EQ_1.xml",
               RELICAPGRID / "DC-Nordheim-Galia/Grid/cimxml/20220615T2230Z__HVDC-Nordheim-Galia_EQ_1.xml"],
              schemas.ENTSOE_CGMES_3_0_0_552_ED1, CIM, CGMES_3 / "RDFS/61970-600-2_Equipment-AP-Voc-RDFS2020.rdf")]


@pytest.fixture(autouse=True)
def lexical_literals():
    """rdflib's default parse turns "30"^^xsd:float into "30.0", which a sh:sparql
    str() filter then sees. Process-global, so restored after; per test, because
    pyshacl.validate sets it back to True on return."""
    normalize, rdflib.NORMALIZE_LITERALS = rdflib.NORMALIZE_LITERALS, False
    yield
    rdflib.NORMALIZE_LITERALS = normalize


# ── reference leg: rdflib + pyshacl only ──────────────────────────────────────
def local(term):
    """An IRI as the frame holds it (urn:uuid: id or local name), a literal's lexical form."""
    if term is None:
        return None
    if isinstance(term, rdflib.Literal):
        return str(term)
    text = str(term)
    return text.removeprefix(UUID) if text.startswith(UUID) else text.rsplit("#", 1)[-1]


def stem(component):
    """sh:MinCountConstraintComponent / sh:minCount → mincount."""
    return str(component).rsplit("#", 1)[-1].split(":")[-1].removesuffix("ConstraintComponent").lower()


def clone(graph):
    """Same triples, prefixes and blank-node labels, a new graph object."""
    new = rdflib.Graph()
    for prefix, namespace in graph.namespaces():
        new.bind(prefix, namespace)
    new += graph
    return new


def nquads(data, rdf_map, scope, cim):
    scoped, _ = scoped_rdf_map(rdf_map, scope)
    buffer = export_to_nquads(data, rdf_map=scoped, export_to_memory=True, undefined_namespace=cim)
    buffer.seek(0)
    dataset = rdflib.Dataset(default_union=True)
    dataset.parse(source=buffer, format="nquads")
    return dataset


def subclass_edges(rdf_map):
    """rdfs:subClassOf from the rdf_map's inheritance chains (pyshacl walks them transitively)."""
    graph = rdflib.Graph()
    for section in rdf_map.values():
        for entry in section.values():
            chain = entry.get("inheritance", []) if isinstance(entry, dict) else []
            for child, parent in zip(chain, chain[1:]):
                graph.add((rdflib.URIRef(child), rdflib.RDFS.subClassOf, rdflib.URIRef(parent)))
    return graph


def pyshacl_report(data, shapes, ontology):
    return pyshacl.validate(data, shacl_graph=shapes, ont_graph=ontology, advanced=True, inference="none")[1]


def first_property(graph, path, end=0):
    """(property, inverse) of a sh:path's first step (*end* -1: its last), the KEY of the engines'
    findings; of several alternatives the first that is not inverse."""
    if isinstance(path, rdflib.URIRef):
        return path, False
    if (path, rdflib.RDF.first, None) in graph:
        return first_property(graph, list(Collection(graph, path))[end], end)
    if (backwards := graph.value(path, SH.inversePath)) is not None:
        step, inverse = first_property(graph, backwards, -1 - end)
        return step, not inverse
    if (members := graph.value(path, SH.alternativePath)) is not None:
        return min((first_property(graph, member, end) for member in Collection(graph, members)), key=lambda step: step[1])
    return path, False


def pyshacl_rows(report, shapes):
    details = set(report.objects(None, SH.detail))   # nested causes: the engines report the outer result
    rows = set()
    for result in set(report.subjects(rdflib.RDF.type, SH.ValidationResult)) - details:
        focus, path, value, component, severity, shape = (report.value(result, SH[term]) for term in (
            "focusNode", "resultPath", "value", "sourceConstraintComponent", "resultSeverity", "sourceShape"))
        path = first_property(shapes, path)[0] if isinstance(path, rdflib.BNode) else path
        if path is None and value == focus:   # a node-level result echoes the focus node
            value = None
        rows.add((local(focus), local(path), local(value), stem(component), local(severity), str(shape)))
    return rows


def path_form(graph, path):
    """A sh:resultPath as comparable data: an IRI, or (operator, member forms) for a
    blank-node path — the labels differ between two graphs, the structure does not."""
    if path is None or isinstance(path, rdflib.URIRef):
        return path
    if (path, rdflib.RDF.first, None) in graph:
        return "sequence", tuple(path_form(graph, step) for step in Collection(graph, path))
    for operator in ("inversePath", "alternativePath", "zeroOrMorePath", "oneOrMorePath", "zeroOrOnePath"):
        member = graph.value(path, SH[operator])
        if member is not None:
            return operator, path_form(graph, member)
    return path


def report_rows(report):
    """The results of a report graph as terms: (focus, path form, value term, component,
    severity, shape) — a literal focus or value by its lexical form (datatypes differ, accepted)."""
    details = set(report.objects(None, SH.detail))
    rows = set()
    for result in set(report.subjects(rdflib.RDF.type, SH.ValidationResult)) - details:
        focus, path, value, component, severity, shape = (report.value(result, SH[term]) for term in (
            "focusNode", "resultPath", "value", "sourceConstraintComponent", "resultSeverity", "sourceShape"))
        if path is None and value == focus:   # a node-level result echoes the focus node
            value = None
        focus, value = (rdflib.Literal(str(term)) if isinstance(term, rdflib.Literal) else term for term in (focus, value))
        rows.add((focus, path_form(report, path), value, stem(component), local(severity), str(shape)))
    return rows


# ── our leg ───────────────────────────────────────────────────────────────────
def engine_run(data, compiled, **kwargs):
    violations = triplets.validation.shacl.validate(data, compiled, engine="polars", lexical=False, **kwargs)
    found = violations[violations["VIOLATION_TYPE"] != LEXICAL_ALLOWANCE]
    found.attrs = violations.attrs
    return found


def engine_rows(violations):
    found = violations.astype(object)
    # an IRI VALUE (a reference or class of another namespace) by its local name, as local() reads the
    # reference leg; a literal (VALUE_KIND) keeps its text
    name = lambda value, kind: (value.rsplit("#", 1)[-1] if isinstance(value, str) and value.startswith("http")  # noqa: E731
                                and kind != "literal" else value)
    rows = {(local(row.ID), "type" if row.KEY == "Type" else row.KEY, name(row.VALUE, getattr(row, "VALUE_KIND", None)),
             stem(row.VIOLATION_TYPE), row.SEVERITY, row.SOURCE_SHAPE)
            for row in found.where(found.notna(), None).itertuples(index=False)}
    return rows, violations.attrs["validation"]


def engine_report_rows(violations, rdf_map, cim):
    graph = violations_to_report_graph(violations, rdf_map=load_rdf_map(rdf_map), undefined_namespace=cim)
    return report_rows(graph), violations.attrs["validation"]


def compare(reference, ours, meta):
    """(ours-only rows, pyshacl-only rows the run metadata does not declare). A
    skipped_shapes text is "{shape id}: {reason}": the whole shape, or the one
    component PART names; a skipped_components entry covers its component anywhere."""
    skipped = set()
    for text in meta["skipped_shapes"]:
        shape, reason = text.split(": ", 1)
        part = PART.match(reason)
        skipped.add((shape, stem(next(filter(None, part.groups()))) if part else None))
    components = {stem(name) for name in meta["skipped_components"]}
    declared = {row for row in reference - ours
                if {(row[5], None), (row[5], row[3])} & skipped or row[3] in components}
    return ours - reference, reference - ours - declared


def synthetic(shape, rows, kwargs, report=False):
    """(pyshacl rows, polars rows, run metadata) of one shape Turtle on matrix-style rows;
    with *report*, the rows of pyshacl's report graph and of the one we write."""
    rdf_map = load_rdf_map(kwargs["rdf_map"])
    dataset = nquads(frame(rows), rdf_map, "*", CIM)
    data = (sum((dataset.get_context(rdflib.URIRef(UUID + instance)) for instance in kwargs["data_scope"]),
                rdflib.Graph()) if "data_scope" in kwargs else dataset)
    shapes = rdflib.Graph().parse(data=PREFIX + shape, format="turtle")
    compiled = triplets.validation.shacl.compile(clone(shapes))
    ontology = subclass_edges(rdf_map) if kwargs.get("inheritance") else None
    found = pyshacl_report(data, shapes, ontology)
    violations = engine_run(frame(rows), compiled, **kwargs)
    if report:
        return report_rows(found), *engine_report_rows(violations, rdf_map, CIM)
    return pyshacl_rows(found, shapes), *engine_rows(violations)


# ── synthetic: every matrix case ──────────────────────────────────────────────
# the cases that stop raw pyshacl, with its error
REJECTED = {"target_without_select": pyshacl.errors.ShapeLoadError, "sparql_shapes_graph": NotImplementedError,
            **dict.fromkeys(("sparql_path_on_node_shape", "cycle_or", "cycle_and_xone"), pyshacl.errors.ReportableRuntimeError)}


def matrix_cases():
    return [pytest.param(case, id=case,
                         marks=[pytest.mark.xfail(strict=True, reason=EXPECTED[case])] if case in EXPECTED else [])
            for case in {**CASES, **SKIPPED} if case not in REJECTED]


@pytest.mark.parametrize("case", matrix_cases())
def test_matrix_raw(case):
    shape, rows, *rest = {**CASES, **SKIPPED}[case]
    kwargs = {**DEFAULTS, **(rest[0] if rest and isinstance(rest[0], dict) else {})}
    kwargs.pop("deactivated_shapes", None)
    assert compare(*synthetic(shape, rows, kwargs)) == (set(), set())


@pytest.mark.parametrize("case", matrix_cases())
def test_matrix_report_raw(case):
    """The report graph we write states every result as pyshacl's does: the shape's
    sh:path as sh:resultPath (sequence, inverse, alternative), sh:value the data's node."""
    shape, rows, *rest = {**CASES, **SKIPPED}[case]
    kwargs = {**DEFAULTS, **(rest[0] if rest and isinstance(rest[0], dict) else {})}
    kwargs.pop("deactivated_shapes", None)
    assert compare(*synthetic(shape, rows, kwargs, report=True)) == (set(), set())


def test_skip_excuses_only_its_component():
    """A skipped node-level sh:equals leaves the shape's sh:closed rows to compare: with
    them missing on our side, they are pyshacl-only rows nothing declares."""
    shape = (f"{B} sh:equals cim:IdentifiedObject.name ; sh:closed true ;"
             " sh:ignoredProperties ( rdf:type cim:IdentifiedObject.name ) .")
    reference, ours, meta = synthetic(shape, TRIO, dict(DEFAULTS))
    closed = {row for row in reference if row[3] == "closed"}
    assert closed and compare(reference, ours, meta) == (set(), set())
    assert compare(reference, ours - closed, meta) == (set(), closed)


@pytest.mark.parametrize("case", REJECTED)
def test_raw_pyshacl_rejects(case):
    shape, rows, _ = SKIPPED[case]
    shapes = rdflib.Graph().parse(data=PREFIX + shape, format="turtle")
    with pytest.raises(REJECTED[case]):
        pyshacl_report(nquads(frame(rows), load_rdf_map(SCHEMA), "*", CIM), shapes, None)


def test_expected_entries_name_cases():
    assert set(EXPECTED) <= set(CASES) | set(SKIPPED)


# ── real data: one shape file x one EQ instance ───────────────────────────────
@functools.cache
def shape_file(path):
    return rdflib.Graph().parse(path, format="turtle")


@functools.cache
def eq_data(path, rdf_map, cim):
    data = pandas.read_RDF([str(path)])
    return data, nquads(data, load_rdf_map(rdf_map), ["EQ"], cim)


@functools.cache
def vocabulary(path, cim):
    graph = rdflib.Graph().parse(path, publicID=cim.rstrip("#"))   # rdf:about="#X" without xml:base
    edges = rdflib.Graph()
    for edge in graph.triples((None, rdflib.RDFS.subClassOf, None)):
        edges.add(edge)
    return edges


def real_data():
    return [pytest.param(shapes, data, rdf_map, cim, rdfs, id=f"{shapes.stem}-{data.stem}")
            for shape_files, data_files, rdf_map, cim, rdfs in REAL_DATA
            for shapes in shape_files for data in data_files]


@pytest.mark.parametrize("shapes_path, data_path, rdf_map, cim, rdfs", real_data())
def test_real_data_raw(shapes_path, data_path, rdf_map, cim, rdfs):
    if not data_path.exists():
        pytest.skip("relicapgrid test data not available (needs git submodule)")
    data, dataset = eq_data(data_path, rdf_map, cim)
    compiled = triplets.validation.shacl.compile(clone(shape_file(shapes_path)))
    shapes = clone(shape_file(shapes_path))
    report = pyshacl_report(dataset, shapes, vocabulary(rdfs, cim))
    violations = engine_run(data, compiled, rdf_map=rdf_map, rdf_map_scope=["EQ"], inheritance=True)
    assert compare(pyshacl_rows(report, shapes), *engine_rows(violations)) == (set(), set())
    assert compare(report_rows(report), *engine_report_rows(violations, rdf_map, cim)) == (set(), set())
