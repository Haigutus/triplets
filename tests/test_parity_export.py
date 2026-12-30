"""Cross-engine / cross-input-flavor parity (and timing) for the EXPORT formats.

For each format we produce the in-memory output via every available variant (engine param
or input flavor) and require it to match the reference variant after **round-trip
canonicalisation** (re-parse XML / sort N-Quad lines / read CSV+Excel back / compare graph).
**No xfails** — divergences are real failures (e.g. P1: export_to_networkx on polars input).
Parity runs on the Svedala IGM model; the ``-m performance`` timing test runs on RealGrid.

Shared helpers live in ``tests/_parity.py``.
"""
import logging
import subprocess
import sys
import uuid
import zipfile
from pathlib import Path

import pandas
import pytest

import triplets  # noqa: F401
from triplets import export
from triplets.export_schema import schemas
from triplets.iri import RDF_NS, load_rdf_map

from _parity import (
    REALGRID_SKIP_REASON, REALGRID_ZIP, SKIP_REASON, SVEDALA_DIR, SVEDALA_FILES,
    canon_frame,
)

RDF_MAP = schemas.ENTSOE_CGMES_3_0_0_552_ED1
_META_TYPES = {"Distribution", "NamespaceMap", "FullModel"}


def _polars(df):
    import polars
    return polars.from_pandas(df)


def _arrow(df):
    import pyarrow
    return pyarrow.Table.from_pandas(df, preserve_index=False)


# ── per-format canonicalisers → a comparable string ───────────────────────────
def _frame_str(df):
    cf = canon_frame(df)
    return "" if cf is None else cf.to_csv(index=False)


def _canon_triples(df):
    """Triples without the parser's metadata objects, which get new IDs on every parse."""
    df = df[["ID", "KEY", "VALUE"]]
    meta = set(df[(df["KEY"] == "Type") & (df["VALUE"].astype(str).isin(_META_TYPES))]["ID"])
    return _frame_str(df[~df["ID"].isin(meta)])


def _canon_cimxml(outputs):
    return _canon_triples(pandas.read_RDF(outputs))


def _canon_nquads(bio):
    bio.seek(0)
    return "\n".join(sorted(bio.getvalue().decode("utf-8").splitlines()))


def _canon_csv(outputs):
    parts = []
    for bio in sorted(outputs, key=lambda b: b.name):
        bio.seek(0)
        parts.append(bio.name + "\n" + _frame_str(pandas.read_csv(bio)))
    return "\n".join(parts)


def _canon_excel(outputs):
    parts = []
    for bio in sorted(outputs, key=lambda b: getattr(b, "name", "")):
        bio.seek(0)
        sheets = pandas.read_excel(bio, sheet_name=None)
        for name in sorted(sheets):
            parts.append(f"{getattr(bio, 'name', '')}::{name}\n" + _frame_str(sheets[name]))
    return "\n".join(parts)


def _canon_networkx(graph):
    nodes = sorted((str(n), sorted((str(k), str(v)) for k, v in d.items())) for n, d in graph.nodes(data=True))
    edges = sorted((str(u), str(v), sorted((str(k), str(val)) for k, val in d.items()))
                   for u, v, d in graph.edges(data=True))
    return repr((nodes, edges))


# ── format registry: variants (engine param / input flavor) + canon + deps ────
FORMATS = {
    "cimxml": {
        "ref": "python_lxml",
        "variants": {
            "python_lxml": lambda d: export.export_to_cimxml(d, rdf_map=RDF_MAP, engine="python_lxml", export_to_memory=True),
            "cython_pugixml": lambda d: export.export_to_cimxml(d, rdf_map=RDF_MAP, engine="cython_pugixml", export_to_memory=True),
            # polars input: cython consumes it directly (arrow large_utf8 via the
            # shared accessor), python_lxml converts to pandas — both must match
            "cython_pugixml_polars_input": lambda d: export.export_to_cimxml(_polars(d), rdf_map=RDF_MAP, engine="cython_pugixml", export_to_memory=True),
            "python_lxml_polars_input": lambda d: export.export_to_cimxml(_polars(d), rdf_map=RDF_MAP, engine="python_lxml", export_to_memory=True),
            "cython_pugixml_datatypes": lambda d: export.export_to_cimxml(d, rdf_map=RDF_MAP, engine="cython_pugixml", datatypes=True, export_to_memory=True),
            "arrow_input": lambda d: export.export_to_cimxml(_arrow(d), rdf_map=RDF_MAP, export_to_memory=True),
        },
        "needs": {"cython_pugixml": ["pyarrow", "triplets.export.cimxml_cython_pugixml"],
                  "cython_pugixml_datatypes": ["pyarrow", "triplets.export.cimxml_cython_pugixml"],
                  "cython_pugixml_polars_input": ["polars", "pyarrow", "triplets.export.cimxml_cython_pugixml"],
                  "arrow_input": ["pyarrow"],
                  "python_lxml_polars_input": ["polars"]},
        "canon": _canon_cimxml,
    },
    "nquads": {
        "ref": "pandas",
        "variants": {
            "pandas": lambda d: export.export_to_nquads(d, rdf_map=RDF_MAP, engine="pandas", export_to_memory=True),
            "polars": lambda d: export.export_to_nquads(d, rdf_map=RDF_MAP, engine="polars", export_to_memory=True),
            "arrow_input": lambda d: export.export_to_nquads(_arrow(d), rdf_map=RDF_MAP, export_to_memory=True),
            "reader_input": lambda d: export.export_to_nquads(_arrow(d).to_reader(), rdf_map=RDF_MAP, export_to_memory=True),
        },
        "needs": {"polars": ["polars"], "arrow_input": ["pyarrow"],
                  "reader_input": ["pyarrow", "polars"]},
        "canon": _canon_nquads,
    },
    "csv": {
        "ref": "pandas_input",
        "variants": {
            "pandas_input": lambda d: export.export_to_csv(d, export_to_memory=True),
            "polars_input": lambda d: export.export_to_csv(_polars(d), export_to_memory=True),
            "arrow_input": lambda d: export.export_to_csv(_arrow(d), export_to_memory=True),
        },
        "needs": {"polars_input": ["polars"], "arrow_input": ["pyarrow"]},
        "canon": _canon_csv,
    },
    "excel": {
        "ref": "pandas_input",
        "variants": {
            "pandas_input": lambda d: export.export_to_excel(d, export_to_memory=True),
            "polars_input": lambda d: export.export_to_excel(_polars(d), export_to_memory=True),
        },
        "needs": {"pandas_input": ["openpyxl"], "polars_input": ["openpyxl", "polars"]},
        "canon": _canon_excel,
    },
    "networkx": {
        "ref": "pandas_input",
        "variants": {
            "pandas_input": lambda d: export.export_to_networkx(d),
            "polars_input": lambda d: export.export_to_networkx(_polars(d)),
        },
        "needs": {"pandas_input": ["networkx"], "polars_input": ["networkx", "polars"]},
        "canon": _canon_networkx,
    },
}

