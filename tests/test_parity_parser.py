"""Cross-engine + cross-return-type parity (and timing) for the PARSER.

Every available (engine × return_type) parses the same RDF/XML and must yield the same
triplet data as the reference (``python_lxml_pandas`` / ``pandas``). Outputs are normalised
to a pandas frame and compared (numeric-aware, null-normalised). **No xfails** — a divergence
is a real failure. Parity runs on the committed ``minimal_cim`` and (if present) the Svedala
IGM model; the ``-m performance`` timing test parses RealGrid (~1.14M rows).

Shared helpers live in ``tests/_parity.py``.
"""
from pathlib import Path

import pytest

import triplets.parser as parser
from triplets.parser import parse

from _parity import (
    REALGRID_SKIP_REASON, REALGRID_ZIP, SKIP_REASON, SVEDALA_DIR, SVEDALA_FILES,
    frames_equal, shape, to_pandas,
)

# Per-parse synthetic metadata: the parser mints a fresh INSTANCE_ID and random
# Distribution/NamespaceMap object IDs on every call, so those are not stable across
# parses. Parity compares the real parsed content — object triplets [ID, KEY, VALUE].
META_TYPES = {"Distribution", "NamespaceMap"}


def _content(obj):
    df = to_pandas(obj)[["ID", "KEY", "VALUE"]].copy()
    meta_ids = set(df[(df["KEY"] == "Type") & (df["VALUE"].astype(str).isin(META_TYPES))]["ID"])
    return df[~df["ID"].isin(meta_ids)]

# ── dynamic discovery: engines from the registry, return types from deps ──────
REGISTRY_ENGINES = list(parser._REGISTRY.modules)


def _engine_available(name):
    try:
        parser.get_engine(name)
        return True
    except Exception:                                    # noqa: BLE001 — ImportError / build missing
        return False


AVAILABLE_ENGINES = [e for e in REGISTRY_ENGINES if _engine_available(e)]
SKIPPED_ENGINES = [e for e in REGISTRY_ENGINES if e not in AVAILABLE_ENGINES]

RETURN_TYPES = ["pandas"]
for _mod, _rt in (("pyarrow", "arrow"), ("polars", "polars")):
    try:
        __import__(_mod)
        RETURN_TYPES.append(_rt)
    except ImportError:
        pass

REFERENCE = ("python_lxml_pandas", "pandas")
PARITY_PARAMS = [pytest.param(e, r, id=f"{e}-{r}")
                 for e in AVAILABLE_ENGINES for r in RETURN_TYPES]


@pytest.fixture(params=["minimal", "svedala"])
def parser_files(request, minimal_cim):
    """A list of input paths to parse — committed minimal_cim, or the Svedala IGM."""
    if request.param == "minimal":
        return [minimal_cim]
    if not SVEDALA_DIR.exists():
        pytest.skip(SKIP_REASON)
    return SVEDALA_FILES


# ── guard: the matrix is built from the live registry (new engines auto-tested) ──
def test_engine_matrix_covers_registry():
    assert REFERENCE[0] in AVAILABLE_ENGINES, "reference engine must be available"
    assert set(AVAILABLE_ENGINES) | set(SKIPPED_ENGINES) == set(REGISTRY_ENGINES)
    assert PARITY_PARAMS, "no engine/return_type combinations to test"


# ── Test 1: parity — every (engine, return_type) == reference ─────────────────
@pytest.mark.parametrize("engine,return_type", PARITY_PARAMS)
def test_parity(parser_files, engine, return_type):
    ref = parse(parser_files, engine=REFERENCE[0], return_type=REFERENCE[1])
    out = parse(parser_files, engine=engine, return_type=return_type)
    assert frames_equal(_content(ref), _content(out)), (
        f"{engine}/{return_type} content differs from {REFERENCE[0]}/{REFERENCE[1]}\n"
        f"  reference: {shape(ref)}\n  {engine}/{return_type}: {shape(out)}")


# ── Distribution rows (label, fileName, belongsToContainer): identical across engines
def _distribution_rows(obj):
    """(KEY, VALUE) rows of each Distribution object, in instance and row order (IDs are per-parse UUIDs)."""
    df = to_pandas(obj)[["ID", "KEY", "VALUE"]].astype(str)
    ids = df.loc[(df["KEY"] == "Type") & (df["VALUE"] == "Distribution"), "ID"]
    rows = df[df["ID"].isin(ids)]
    return [list(zip(group["KEY"], group["VALUE"])) for _, group in rows.groupby("ID", sort=False)]


@pytest.mark.parametrize("engine,return_type", PARITY_PARAMS)
def test_distribution_parity(tmp_path, minimal_cim, engine, return_type):
    import io
    import zipfile
    from pathlib import Path
    inner = tmp_path / "inner.zip"
    with zipfile.ZipFile(inner, "w") as bundle:
        bundle.write(minimal_cim, "deep/a.xml")
    outer = tmp_path / "outer.zip"
    with zipfile.ZipFile(outer, "w") as bundle:
        bundle.write(minimal_cim, "b.xml")
        bundle.write(minimal_cim, "sub/dir/c.xml")
        bundle.write(inner, "inner.zip")

    def files():
        named = io.BytesIO(Path(minimal_cim).read_bytes())
        named.name = "C:\\models\\named.xml"
        return [minimal_cim, named, str(outer)]

    ref = _distribution_rows(parse(files(), engine=REFERENCE[0], return_type=REFERENCE[1]))
    assert [dict(rows).get("fileName") for rows in ref] == [Path(minimal_cim).name, "named.xml", "b.xml", "c.xml", "a.xml"]
    assert [dict(rows).get("belongsToContainer") for rows in ref] == [None, None, "outer.zip", "outer.zip", "inner.zip"]
    assert [[key for key, _ in rows] for rows in ref][-1] == ["Type", "label", "fileName", "belongsToContainer"]
    assert _distribution_rows(parse(files(), engine=engine, return_type=return_type)) == ref


# ── element text edge cases: exact rows (frames_equal drops "" VALUEs, so compare raw)
TEXT_HEAD = ('<?xml version="1.0" encoding="UTF-8"?>\n'
             '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
             'xmlns:cim="http://iec.ch/TC57/2013/CIM-schema-cim16#">\n')
TEXT_CASES = {
    "whitespace_text": '<cim:Breaker rdf:ID="_b1">\n  <cim:IdentifiedObject.name>\n      </cim:IdentifiedObject.name>\n'
                       '  <cim:IdentifiedObject.description> </cim:IdentifiedObject.description>\n</cim:Breaker>',
    "whitespace_node": '<cim:Breaker rdf:ID="_x">\n  </cim:Breaker>',
    "whitespace_between_children": '<cim:Breaker rdf:ID="_c">\n\n  <cim:IdentifiedObject.name>n</cim:IdentifiedObject.name>\n'
                                   '  \t<cim:Switch.open>false</cim:Switch.open>\n</cim:Breaker>',
    "resource_with_whitespace": '<cim:Terminal rdf:ID="_t1">\n  <cim:Terminal.ConductingEquipment rdf:resource="#_b1">\n'
                                '  </cim:Terminal.ConductingEquipment>\n</cim:Terminal>',
    "resource_with_text": '<cim:Terminal rdf:ID="_t2"><cim:Terminal.ConductingEquipment rdf:resource="#_b1">'
                          'text</cim:Terminal.ConductingEquipment></cim:Terminal>',
    "empty_elements": '<cim:Breaker rdf:ID="_e"><cim:IdentifiedObject.name/>'
                      '<cim:IdentifiedObject.description></cim:IdentifiedObject.description></cim:Breaker>',
    "crlf_text": '<cim:Breaker rdf:ID="_r">\r\n  <cim:IdentifiedObject.name>\r\n      </cim:IdentifiedObject.name>\r\n'
                 '  <cim:IdentifiedObject.description>a\r\nb\rc</cim:IdentifiedObject.description>\r\n</cim:Breaker>',
}


def _text_rows(case, engine, return_type):
    import io
    source = io.BytesIO((TEXT_HEAD + TEXT_CASES[case] + "\n</rdf:RDF>\n").encode())
    source.name = f"{case}.xml"
    df = _content(parse([source], engine=engine, return_type=return_type))
    return [tuple(row) for row in df.astype(str).itertuples(index=False)]