# non-reference (format, variant) cells to compare against the format's reference
PARITY_PARAMS = [pytest.param(fmt, v, id=f"{fmt}-{v}")
                 for fmt, spec in FORMATS.items()
                 for v in spec["variants"] if v != spec["ref"]]


@pytest.fixture(scope="module")
def svedala_pandas():
    if not SVEDALA_DIR.exists():
        pytest.skip(SKIP_REASON)
    return pandas.read_RDF(SVEDALA_FILES)


def _require(spec, *variants):
    for v in variants:
        for mod in spec["needs"].get(v, []):
            pytest.importorskip(mod)


# ── guard: every public export_to_* has a format entry ────────────────────────
def test_formats_cover_public_exports():
    public = {n[len("export_to_"):] for n in export.__all__ if n.startswith("export_to_")}
    assert set(FORMATS) == public, f"format registry {set(FORMATS)} != public exports {public}"


# ── Test 1: parity — each variant == the format's reference ───────────────────
@pytest.mark.parametrize("fmt,variant", PARITY_PARAMS)
def test_parity(svedala_pandas, fmt, variant):
    spec = FORMATS[fmt]
    _require(spec, spec["ref"], variant)

    ref = spec["canon"](spec["variants"][spec["ref"]](svedala_pandas.copy()))
    try:
        out = spec["canon"](spec["variants"][variant](svedala_pandas.copy()))
    except Exception as exc:                              # noqa: BLE001
        pytest.fail(f"{fmt}/{variant} raised: {type(exc).__name__}: {exc}")
    assert ref == out, f"{fmt}/{variant} output differs from {fmt}/{spec['ref']}"


# ── the belongsToContainer row stays out of CIM XML, as label does ────────────
@pytest.mark.parametrize("engine", ["python_lxml", "cython_pugixml"])
def test_cimxml_of_zipped_input_unchanged(tmp_path, engine):
    """A model parsed from a zip (Distribution belongsToContainer row) exports byte-identical to
    the same files parsed unzipped under the same names."""
    import io
    import zipfile
    if not SVEDALA_DIR.exists():
        pytest.skip(SKIP_REASON)
    _require(FORMATS["cimxml"], engine)
    archive = tmp_path / "Svedala.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        for path in SVEDALA_FILES:
            bundle.write(path, Path(path).name)
    members = []
    for path in SVEDALA_FILES:
        member = io.BytesIO(Path(path).read_bytes())
        member.name = Path(path).name
        members.append(member)

    def exported(data):
        files = export.export_to_cimxml(data, rdf_map=RDF_MAP, engine=engine, export_type="xml_per_instance",
                                        export_to_memory=True)
        return {file.name: file.getvalue() for file in files}

    zipped = pandas.read_RDF([str(archive)])
    assert set(zipped.loc[zipped["KEY"] == "belongsToContainer", "VALUE"]) == {"Svedala.zip"}
    assert exported(zipped) == exported(pandas.read_RDF(members))


# ── a schema namespace the file does not bind ─────────────────────────────────
def test_cimxml_schema_namespace_unbound_in_the_file():
    """minimal_cim.xml binds cim: to CIM16; exported against the CIM100 schema, both engines
    write the same expanded names — no element or attribute loses its namespace."""
    _require(FORMATS["cimxml"], "python_lxml", "cython_pugixml")
    data = pandas.read_RDF([str(Path(__file__).parent / "data" / "minimal_cim.xml")])

    def expanded(engine):
        file, = export.export_to_cimxml(data, rdf_map=RDF_MAP, engine=engine, export_type="xml_per_instance",
                                        export_to_memory=True)
        return _expanded(file)

    names = expanded("cython_pugixml")
    assert names == expanded("python_lxml")
    assert ("{http://iec.ch/TC57/CIM100#}Substation", [(f"{{{RDF_NS}}}ID", "_SS1")], "") in names
    assert all(name.startswith("{") for tag, attributes, _ in names for name in (tag, *dict(attributes)))


CIM100 = "http://iec.ch/TC57/CIM100#"


def _expanded(file):
    """Every element of an exported file: (expanded tag, expanded attributes, text)."""
    from lxml import etree
    return [(element.tag, sorted(element.attrib.items()), (element.text or "").strip())
            for element in etree.fromstring(file.getvalue()).iter()]


@pytest.mark.parametrize("namespace_map", [
    {"cim": CIM100}, {"r": RDF_NS, "cim": CIM100}, {"rdf": "http://other#", "cim": CIM100},
    {"": RDF_NS, "cim": CIM100}, {None: RDF_NS, "cim": CIM100}, {"rdf": RDF_NS, "": CIM100}, {"rdf": RDF_NS, None: CIM100},
], ids=["no-rdf", "rdf-as-r", "rdf-prefix-taken", "rdf-default", "rdf-default-none", "cim-default", "cim-default-none"])
def test_cimxml_rdf_names_under_any_namespace_map(namespace_map):
    """The root and the rdf: attribute are in the RDF namespace whatever the map binds: RDF left
    out, under another prefix, the rdf prefix on another namespace, or a default namespace
    (prefix "" or None) — which an attribute never takes."""
    _require(FORMATS["cimxml"], "python_lxml", "cython_pugixml")
    data = pandas.DataFrame([("b1", "Type", "Breaker", "i1"), ("b1", "IdentifiedObject.name", "B1", "i1")],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])

    def expanded(engine):
        file, = export.export_to_cimxml(data, namespace_map=namespace_map, undefined_namespace=CIM100, engine=engine,
                                        export_type="xml_per_instance", export_to_memory=True)
        return _expanded(file)

    assert expanded("cython_pugixml") == expanded("python_lxml") == [
        (f"{{{RDF_NS}}}RDF", [], ""),
        (f"{{{CIM100}}}Breaker", [(f"{{{RDF_NS}}}about", "urn:uuid:b1")], ""),
        (f"{{{CIM100}}}IdentifiedObject.name", [], "B1")]


def test_cimxml_of_a_file_with_a_default_namespace(tmp_path):
    """A file with CIM as its default namespace (xmlns="…") exports with that declaration: both
    engines write the same expanded names, unprefixed."""
    _require(FORMATS["cimxml"], "python_lxml", "cython_pugixml")
    source = tmp_path / "default_namespace.xml"
    source.write_text(
        f'<rdf:RDF xmlns:rdf="{RDF_NS}" xmlns="{CIM100}" xmlns:md="http://iec.ch/TC57/61970-552/ModelDescription/1#">\n'
        '  <md:FullModel rdf:about="urn:uuid:m1">\n'
        '    <md:Model.profile>http://iec.ch/TC57/ns/CIM/CoreEquipment-EU/3.0</md:Model.profile>\n'
        '  </md:FullModel>\n'
        '  <Substation rdf:ID="_s1"><IdentifiedObject.name>S1</IdentifiedObject.name></Substation>\n'
        '</rdf:RDF>\n')
    data = pandas.read_RDF([str(source)])
    files = {engine: export.export_to_cimxml(data, rdf_map=RDF_MAP, engine=engine, export_type="xml_per_instance",
                                             export_to_memory=True)[0]
             for engine in ("python_lxml", "cython_pugixml")}
    names = _expanded(files["cython_pugixml"])
    assert names == _expanded(files["python_lxml"])
    assert names[-2:] == [(f"{{{CIM100}}}Substation", [(f"{{{RDF_NS}}}ID", "_s1")], ""),
                          (f"{{{CIM100}}}IdentifiedObject.name", [], "S1")]
    for file in files.values():
        text = file.getvalue().decode()
        assert f'xmlns="{CIM100}"' in text and "<Substation " in text