@pytest.mark.parametrize("case", TEXT_CASES)
@pytest.mark.parametrize("engine,return_type", PARITY_PARAMS)
def test_element_text_parity(case, engine, return_type):
    ref = _text_rows(case, *REFERENCE)
    assert _text_rows(case, engine, return_type) == ref
    if case == "whitespace_text":                     # whitespace-only content is a literal
        assert ref[1:] == [("b1", "IdentifiedObject.name", "\n      "), ("b1", "IdentifiedObject.description", " ")]
    if case == "resource_with_whitespace":            # the reference wins over the content
        assert ref[1:] == [("t1", "Terminal.ConductingEquipment", "b1")]
    if case == "resource_with_text":
        assert ref[1:] == [("t2", "Terminal.ConductingEquipment", "b1")]
    if case == "empty_elements":
        assert ref[1:] == [("e", "IdentifiedObject.name", ""), ("e", "IdentifiedObject.description", "")]
    if case == "whitespace_node":                     # no child element: only the Type row
        assert ref == [("x", "Type", "Breaker")]
    if case == "whitespace_between_children":
        assert ref[1:] == [("c", "IdentifiedObject.name", "n"), ("c", "Switch.open", "false")]
    if case == "crlf_text":                           # XML end-of-line handling: CRLF / CR → LF
        assert ref[1:] == [("r", "IdentifiedObject.name", "\n      "), ("r", "IdentifiedObject.description", "a\nb\nc")]


# ── string_type: every layout carries the same content, in the right schema ───
STRING_TYPES = ["utf8", "large_utf8", "string_view"]
ARROW_ENGINES = [e for e in AVAILABLE_ENGINES if e in parser._ARROW_ENGINES]


@pytest.mark.parametrize("engine", ARROW_ENGINES)
@pytest.mark.parametrize("string_type", STRING_TYPES)
def test_string_type_parity(minimal_cim, engine, string_type):
    pyarrow = pytest.importorskip("pyarrow")
    if string_type == "string_view" and not hasattr(pyarrow, "string_view"):
        pytest.skip("string_view needs pyarrow >= 16")
    ref = parse([minimal_cim], engine=REFERENCE[0], return_type=REFERENCE[1])
    out = parse([minimal_cim], engine=engine, return_type="arrow", string_type=string_type)
    target = {"utf8": pyarrow.string(), "large_utf8": pyarrow.large_string(),
              "string_view": pyarrow.string_view()}[string_type]
    assert out.schema.field("ID").type == target
    assert out.schema.field("VALUE").type == target
    assert frames_equal(_content(ref), _content(out)), f"{engine}/{string_type} content differs"


def test_string_type_auto_and_errors(minimal_cim):
    pyarrow = pytest.importorskip("pyarrow")
    # auto: arrow output keeps the stable utf8 contract
    out = parse([minimal_cim], return_type="arrow")
    assert out.schema.field("ID").type == pyarrow.string()
    # auto: polars output gets its native layout (zero-copy adoption)
    if hasattr(pyarrow, "string_view"):
        assert parser._resolve_string_type("auto", "polars") == "string_view"
    with pytest.raises(ValueError, match="Unknown string_type"):
        parse([minimal_cim], string_type="bogus")


# ── Test 2: timing on RealGrid (opt-in via -m performance) ────────────────────
TIMING_PARAMS = [pytest.param(e, r, id=f"{e}-{r}")
                 for e in AVAILABLE_ENGINES for r in RETURN_TYPES]


@pytest.mark.performance
@pytest.mark.benchmark(group="parse-realgrid")
@pytest.mark.parametrize("engine,return_type", TIMING_PARAMS)
def test_benchmark(benchmark, engine, return_type):
    if not Path(REALGRID_ZIP).exists():
        pytest.skip(REALGRID_SKIP_REASON)
    benchmark.extra_info.update({"engine": engine, "return_type": return_type})
    out = benchmark(lambda: parse([REALGRID_ZIP], engine=engine, return_type=return_type))
    assert len(to_pandas(out)) > 1_000_000