def test_cimxml_generated_prefixes_are_numbered_by_use():
    """cython_pugixml numbers the generated prefixes in the order the namespaces are first
    written: a schema namespace that no row uses takes no number."""
    _require(FORMATS["cimxml"], "cython_pugixml")
    attrib = {"attribute": f"{{{RDF_NS}}}about", "value_prefix": "urn:uuid:"}
    schema = {"Unused": {"type": "Class", "namespace": "http://unused#", "attrib": attrib},
              "Breaker": {"type": "Class", "namespace": CIM100, "attrib": attrib},
              "Breaker.unused": {"type": "Attribute", "namespace": "http://unused2#"},
              "IdentifiedObject.name": {"type": "Attribute", "namespace": "http://names#"}}
    data = pandas.DataFrame([("b1", "Type", "Breaker", "i1"), ("b1", "IdentifiedObject.name", "B1", "i1")],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    file, = export.export_to_cimxml(data, rdf_map=schema, namespace_map={"rdf": RDF_NS}, engine="cython_pugixml",
                                    export_type="xml_per_instance", export_to_memory=True)
    text = file.getvalue().decode()
    assert f'<rdf:RDF xmlns:rdf="{RDF_NS}" xmlns:ns0="{CIM100}" xmlns:ns1="http://names#">' in text
    assert '<ns0:Breaker rdf:about="urn:uuid:b1">' in text and "<ns1:IdentifiedObject.name>B1<" in text


# ── a flat hand-made schema (rdf:about classes, references without a value prefix) ──
DCAT = "http://www.w3.org/ns/dcat#"
_ABOUT = {"attribute": f"{{{RDF_NS}}}about", "value_prefix": "urn:uuid:"}
FLAT_SCHEMA = {
    "Concept": {"type": "Class", "namespace": "http://www.w3.org/2004/02/skos/core#", "attrib": _ABOUT},
    "type": {"type": "Association", "namespace": RDF_NS, "attrib": {"attribute": f"{{{RDF_NS}}}resource", "value_prefix": ""}},
    "broader": {"type": "Association", "namespace": "http://www.w3.org/2004/02/skos/core#",
                "attrib": {"attribute": f"{{{RDF_NS}}}resource", "value_prefix": "urn:uuid:"}},
    "Dataset": {"type": "EnumerationValue", "namespace": DCAT},
    "Plain": {"type": "Class", "namespace": "", "attrib": _ABOUT},
}
FLAT_NAMESPACES = {"rdf": RDF_NS, "skos": "http://www.w3.org/2004/02/skos/core#"}


def _flat_export(rows, engine, namespace_map=FLAT_NAMESPACES, **kwargs):
    data = pandas.DataFrame([(*row, "i1") for row in rows], columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    file, = export.export_to_cimxml(data, rdf_map=FLAT_SCHEMA, namespace_map=namespace_map, engine=engine,
                                    export_type="xml_per_instance", export_to_memory=True, **kwargs)
    return _expanded(file)[1:]                                    # without the root


@pytest.fixture(params=["python_lxml", "cython_pugixml"])
def cimxml_engine(request):
    _require(FORMATS["cimxml"], request.param)
    return request.param


def test_cimxml_reference_holding_an_absolute_iri(cimxml_engine):
    """A reference VALUE that is an absolute IRI is written as it is, as export_to_nquads writes it
    — whatever the value prefix of the key; a name is looked up as an enumeration value."""
    resource, skos = f"{{{RDF_NS}}}resource", "{http://www.w3.org/2004/02/skos/core#}"
    rows = [("c1", "Type", "Concept"), ("c1", "type", DCAT + "Catalog"), ("c1", "type", "Dataset"),
            ("c1", "type", "Unknown"), ("c1", "broader", "http://example.org/c0"), ("c1", "broader", "c2")]
    concept = (skos + "Concept", [(f"{{{RDF_NS}}}about", "urn:uuid:c1")], "")
    written = [concept,
               (f"{{{RDF_NS}}}type", [(resource, DCAT + "Catalog")], ""),
               (f"{{{RDF_NS}}}type", [(resource, DCAT + "Dataset")], ""),
               (skos + "broader", [(resource, "http://example.org/c0")], ""),
               (skos + "broader", [(resource, "urn:uuid:c2")], "")]
    assert _flat_export(rows, cimxml_engine) == written
    undefined = (f"{{{RDF_NS}}}type", [(resource, "http://triplets#Unknown")], "")
    assert _flat_export(rows, cimxml_engine, export_undefined=True) == [*written[:3], undefined, *written[3:]]


def test_cimxml_object_id_holding_an_absolute_iri(cimxml_engine):
    """An ID that is an absolute IRI is written as rdf:about without the class's value prefix,
    for a defined and an undefined class; a bare ID keeps the prefix."""
    about, skos = f"{{{RDF_NS}}}about", "{http://www.w3.org/2004/02/skos/core#}"
    rows = [("http://example.org/c1", "Type", "Concept"), ("c2", "Type", "Concept"),
            ("urn:uuid:c3", "Type", "Concept"), ("http://example.org/o1", "Type", "Other")]
    written = [(skos + "Concept", [(about, "http://example.org/c1")], ""), (skos + "Concept", [(about, "urn:uuid:c2")], ""),
               (skos + "Concept", [(about, "urn:uuid:c3")], "")]
    assert _flat_export(rows, cimxml_engine) == written
    assert _flat_export(rows, cimxml_engine, export_undefined=True) == [
        *written, ("{http://triplets#}Other", [(about, "http://example.org/o1")], "")]


def test_cimxml_object_id_iri_replaces_rdf_id():
    """A class the schema writes with rdf:ID takes rdf:about for an ID that is an absolute IRI."""
    _require(FORMATS["cimxml"], "python_lxml", "cython_pugixml")
    rows = [("h", "Model.profile", "http://iec.ch/TC57/ns/CIM/CoreEquipment-EU/3.0", "i1"),
            ("http://example.org/s1", "Type", "Substation", "i1"), ("s2", "Type", "Substation", "i1")]
    data = pandas.DataFrame(rows, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    expected = [(f"{{{CIM100}}}Substation", [(f"{{{RDF_NS}}}about", "http://example.org/s1")], ""),
                (f"{{{CIM100}}}Substation", [(f"{{{RDF_NS}}}ID", "_s2")], "")]
    for engine in ("python_lxml", "cython_pugixml"):
        file, = export.export_to_cimxml(data, rdf_map=RDF_MAP, namespace_map={"rdf": RDF_NS, "cim": CIM100}, engine=engine,
                                        export_type="xml_per_instance", export_to_memory=True)
        assert _expanded(file)[1:] == expected


def test_cimxml_type_naming_an_entry_that_is_no_class(cimxml_engine):
    """A Type VALUE naming a schema entry that is not a Class (an enumeration value as rdf:type)
    is written in that entry's namespace, the rdf:type export_to_nquads writes, with the ID
    form of an undefined class; a KEY naming a Class entry is an undefined key."""
    rows = [("d1", "Type", "Dataset"), ("d1", "Concept", "x"), ("c1", "Type", "Concept")]
    dataset = (f"{{{DCAT}}}Dataset", [(f"{{{RDF_NS}}}about", "urn:uuid:d1")], "")
    concept = ("{http://www.w3.org/2004/02/skos/core#}Concept", [(f"{{{RDF_NS}}}about", "urn:uuid:c1")], "")
    assert _flat_export(rows, cimxml_engine) == [dataset, concept]
    assert _flat_export(rows, cimxml_engine, export_undefined=True) == [
        dataset, ("{http://triplets#}Concept", [], "x"), concept]
    data = pandas.DataFrame([(*row, "i1") for row in rows], columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    quads = export.export_to_nquads(data, rdf_map=FLAT_SCHEMA, engine="pandas", export_to_memory=True,
                                    export_undefined=False).getvalue().decode()
    assert quads.splitlines() == [
        f"<urn:uuid:d1> <{RDF_NS}type> <{DCAT}Dataset> <urn:uuid:i1> .",
        f"<urn:uuid:c1> <{RDF_NS}type> <http://www.w3.org/2004/02/skos/core#Concept> <urn:uuid:i1> ."]


def test_cimxml_rdf_prefix_on_another_namespace_and_class_namespace_unbound(cimxml_engine):
    """The rdf prefix bound to another namespace and the class namespace bound to none: the ID
    attribute is still in the RDF namespace."""
    rows = [("c1", "Type", "Concept"), ("c1", "broader", "c2")]
    assert _flat_export(rows, cimxml_engine, namespace_map={"rdf": "http://other#"}) == [
        ("{http://www.w3.org/2004/02/skos/core#}Concept", [(f"{{{RDF_NS}}}about", "urn:uuid:c1")], ""),
        ("{http://www.w3.org/2004/02/skos/core#}broader", [(f"{{{RDF_NS}}}resource", "urn:uuid:c2")], "")]


# ── a sectioned schema: a reference to schema terms (value_prefix "") resolved across profiles ──
_EX = "http://example.org/a#"
_TERM_REF = {"attribute": f"{{{RDF_NS}}}resource", "value_prefix": ""}
TERM_SCHEMA = {
    "A": {"ProfileMetadata": {"keyword": "A", "versionIRI": "http://example.org/A"},
          "Thing": {"type": "Class", "namespace": _EX, "attrib": _ABOUT},
          "Thing.property": {"type": "Association", "namespace": _EX, "attrib": _TERM_REF},
          "Thing.kind": {"type": "Enumeration", "namespace": _EX, "attrib": _TERM_REF, "values": []},
          "Stubbed.p": {"type": "ExternalValue", "namespace": "http://example.org/x#"}},
    "B": {"ProfileMetadata": {"keyword": "B", "versionIRI": "http://example.org/B"},
          "Other.p": {"type": "Attribute", "namespace": "http://example.org/y#"},
          "Kind.b": {"type": "EnumerationValue", "namespace": "http://example.org/z#"}},
}


def test_cimxml_reference_to_a_schema_term_of_any_profile(cimxml_engine):
    """A file of profile A: a "" reference names a schema term — an ExternalValue of A, or an
    entry of profile B, which the file does not declare; an enumeration value stays scoped to A."""
    rows = [("h", "Model.profile", "http://example.org/A"), ("t1", "Type", "Thing"),
            ("t1", "Thing.property", "Stubbed.p"), ("t1", "Thing.property", "Other.p"),
            ("t1", "Thing.property", "Nowhere.p"), ("t1", "Thing.kind", "Kind.b")]
    data = pandas.DataFrame([(*row, "i1") for row in rows], columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    file, = export.export_to_cimxml(data, rdf_map=TERM_SCHEMA, namespace_map={"rdf": RDF_NS}, engine=cimxml_engine,
                                    export_type="xml_per_instance", export_to_memory=True)
    resource = f"{{{RDF_NS}}}resource"
    assert _expanded(file)[1:] == [
        (f"{{{_EX}}}Thing", [(f"{{{RDF_NS}}}about", "urn:uuid:t1")], ""),
        (f"{{{_EX}}}Thing.property", [(resource, "http://example.org/x#Stubbed.p")], ""),
        (f"{{{_EX}}}Thing.property", [(resource, "http://example.org/y#Other.p")], "")]


PLAIN_IDS = f"""<rdf:RDF xmlns:rdf="{RDF_NS}" xmlns:cim="{CIM100}" xmlns:md="http://iec.ch/TC57/61970-552/ModelDescription/1#">
  <md:FullModel rdf:about="urn:uuid:m1">
    <md:Model.profile>http://iec.ch/TC57/ns/CIM/CoreEquipment-EU/3.0</md:Model.profile>
  </md:FullModel>
  <cim:Substation rdf:ID="SS1"><cim:IdentifiedObject.name>S1</cim:IdentifiedObject.name></cim:Substation>
  <cim:VoltageLevel rdf:about="#VL1"><cim:VoltageLevel.Substation rdf:resource="#SS1"/></cim:VoltageLevel>
</rdf:RDF>
"""


def test_cimxml_round_trip_of_ids_without_underscore(tmp_path, cimxml_engine):
    """rdf:ID="SS1", rdf:about="#VL1" and rdf:resource="#SS1" parse to the IDs SS1 / VL1 and a
    reference to SS1, on every parser engine, and the export parses back to the same rows."""
    source = tmp_path / "plain_ids.xml"
    source.write_text(PLAIN_IDS)
    objects = {("SS1", "Type", "Substation"), ("SS1", "IdentifiedObject.name", "S1"),
               ("VL1", "Type", "VoltageLevel"), ("VL1", "VoltageLevel.Substation", "SS1")}

    def rows(data):
        return set(data[["ID", "KEY", "VALUE"]].itertuples(index=False, name=None))

    for parser in ("python_lxml_pandas", "cython_pugixml_arrow"):
        if parser == "cython_pugixml_arrow":
            pytest.importorskip("triplets.parser.cython_pugixml_arrow")
        data = triplets.parse(str(source), engine=parser, return_type="pandas")
        assert objects <= rows(data)
        file, = export.export_to_cimxml(data, rdf_map=RDF_MAP, engine=cimxml_engine, export_type="xml_per_instance",
                                        export_to_memory=True)
        assert b'rdf:ID="_SS1"' in file.getvalue() and b'rdf:resource="#_SS1"' in file.getvalue()
        assert objects <= rows(triplets.parse(file, engine=parser, return_type="pandas"))


def test_cimxml_name_without_a_namespace_under_a_default_namespace(cimxml_engine):
    """A class the schema puts in no namespace stays in none when the map has a default namespace."""
    rows = [("p1", "Type", "Plain"), ("c1", "Type", "Concept")]
    names = _flat_export(rows, cimxml_engine, namespace_map={"rdf": RDF_NS, "": "http://www.w3.org/2004/02/skos/core#"})
    assert names == [("Plain", [(f"{{{RDF_NS}}}about", "urn:uuid:p1")], ""),
                     ("{http://www.w3.org/2004/02/skos/core#}Concept", [(f"{{{RDF_NS}}}about", "urn:uuid:c1")], "")]


def test_cimxml_file_name_is_the_distribution_label(cimxml_engine):
    """The file is named by the label of the Distribution object, not by a label row of another
    object that comes first; without a Distribution by the label of an object without a Type row,
    else <uuid>.xml."""
    rows = [("g1", "Type", "Collection", "i1"), ("g1", "label", "Group name", "i1"),
            ("d1", "Type", "Distribution", "i1"), ("d1", "label", "out/x.rdf", "i1"),
            ("g2", "Type", "Collection", "i2"), ("g2", "label", "Other group", "i2"),
            ("d3", "label", "merged.xml", "i3"), ("b3", "Type", "Breaker", "i3")]
    data = pandas.DataFrame(rows, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    for frame in (data, _polars(data)) if cimxml_engine == "cython_pugixml" else (data,):
        first, second, third = export.export_to_cimxml(frame, engine=cimxml_engine, export_type="xml_per_instance",
                                                       export_to_memory=True)
        assert (first.name, third.name) == ("out/x.rdf", "merged.xml")
        assert uuid.UUID(second.name.removesuffix(".xml")) and second.name.endswith(".xml")


def test_cimxml_null_distribution_label_is_no_label(cimxml_engine):
    """A Distribution label without a VALUE names nothing: the file gets <uuid>.xml."""
    for dtype in (object, "str"):
        data = pandas.DataFrame([("d1", "Type", "Distribution", "i1"), ("d1", "label", None, "i1"),
                                 ("b1", "Type", "Breaker", "i1")], columns=["ID", "KEY", "VALUE", "INSTANCE_ID"]).astype(dtype)
        file, = export.export_to_cimxml(data, engine=cimxml_engine, export_type="xml_per_instance", export_to_memory=True)
        assert uuid.UUID(file.name.removesuffix(".xml"))


def test_cimxml_unsupported_export_type_raises():
    data = pandas.DataFrame([("b1", "Type", "Breaker", "i1")], columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    with pytest.raises(ValueError, match="xml_per_everything"):
        export.export_to_cimxml(data, export_type="xml_per_everything", export_to_memory=True)


# ── the pandas N-Quads engine runs on a core install (pandas + lxml, no pyarrow) ──
NQUADS_ROWS = [("b1", "Type", "Breaker", "i1"), ("b1", "IdentifiedObject.name", "B 1", "i1"),
               ("b1", "IdentifiedObject.description", None, "i1"), ("b2", "Type", "Breaker", None)]
NQUADS_WITHOUT_PYARROW = """
import sys
class NotInstalled:
    def find_spec(self, name, *_):
        if name == "pyarrow":
            raise ModuleNotFoundError(name)
sys.meta_path.insert(0, NotInstalled())
import pandas
from triplets.export import export_to_nquads
data = pandas.DataFrame({rows!r}, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
sys.stdout.write(export_to_nquads(data, engine="pandas", export_to_memory=True).getvalue().decode())
assert "pyarrow" not in sys.modules
"""


def test_nquads_pandas_engine_without_pyarrow():
    import subprocess
    import sys
    data = pandas.DataFrame(NQUADS_ROWS, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    expected = export.export_to_nquads(data, engine="pandas", export_to_memory=True).getvalue().decode()
    assert expected.splitlines() == [
        "<urn:uuid:b1> <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> <http://triplets#Breaker> <urn:uuid:i1> .",
        '<urn:uuid:b1> <http://triplets#IdentifiedObject.name> "B 1" <urn:uuid:i1> .',
        "<urn:uuid:b2> <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> <http://triplets#Breaker> ."]
    run = subprocess.run([sys.executable, "-c", NQUADS_WITHOUT_PYARROW.format(rows=NQUADS_ROWS)],
                         capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert run.stdout == expected


# ── Test 2: timing on RealGrid (opt-in via -m performance) ────────────────────
TIMING_PARAMS = [pytest.param(fmt, v, id=f"{fmt}-{v}")
                 for fmt, spec in FORMATS.items() for v in spec["variants"]]


@pytest.mark.performance
@pytest.mark.benchmark(group="export")
@pytest.mark.parametrize("fmt,variant", TIMING_PARAMS)
def test_benchmark(benchmark, fmt, variant):
    if not Path(REALGRID_ZIP).exists():
        pytest.skip(REALGRID_SKIP_REASON)
    spec = FORMATS[fmt]
    _require(spec, variant)
    data = pandas.read_RDF([REALGRID_ZIP])
    producer = spec["variants"][variant]
    try:
        producer(data.copy())
    except Exception as exc:                              # noqa: BLE001
        pytest.skip(f"{fmt}/{variant} errors: {type(exc).__name__}")
    benchmark.extra_info.update({"format": fmt, "variant": variant})
    benchmark(lambda: producer(data.copy()))


# ── cimxml: polars-native path specifics ──────────────────────────────────────

def test_cimxml_cython_byte_identical_across_input_flavors(svedala_pandas):
    """Same data as pandas vs polars input → byte-identical cython XML output."""
    _require(FORMATS["cimxml"], "cython_pugixml", "cython_pugixml_polars_input")
    kwargs = dict(rdf_map=RDF_MAP, engine="cython_pugixml",
                  export_type="xml_per_instance", export_to_memory=True)
    from_pandas = export.export_to_cimxml(svedala_pandas, **kwargs)
    from_polars = export.export_to_cimxml(_polars(svedala_pandas), **kwargs)
    assert len(from_pandas) == len(from_polars)
    by_name = {f.name: f.getvalue() for f in from_pandas}
    assert all(b"rdf:datatype" not in xml for xml in by_name.values())     # datatypes=False writes none
    for f in from_polars:
        assert f.getvalue() == by_name[f.name]


def test_cimxml_datatypes_polars_stays_on_cython(svedala_pandas):
    """datatypes=True on polars input: engine="auto" writes the cython engine's bytes, typed."""
    _require(FORMATS["cimxml"], "cython_pugixml_polars_input")
    kwargs = dict(rdf_map=RDF_MAP, datatypes=True, export_type="xml_per_instance", export_to_memory=True)
    auto = export.export_to_cimxml(_polars(svedala_pandas), **kwargs)
    cython = {f.name: f.getvalue() for f in export.export_to_cimxml(_polars(svedala_pandas), engine="cython_pugixml", **kwargs)}
    assert {f.name: f.getvalue() for f in auto} == cython
    assert all(b"rdf:datatype" in xml for xml in cython.values())


@pytest.mark.parametrize("export_type", list(export.ExportType))
@pytest.mark.parametrize("engine, variant, to_input", [
    ("python_lxml", "python_lxml", lambda d: d),
    ("cython_pugixml", "cython_pugixml", lambda d: d),
    ("cython_pugixml", "cython_pugixml_polars_input", _polars),
])
def test_cimxml_max_workers_matches_sequential(svedala_pandas, engine, variant, to_input, export_type):
    """max_workers gives the sequential files, in the same order."""
    _require(FORMATS["cimxml"], variant)
    data = to_input(svedala_pandas)

    def contents(**workers):
        files = export.export_to_cimxml(data, rdf_map=RDF_MAP, engine=engine, datatypes=True, export_type=export_type,
                                        export_to_memory=True, **workers)
        if export_type == "xml_per_instance":
            return [(file.name, file.getvalue()) for file in files]
        archives = [(file.name, zipfile.ZipFile(file)) for file in files]
        return [(name, [(member, archive.read(member)) for member in archive.namelist()]) for name, archive in archives]

    sequential = contents()
    assert contents(max_workers=2) == sequential
    assert len(sequential) == (1 if export_type.endswith("per_all") else svedala_pandas["INSTANCE_ID"].nunique())


def test_cimxml_max_workers_needs_no_main_guard(tmp_path):
    """A plain script, without ``if __name__ == "__main__"``, exports polars input with max_workers."""
    pytest.importorskip("polars")
    script = tmp_path / "script.py"
    script.write_text("""
import pandas, polars, triplets
rows = [("b1", "Type", "Breaker", instance) for instance in ("f1", "f2")]
data = polars.DataFrame(rows, schema=["ID", "KEY", "VALUE", "INSTANCE_ID"], orient="row")
print(len(triplets.export.export_to_cimxml(data, max_workers=2, export_to_memory=True)))
""")
    run = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=120)
    assert run.stdout.strip() == "2", run.stderr


# ── cimxml without a schema: every name is undefined, so all of it is written ──
@pytest.mark.parametrize("engine", ["python_lxml", "cython_pugixml"])
def test_cimxml_without_schema_exports_everything(svedala_pandas, engine):
    """No rdf_map: export_undefined False, True and the default write the same full model
    under the undefined namespace, and it parses back to the input triples."""
    _require(FORMATS["cimxml"], engine)
    default, dropped, kept = (export.export_to_cimxml(svedala_pandas, engine=engine, export_type="xml_per_instance",
                                                      export_to_memory=True, **flag)
                              for flag in ({}, {"export_undefined": False}, {"export_undefined": True}))
    contents = [{file.name: file.getvalue() for file in files} for files in (default, dropped, kept)]
    assert contents[0] == contents[1] == contents[2]
    assert len(contents[0]) == svedala_pandas["INSTANCE_ID"].nunique()
    assert any(b"<triplets:IdentifiedObject.name>CL15</triplets:IdentifiedObject.name>" in xml
               for xml in contents[0].values())
    assert _canon_cimxml(dropped) == _canon_triples(svedala_pandas)


def test_cimxml_without_schema_warns_once(svedala_pandas, caplog):
    """One warning per export, not per instance; none when a schema is given."""
    with caplog.at_level(logging.WARNING, logger="triplets.export"):
        export.export_to_cimxml(svedala_pandas, export_to_memory=True)
    assert [record.name for record in caplog.records] == ["triplets.export"]
    assert "http://triplets#" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="triplets.export"):
        export.export_to_cimxml(svedala_pandas, rdf_map=RDF_MAP, export_to_memory=True)
    assert not caplog.records


def test_split_instances_skips_phantom_dictionary_groups(tmp_path):
    """A filtered arrow-parsed frame must not export empty phantom instances:
    ArrowDtype dictionary groupby yields every dictionary value (observed=True
    is Categorical-only), so split_instances skips empty groups."""
    xml = ('<?xml version="1.0"?>\n'
           '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
           'xmlns:cim="http://iec.ch/TC57/CIM100#">\n'
           '  <cim:Breaker rdf:ID="_b1"><cim:IdentifiedObject.name>B</cim:IdentifiedObject.name></cim:Breaker>\n'
           '</rdf:RDF>\n')
    files = []
    for name in ("one.xml", "two.xml"):
        path = tmp_path / name
        path.write_text(xml)
        files.append(str(path))
    data = pandas.read_RDF(files)
    from triplets._header import split_instances
    keep = str(data["INSTANCE_ID"].iloc[0])
    filtered = data[data["INSTANCE_ID"] == keep]
    assert str(filtered["INSTANCE_ID"].dtype).startswith("dictionary")   # the footgun dtype
    frames = list(split_instances(filtered))
    assert len(frames) == 1 and all(len(frame) for frame in frames)


@pytest.mark.parametrize("datatypes", [False, True])
@pytest.mark.parametrize("engine", ["python_lxml", "cython_pugixml"])
def test_generate_xml_matches_the_dispatcher(engine, datatypes):
    """The public per-instance generate_xml (schema given as a path, maps built from
    datatypes=) writes the bytes export_to_cimxml writes through _generate_xml."""
    try:
        engine_module = export.get_cimxml_engine(engine)[1]
    except Exception as error:      # extension not built in this environment
        pytest.skip(f"{engine} not available: {error}")
    rows = [("i", "Type", "FullModel", "i"),
            ("i", "Model.profile", "http://iec.ch/TC57/ns/CIM/CoreEquipment-EU/3.0", "i"),
            ("i", "Type", "Distribution", "i"), ("i", "label", "eq.xml", "i"),
            ("b1", "Type", "BaseVoltage", "i"), ("b1", "IdentifiedObject.name", "B1", "i"),
            ("b1", "BaseVoltage.nominalVoltage", "110", "i")]
    data = pandas.DataFrame(rows, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    public = engine_module.generate_xml(data, rdf_map=RDF_MAP, datatypes=datatypes)
    out = export.export_to_cimxml(data, rdf_map=RDF_MAP, engine=engine, datatypes=datatypes,
                                  export_type="xml_per_instance", export_to_memory=True)[0]
    assert public["filename"] == out.name
    assert public["file"] == out.getvalue()
    assert (b"rdf:datatype" in public["file"]) is datatypes


def _nquads(rows, engine):
    data = pandas.DataFrame(rows, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"], dtype=object)
    if engine == "stream":                                   # a RecordBatchReader, e.g. from DuckDB
        return export.export_to_nquads(_arrow(data.astype("string")).to_reader(), engine="polars",
                                       export_to_memory=True).getvalue()
    data = _polars(data) if engine == "polars" else data
    return export.export_to_nquads(data, engine=engine, export_to_memory=True).getvalue()


@pytest.mark.parametrize("engine", ["pandas", "polars", "stream"])
def test_nquads_skips_rows_without_id_or_key(engine):
    """A row with a null ID, KEY or VALUE states nothing: every engine skips it (#293)."""
    if engine != "pandas":
        pytest.importorskip("polars")
    rows = [("a", "name", "x", "i1"), (None, "Type", "Thing", "i1"), ("b", None, "y", "i1"), ("c", "name", None, "i1")]
    assert _nquads(rows, engine) == _nquads(rows[:1], engine)
    assert _nquads(rows, engine).count(b"\n") == 1


@pytest.mark.parametrize("engine", ["pandas", "polars"])
def test_nquads_of_no_rows_is_empty(engine):
    """No rows, no bytes, on both engines (#294)."""
    if engine == "polars":
        pytest.importorskip("polars")
    assert _nquads([], engine) == b""
    assert _nquads([(None, "Type", "Thing", "i1")], engine) == b""


NAMED = [("a", "Type", "Breaker", "i1"), ("a", "IdentifiedObject.name", "A", "i1")]
COLUMNS = ["ID", "KEY", "VALUE", "INSTANCE_ID"]


@pytest.mark.parametrize("flavor", ["pandas", "polars"])
@pytest.mark.parametrize("module, write", [
    ("lxml", lambda data: export.export_to_cimxml(data, engine="python_lxml", export_type="xml_per_instance", export_to_memory=True)),
    ("triplets.export.cimxml_cython_pugixml", lambda data: export.export_to_cimxml(data, engine="cython_pugixml", export_type="xml_per_instance", export_to_memory=True)),
    ("pandas", lambda data: export.export_to_csv(data, export_to_memory=True)),
    ("openpyxl", lambda data: export.export_to_excel(data, export_to_memory=True)),
], ids=["lxml", "cython", "csv", "excel"])
def test_rows_without_an_instance_are_one_file(module, write, flavor):
    """A CONSTRUCT result or an N-Triples read has a null INSTANCE_ID: one instance, next to the named ones."""
    pytest.importorskip(module)
    data = pandas.DataFrame(NAMED + [(f"b{n}", "Type", "Breaker", None) for n in (1, 2)], columns=COLUMNS)
    if flavor == "polars":
        data = pytest.importorskip("polars").from_pandas(data)
    assert len(write(data)) == 2
    assert len(write(data[2:])) == 1


@pytest.mark.parametrize("label, name", [("m.xml", "m.zip"), ("m.XML", "m.zip"), ("m.rdf", "m.rdf.zip"), ("a.xml.d/m.Xml", "a.xml.d/m.zip")])
def test_zip_per_xml_replaces_the_extension(label, name):
    data = pandas.DataFrame(NAMED + [("d", "Type", "Distribution", "i1"), ("d", "label", label, "i1")], columns=COLUMNS)
    archive, = export.export_to_cimxml(data, export_to_memory=True)
    assert archive.name == name
    archive.seek(0)
    assert "Breaker" in set(triplets.parse(archive)["VALUE"])


@pytest.mark.parametrize("engine", ["python_lxml", "cython_pugixml"])
def test_cimxml_of_a_dictionary_id_column(engine):
    pyarrow = pytest.importorskip("pyarrow")
    if engine == "cython_pugixml":
        pytest.importorskip("triplets.export.cimxml_cython_pugixml")
    data = pandas.DataFrame([("n", "Type", "NamespaceMap", "i1"), ("n", "cim", "http://c#", "i1"), ("d", "Type", "Distribution", "i1"),
                             ("d", "label", "a.xml", "i1"), ("b", "Type", "Breaker", "i1"), ("b", "Switch.open", "true", "i1")],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    options = dict(engine=engine, export_type="xml_per_instance", export_to_memory=True, export_undefined=True)
    [expected] = triplets.export.export_to_cimxml(data, **options)
    encoded = data.astype({"ID": pandas.ArrowDtype(pyarrow.dictionary(pyarrow.int32(), pyarrow.string()))})
    [result] = triplets.export.export_to_cimxml(encoded, **options)
    assert result.getvalue() == expected.getvalue() and b"Breaker" in result.getvalue()


def test_polars_nquads_ignores_extra_columns():
    """Also columns with the names the plan uses."""
    polars = pytest.importorskip("polars")
    data = polars.DataFrame({"ID": ["a"], "KEY": ["n"], "VALUE": ["v"], "INSTANCE_ID": ["i"]})
    expected = triplets.export.export_to_nquads(data, export_to_memory=True).getvalue()
    extra = data.with_columns(polars.lit("EXTRA").alias(name) for name in ("p", "g", "_rules", "_close"))
    assert triplets.export.export_to_nquads(extra, export_to_memory=True).getvalue() == expected


def test_zip_per_xml_of_labels_that_differ_after_the_dot():
    rows = [row for n, label in enumerate(["m.xml", "m.rdf", "grid_1.0", "grid_1.1"])
            for row in ((f"b{n}", "Type", "Breaker", f"i{n}"), (f"d{n}", "Type", "Distribution", f"i{n}"), (f"d{n}", "label", label, f"i{n}"))]
    archives = export.export_to_cimxml(pandas.DataFrame(rows, columns=COLUMNS), export_to_memory=True)
    assert sorted(archive.name for archive in archives) == ["grid_1.0.zip", "grid_1.1.zip", "m.rdf.zip", "m.zip"]


@pytest.mark.parametrize("name", ["object", "arrow", "polars"])
@pytest.mark.parametrize("engine", ["python_lxml", "cython_pugixml"])
@pytest.mark.parametrize("row", [(None, "Type", "Line"), ("a", "Type", None), ("a", None, "v"), (None, "name", "v"), ("a", "name", None)])
def test_cimxml_leaves_out_a_row_with_a_null(engine, name, row):
    try:
        export.get_cimxml_engine(engine)
    except Exception as error:      # extension not built in this environment
        pytest.skip(f"{engine} not available: {error}")
    rows = [("a", "Type", "Line"), ("a", "name", "L1"), ("d", "Type", "Distribution"), ("d", "label", "f.xml")]

    def xml(rows):
        data = pandas.DataFrame([(*row, "i") for row in rows], columns=["ID", "KEY", "VALUE", "INSTANCE_ID"], dtype=object)
        if name == "arrow":
            data = data.convert_dtypes(dtype_backend="pyarrow")
        elif name == "polars":
            data = pytest.importorskip("polars").from_pandas(data)
        return export.export_to_cimxml(data, engine=engine, export_type="xml_per_instance", export_to_memory=True)[0].getvalue()

    assert xml([*rows, row]) == xml(rows)


@pytest.mark.parametrize("engine", ["python_lxml", "cython_pugixml"])
def test_attributes_of_unbound_namespaces_keep_the_element_namespace(engine):
    """A schema with ID and reference attributes outside RDF, in namespaces without a prefix."""
    try:
        export.get_cimxml_engine(engine)
    except Exception as error:      # extension not built in this environment
        pytest.skip(str(error))
    from lxml import etree
    rdf_map = {"Line": {"type": "Class", "namespace": "http://cim#", "attrib": {"attribute": "{http://x#}ID", "value_prefix": "_"}},
               "ref": {"type": "Association", "namespace": "http://x#", "attrib": {"attribute": "{http://eu#}resource", "value_prefix": "#_"}},
               "ProfileNamespaceMap": {"cim": "http://cim#"}}
    data = pandas.DataFrame([("a", "Type", "Line", "i"), ("b", "Type", "Line", "i"), ("b", "ref", "a", "i")],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    file_object, = export.export_to_cimxml(data, rdf_map=rdf_map, engine=engine, export_to_memory=True, export_type="xml_per_instance")
    reference, = etree.fromstring(file_object.getvalue()).iterfind("{http://cim#}Line/*")
    assert reference.tag == "{http://x#}ref" and dict(reference.attrib) == {"{http://eu#}resource": "#_a"}


@pytest.mark.parametrize("engine", ["python_lxml", "cython_pugixml"])
def test_debug_log(engine, caplog):
    """At DEBUG the export logs its steps; the lxml engine also what the schema does not define."""
    if engine == "cython_pugixml":
        pytest.importorskip("triplets.export.cimxml_cython_pugixml")
    data = pandas.DataFrame([("m", "Type", "FullModel", "i"), ("m", "Model.profile", "http://entsoe.eu/CIM/EquipmentCore/3/1", "i"),
                             ("a", "Type", "ACLineSegment", "i"), ("a", "noSuchKey", "v", "i"),
                             ("b", "Type", "NoSuchClass", "i"), ("b", "IdentifiedObject.name", "n", "i")], columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])

    def messages(level):
        caplog.clear()
        with caplog.at_level(level, logger="triplets.export"):
            triplets.export.export_to_cimxml(data, rdf_map=schemas.ENTSOE_CGMES_2_4_15_552_ED2, engine=engine, export_to_memory=True)
        return "\n".join(record.getMessage() for record in caplog.records if record.levelname == "DEBUG")

    assert messages("INFO") == ""
    log = messages("DEBUG")
    assert "All XML created in memory: " in log and "Whole export done: " in log
    if engine == "python_lxml":
        assert "Attributes added: " in log
        assert "no definition for class NoSuchClass: ID b" in log
        assert "no definition for KEY noSuchKey: ID a" in log
        assert "no object with ID b: KEY IdentifiedObject.name" in log
