"""Parser tests — API, engines, parity, registration, DuckDB load.

Uses minimal_cim.xml (committed) + RealGrid when present.
"""
import shutil
import subprocess
import sys
import zipfile

import pytest
import pandas

import triplets
from triplets.parser import parse, find_all_xml, local_id, read_rdf

from pathlib import Path

_TEST_DIR = Path(__file__).parent
_PROJECT_DIR = _TEST_DIR.parent

REALGRID_ZIP = str(_PROJECT_DIR / "test_data/TestConfigurations_packageCASv2.0/RealGrid/CGMES_v2.4.15_RealGridTestConfiguration_v2.zip")
MINIMAL = str(_TEST_DIR / "data" / "minimal_cim.xml")

try:
    import pyarrow  # noqa: F401
    HAS_PYARROW = True
except ImportError:
    HAS_PYARROW = False

try:
    from triplets.parser import cython_pugixml_arrow  # noqa: F401
    HAS_CYTHON_PUGIXML_ARROW = True
except Exception:
    HAS_CYTHON_PUGIXML_ARROW = False


# ── Utilities ───────────────────────────────────────────────────────────────

def test_local_id():
    assert local_id("urn:uuid:abc-123") == "abc-123"
    assert local_id("#_foo_bar") == "foo_bar"
    assert local_id("_123") == "123"
    assert local_id("urn:uuid:_x") == "_x"      # one prefix, like the cython engine
    assert local_id(None) is None
    assert local_id("") == ""


def test_find_all_xml_minimal():
    files = find_all_xml([MINIMAL])
    assert len(files) == 1


@pytest.mark.parametrize("suffix", [".xml", ".rdf", ".owl", ".OWL"])
def test_rdf_xml_suffixes(tmp_path, suffix):
    """An RDF/XML file is read under each of its usual suffixes, as a path and as a zip member."""
    path = tmp_path / f"model{suffix}"
    shutil.copy(MINIMAL, path)
    with zipfile.ZipFile(tmp_path / "model.zip", "w") as archive:
        archive.write(path, path.name)
    expected = len(parse(MINIMAL, engine="python_lxml_pandas"))
    assert len(parse(str(path), engine="python_lxml_pandas")) == expected
    assert len(parse(str(tmp_path / "model.zip"), engine="python_lxml_pandas")) == expected + 1   # belongsToContainer


def test_rdf_xml_is_told_by_the_file_name(tmp_path):
    """A directory name with a suffix in it does not make a zip an XML file, and a
    Turtle ``.owl`` zip member is skipped like any other member that is not RDF/XML."""
    folder = tmp_path / "j.owlett.xml.d"
    folder.mkdir()
    with zipfile.ZipFile(folder / "grid.zip", "w") as archive:
        archive.write(MINIMAL, "model.xml")
        archive.writestr("ontology.owl", "@prefix owl: <http://www.w3.org/2002/07/owl#> .\n<http://example.org/o> a owl:Ontology .\n")
        archive.writestr("iri-first.owl", "<http://example.org/o> a <http://www.w3.org/2002/07/owl#Ontology> .\n")
        archive.writestr("relative-iri.owl", "<a> <b> <c> .\n")
        archive.write(MINIMAL, "model.owl")
        text = Path(MINIMAL).read_bytes().decode("utf-8")
        archive.writestr("utf16.owl", text.replace('encoding="UTF-8"', 'encoding="UTF-16"').encode("utf-16"))
    expected = len(parse(MINIMAL, engine="python_lxml_pandas")) + 1                    # belongsToContainer
    assert [file.name for file in find_all_xml([str(folder / "grid.zip")])] == ["model.xml", "model.owl", "utf16.owl"]
    assert len(parse(str(folder / "grid.zip"), engine="python_lxml_pandas")) == 3 * expected
    shutil.copy(MINIMAL, tmp_path / "model.xml.txt")
    assert find_all_xml([str(tmp_path / "model.xml.txt")]) == []                   # neither suffix: not supported


# ── Registration ────────────────────────────────────────────────────────────

class TestRegistration:
    def test_pandas_read_RDF_registered(self):
        assert hasattr(pandas, "read_RDF")
        assert hasattr(pandas, "read_rdf")
        assert callable(pandas.read_RDF)

    def test_polars_read_rdf_registered(self):
        polars = pytest.importorskip("polars")
        assert hasattr(polars, "read_rdf")
        assert callable(polars.read_rdf)


# ── Parse API (parametrized across engines) ─────────────────────────────────

def test_parse_minimal_basic(parser_engine):
    df = parse(MINIMAL, engine=parser_engine)
    assert list(df.columns) == ["ID", "KEY", "VALUE", "INSTANCE_ID"]
    assert len(df) > 0
    assert "Distribution" in df["VALUE"].values
    assert "NamespaceMap" in df["VALUE"].values


def test_nodeid_support(parser_engine):
    df = parse(MINIMAL, engine=parser_engine)
    assert any("ConnectivityNode" in v for v in df[df["KEY"] == "Type"]["VALUE"])


@pytest.mark.parametrize("use_cat", [True, False])
def test_categorical_encoding(parser_engine, use_cat):
    cols = ("INSTANCE_ID", "KEY") if use_cat else None
    df = parse(MINIMAL, engine=parser_engine, return_type="pandas", categorical_columns=cols)
    if use_cat:
        assert df["KEY"].nunique() < 20


# ── Return types ────────────────────────────────────────────────────────────

def test_parse_returns_arrow_and_polars():
    pa = pytest.importorskip("pyarrow")
    table = parse(MINIMAL, return_type="arrow")
    assert isinstance(table, pa.Table)
    assert table.num_rows > 0

    polars = pytest.importorskip("polars")
    pdf = parse(MINIMAL, return_type="polars")
    assert len(pdf) > 0


# ── parse_batches: lazy RecordBatchReader for out-of-core ingest ─────────────

def test_parse_batches_matches_parse():
    pa = pytest.importorskip("pyarrow")
    reader = triplets.parser.parse_batches(MINIMAL)
    table = reader.read_all()
    assert table.schema == pa.schema([(c, pa.string())
                                      for c in ("ID", "KEY", "VALUE", "INSTANCE_ID")])
    assert table.num_rows == len(parse(MINIMAL))


def test_parse_batches_zip_one_batch_per_file(tmp_path):
    pytest.importorskip("pyarrow")
    import zipfile
    archive = tmp_path / "model.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.write(MINIMAL, "a.xml")
        bundle.write(MINIMAL, "b.xml")
    batches = list(triplets.parser.parse_batches(archive))
    assert len(batches) == 2
    assert sum(b.num_rows for b in batches) == 2 * (len(parse(MINIMAL)) + 1)   # + each member's belongsToContainer row


def test_parse_batches_empty_and_errors():
    pa = pytest.importorskip("pyarrow")
    empty = triplets.parser.parse_batches([]).read_all()
    assert empty.num_rows == 0
    assert empty.schema.names == ["ID", "KEY", "VALUE", "INSTANCE_ID"]
    with pytest.raises(ValueError, match="arrow parser engine"):
        triplets.parser.parse_batches(MINIMAL, engine="python_lxml_pandas")


@pytest.mark.parametrize("cols", [("INSTANCE_ID", "KEY"), ("KEY",), None])
@pytest.mark.parametrize("engine", ["auto", "python_lxml_arrow"])
def test_empty_parse_schema_matches_nonempty(cols, engine):
    """An empty parse carries the same arrow/polars schema as a non-empty one."""
    pa = pytest.importorskip("pyarrow")
    empty = parse([], return_type="arrow", categorical_columns=cols)
    full = parse(MINIMAL, return_type="arrow", categorical_columns=cols, engine=engine)
    assert empty.schema == full.schema
    assert pa.concat_tables([empty, full]).num_rows == full.num_rows

    polars = pytest.importorskip("polars")
    empty_pl = parse([], return_type="polars", categorical_columns=cols)
    full_pl = parse(MINIMAL, return_type="polars", categorical_columns=cols, engine=engine)
    assert empty_pl.schema == full_pl.schema
    assert len(polars.concat([empty_pl, full_pl])) == len(full_pl)


@pytest.mark.parametrize("source", ["empty_list", "zip_without_rdf", "unsupported_file", "missing_zip", "missing_xml"])
def test_parse_without_source_is_empty_with_a_warning(source, tmp_path, caplog):
    """A source that names no RDF/XML file gives an empty frame and a logged warning (#262)."""
    with zipfile.ZipFile(tmp_path / "notes.zip", "w") as bundle:
        bundle.writestr("readme.txt", "no RDF here")
    (tmp_path / "notes.txt").write_text("no RDF here")
    paths = {"empty_list": [], "zip_without_rdf": str(tmp_path / "notes.zip"),
             "unsupported_file": str(tmp_path / "notes.txt"), "missing_zip": str(tmp_path / "missing.zip"),
             "missing_xml": str(tmp_path / "missing.xml")}
    with caplog.at_level("WARNING", logger="triplets.parser"):
        data = pandas.read_RDF(paths[source])
    assert data.empty and list(data.columns) == ["ID", "KEY", "VALUE", "INSTANCE_ID"]
    assert "No RDF/XML file found" in caplog.text


def test_parse_skips_a_missing_file_with_a_warning(tmp_path, caplog):
    """A missing file in a list is skipped with a warning; the others are parsed (#262)."""
    missing = str(tmp_path / "missing.xml")
    with caplog.at_level("WARNING", logger="triplets.parser"):
        data = parse([missing, MINIMAL])
    assert len(data) == len(parse(MINIMAL)) and f"File not found, skipped: {missing}" in caplog.text


def test_parse_batches_without_source_warns(caplog):
    pytest.importorskip("pyarrow")
    with caplog.at_level("WARNING", logger="triplets.parser"):
        assert triplets.parser.parse_batches([]).read_all().num_rows == 0
    assert "No RDF/XML file found" in caplog.text


def test_parse_with_a_source_does_not_warn(caplog):
    with caplog.at_level("WARNING", logger="triplets.parser"):
        parse(MINIMAL)
    assert "No RDF/XML file found" not in caplog.text


# ── Distribution rows: file name (fileName), the zip it came from (belongsToContainer)

def _distributions(data):
    """label → belongsToContainer (None without that row) of every Distribution object, and
    the (KEY, VALUE) rows of each one in row order."""
    data = data.astype({"ID": str, "KEY": str, "VALUE": str})
    ids = data.loc[(data["KEY"] == "Type") & (data["VALUE"] == "Distribution"), "ID"]
    rows = data[data["ID"].isin(ids)]
    objects = [list(zip(group["KEY"], group["VALUE"])) for _, group in rows.groupby("ID", sort=False)]
    return {dict(o)["label"]: dict(o).get("belongsToContainer") for o in objects}, objects


def _zip(path, members):
    """Write a zip of {member name: bytes}; returns the path as str."""
    import zipfile
    with zipfile.ZipFile(path, "w") as bundle:
        for name, content in members.items():
            bundle.writestr(name, content)
    return str(path)


XML = Path(MINIMAL).read_bytes()


def test_container_zip_path(tmp_path, parser_engine):
    """A zip given as a path: each member gets belongsToContainer = the zip's file name; label stays the member name."""
    one = _zip(tmp_path / "one.zip", {"a.xml": XML})
    labels, objects = _distributions(parse(one, engine=parser_engine))
    assert labels == {"a.xml": "one.zip"}
    assert objects == [[("Type", "Distribution"), ("label", "a.xml"), ("fileName", "a.xml"), ("belongsToContainer", "one.zip")]]

    (tmp_path / "sub").mkdir()
    many = _zip(tmp_path / "sub" / "many.zip", {"a.xml": XML, "b.xml": XML, "c.rdf": XML})
    assert _distributions(parse(Path(many), engine=parser_engine))[0] == {"a.xml": "many.zip", "b.xml": "many.zip",
                                                                         "c.rdf": "many.zip"}


def test_container_zip_file_object(tmp_path, parser_engine):
    """A zip given as a file object: belongsToContainer = the file name in its .name (backslashes too)."""
    path = _zip(tmp_path / "model.zip", {"a.xml": XML, "b.xml": XML})
    with open(path, "rb") as handle:
        assert _distributions(parse(handle, engine=parser_engine))[0] == {"a.xml": "model.zip", "b.xml": "model.zip"}
    from io import BytesIO
    memory = BytesIO(Path(path).read_bytes())
    memory.name = "in_memory.zip"
    assert _distributions(parse(memory, engine=parser_engine))[0] == {"a.xml": "in_memory.zip", "b.xml": "in_memory.zip"}
    windows = BytesIO(Path(path).read_bytes())
    windows.name = "C:\\models\\windows.zip"
    assert _distributions(parse(windows, engine=parser_engine))[0] == {"a.xml": "windows.zip", "b.xml": "windows.zip"}
    no_file_name = BytesIO(Path(path).read_bytes())
    no_file_name.name = "models.zip/"                  # nothing after the last /: no row
    assert _distributions(parse(no_file_name, engine=parser_engine))[0] == {"a.xml": None, "b.xml": None}


def test_container_zip_in_zip(tmp_path, parser_engine):
    """A zip inside a zip: its members get the inner zip's file name, the outer members the outer zip's."""
    inner = Path(_zip(tmp_path / "inner.zip", {"a.xml": XML})).read_bytes()
    outer = _zip(tmp_path / "outer.zip", {"b.xml": XML, "nested/inner.zip": inner})
    assert _distributions(parse(outer, engine=parser_engine))[0] == {"b.xml": "outer.zip", "a.xml": "inner.zip"}


def test_container_plain_xml(parser_engine):
    """A file that was not zipped has no belongsToContainer row."""
    labels, objects = _distributions(parse([MINIMAL, Path(MINIMAL)], engine=parser_engine))
    assert labels == {MINIMAL: None}
    assert all(key != "belongsToContainer" for rows in objects for key, _ in rows)


def test_container_find_all_xml_and_rdf_parser(tmp_path):
    """Zip members carry the zip next to their name; the old rdf_parser.load_RDF_to_list writes the same row."""
    from triplets import rdf_parser
    path = _zip(tmp_path / "model.zip", {"a.xml": XML})
    (member,) = find_all_xml(path)
    assert (member.name, member.container) == ("a.xml", "model.zip")
    rows = pandas.DataFrame(rdf_parser.load_RDF_to_list(member), columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    assert _distributions(rows)[1] == [[("Type", "Distribution"), ("label", "a.xml"), ("fileName", "a.xml"),
                                        ("belongsToContainer", "model.zip")]]
    assert not hasattr(find_all_xml(MINIMAL)[0], "container")


@pytest.mark.parametrize("label, name", [
    ("/data/models/20220615T2230Z__Belgovia_EQ_1.xml", "20220615T2230Z__Belgovia_EQ_1.xml"),
    ("sub/dir/x.xml", "x.xml"),
    ("C:\\models\\x.xml", "x.xml"),
    ("models\\sub/x.xml", "x.xml"),
    ("x.xml", "x.xml"),
    ("", ""),
])
def test_base_name(label, name):
    """fileName rule: the part of the label after the last / or \\ (any platform)."""
    from triplets.parser.utils import base_name
    assert base_name(label) == name


def _file_names(data):
    """label → fileName (None without that row) of every Distribution object."""
    return {dict(o)["label"]: dict(o).get("fileName") for o in _distributions(data)[1]}


def test_file_name_paths(tmp_path, monkeypatch, parser_engine):
    """Every parsed file gets fileName = its label without directories: absolute, relative and bare paths."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "relative.xml").write_bytes(XML)
    (tmp_path / "bare.xml").write_bytes(XML)
    data = parse([MINIMAL, "sub/relative.xml", Path("bare.xml")], engine=parser_engine)
    assert _file_names(data) == {MINIMAL: "minimal_cim.xml", "sub/relative.xml": "relative.xml", "bare.xml": "bare.xml"}
    assert _distributions(data)[1][0] == [("Type", "Distribution"), ("label", MINIMAL), ("fileName", "minimal_cim.xml")]


def test_file_name_zip_members(tmp_path, parser_engine):
    """A zip member in a sub-directory and a member of a nested zip: fileName drops the member's directories."""
    inner = Path(_zip(tmp_path / "inner.zip", {"deep/a.xml": XML})).read_bytes()
    outer = _zip(tmp_path / "outer.zip", {"sub/dir/x.xml": XML, "nested/inner.zip": inner})
    objects = _distributions(parse(outer, engine=parser_engine))[1]
    assert objects == [
        [("Type", "Distribution"), ("label", "sub/dir/x.xml"), ("fileName", "x.xml"), ("belongsToContainer", "outer.zip")],
        [("Type", "Distribution"), ("label", "deep/a.xml"), ("fileName", "a.xml"), ("belongsToContainer", "inner.zip")],
    ]


def test_file_name_file_objects(parser_engine):
    """A named file object: fileName from its .name (backslashes too); a nameless one gets no fileName row."""
    from io import BytesIO
    named = BytesIO(XML)
    named.name = "C:\\models\\windows.xml"
    assert _file_names(parse(named, engine=parser_engine)) == {"C:\\models\\windows.xml": "windows.xml"}
    nameless = triplets.parser.get_engine(parser_engine)[1].load_rdf_to_dataframe(BytesIO(XML))
    nameless = nameless.to_pandas() if hasattr(nameless, "to_pandas") else nameless
    (rows,) = _distributions(nameless)[1]
    assert [key for key, _ in rows] == ["Type", "label"]          # label: "" or "<file-like>" per engine, as before


# ── Per-engine tests ────────────────────────────────────────────────────────

class TestPythonLxmlPandas:
    def test_basic_load(self):
        df = parse(MINIMAL, engine="python_lxml_pandas")
        assert isinstance(df, pandas.DataFrame)
        assert len(df) > 0
        types = set(df[df["KEY"] == "Type"]["VALUE"])
        assert "Substation" in types


@pytest.mark.skipif(not HAS_PYARROW, reason="pyarrow not installed")
class TestPythonLxmlArrow:
    def test_basic_load(self):
        df = parse(MINIMAL, engine="python_lxml_arrow")
        assert isinstance(df, pandas.DataFrame)
        assert len(df) > 0

    def test_return_arrow(self):
        import pyarrow as pa
        t = parse(MINIMAL, engine="python_lxml_arrow", return_type="arrow")
        assert isinstance(t, pa.Table)
        assert t.num_rows > 0


@pytest.mark.skipif(not HAS_CYTHON_PUGIXML_ARROW, reason="cython_pugixml_arrow not built")
class TestCythonPugixmlArrow:
    def test_basic_load(self):
        df = parse(MINIMAL, engine="cython_pugixml_arrow")
        assert isinstance(df, pandas.DataFrame)
        assert len(df) > 0


# ── Engine parity ───────────────────────────────────────────────────────────

class TestParity:
    def test_row_count_parity(self):
        engines = ["python_lxml_pandas"]
        if HAS_PYARROW:
            engines.append("python_lxml_arrow")
        if HAS_CYTHON_PUGIXML_ARROW:
            engines.append("cython_pugixml_arrow")

        results = {eng: parse(MINIMAL, engine=eng, categorical_columns=None) for eng in engines}
        counts = [len(df) for df in results.values()]
        assert all(c == counts[0] for c in counts), f"Row count mismatch: {dict(zip(results.keys(), counts))}"

    def test_content_parity(self):
        engines = ["python_lxml_pandas"]
        if HAS_PYARROW:
            engines.append("python_lxml_arrow")
        if HAS_CYTHON_PUGIXML_ARROW:
            engines.append("cython_pugixml_arrow")
        if len(engines) < 2:
            pytest.skip("Need at least 2 engines")

        results = {}
        for eng in engines:
            df = parse(MINIMAL, engine=eng, categorical_columns=None).astype(str)
            types = df[df["KEY"] == "Type"]
            meta_ids = set(types[types["VALUE"].isin(["Distribution", "NamespaceMap"])]["ID"])
            data_df = df[~df["ID"].isin(meta_ids)]
            results[eng] = data_df[["KEY", "VALUE"]].sort_values(["KEY", "VALUE"]).reset_index(drop=True).values.tolist()

        ref_name = engines[0]
        for eng in engines[1:]:
            assert results[eng] == results[ref_name], f"{eng} differs from {ref_name}"


# ── DuckDB load ─────────────────────────────────────────────────────────────

def test_duckdb_read_rdf():
    duckdb = pytest.importorskip("duckdb")
    import triplets
    data = duckdb.connect()
    rows = data.read_rdf([MINIMAL])
    assert rows == 17         # no xml_base row: the file declares none (the file location is never recorded)
    assert "Substation" in data.types_dict()


# ── RealGrid (large data, session scoped) ───────────────────────────────────

def test_realgrid_parse_and_meta(realgrid_data):
    assert len(realgrid_data) > 1_000_000
    assert "ACLineSegment" in set(realgrid_data[realgrid_data["KEY"] == "Type"]["VALUE"])
    assert "Distribution" in realgrid_data["VALUE"].values


def test_parse_batches_parallel_prefetch(tmp_path):
    """max_workers keeps batch order (in-order bounded prefetch) and row parity."""
    pytest.importorskip("pyarrow")
    import zipfile
    archive = tmp_path / "many.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        for i in range(6):
            bundle.write(MINIMAL, f"f{i}.xml")
    sequential = list(triplets.parser.parse_batches(archive))
    parallel = list(triplets.parser.parse_batches(archive, max_workers=3))
    assert len(parallel) == len(sequential) == 6
    assert [b.num_rows for b in parallel] == [b.num_rows for b in sequential]


def test_workers_give_the_rows_of_one_thread(tmp_path, parser_engine):
    """In file order, also for files with named graphs."""
    from triplets._header import without_graph_ids, without_metadata
    names = " ".join(f"<cim:Line rdf:ID='_{i}'><cim:IdentifiedObject.name>FILE {i}</cim:IdentifiedObject.name></cim:Line>"
                     for i in range(500))
    content = ('<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns:cim="http://iec.ch/TC57/CIM100#" '
               'xmlns:dm="http://iec.ch/TC57/61970-552/DifferenceModel/1#"><dm:DifferenceModel rdf:about="urn:uuid:FILE">'
               f'<dm:reverseDifferences rdf:parseType="Statements">{names}</dm:reverseDifferences>'
               f'<dm:forwardDifferences rdf:parseType="Statements">{names}</dm:forwardDifferences>'
               f'</dm:DifferenceModel>{names}</rdf:RDF>')
    paths = [MINIMAL] * 4
    for file in range(20):
        paths.append(tmp_path / f"{file}.xml")
        paths[-1].write_text(content.replace("FILE", str(file)))

    def rows(data):
        sizes = data.groupby("INSTANCE_ID", sort=False, observed=True).size().tolist()
        return sizes, without_graph_ids(without_metadata(data))[["ID", "KEY", "VALUE"]].astype(str).to_numpy().tolist()

    one_thread = rows(parse(paths, engine=parser_engine))
    assert len(one_thread[0]) == 4 + 20 * 3
    assert rows(parse(paths, engine=parser_engine, max_workers=8)) == one_thread


@pytest.mark.skipif(sys.platform != "linux", reason="needs RLIMIT_AS")
@pytest.mark.parametrize("count, name", [(100_000, "a name that is long enough"),
                                         (1, "split by a comment <!-- -->" + "long " * 4_000_000)],
                         ids=["many_rows", "long_text"])
def test_compiled_parser_without_enough_memory(tmp_path, count, name):
    """A MemoryError, whether the XML or the rows (ArrowMemoryError) do not fit: no crash and no missing rows."""
    pytest.importorskip("triplets.parser.cython_pugixml_arrow")
    objects = "".join(f'<cim:Line rdf:ID="_{i}"><cim:IdentifiedObject.name>{name}</cim:IdentifiedObject.name></cim:Line>'
                      for i in range(count))
    path = tmp_path / "big.xml"
    path.write_text('<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
                    f'xmlns:cim="http://iec.ch/TC57/CIM100#">{objects}</rdf:RDF>')
    script = tmp_path / "limits.py"      # another process: the limit is for all of it
    script.write_text("""
import resource, sys
from triplets.parser.cython_pugixml_arrow import load_rdf_to_dataframe
no_limit = resource.getrlimit(resource.RLIMIT_AS)
for megabytes in range(16, 400):
    used = int(open("/proc/self/statm").read().split()[0]) * resource.getpagesize()
    resource.setrlimit(resource.RLIMIT_AS, (used + megabytes * 2**20, no_limit[1]))
    try:
        result = "all rows" if load_rdf_to_dataframe(sys.argv[1]).num_rows > 2 * int(sys.argv[2]) else "missing rows"
    except MemoryError as error:
        result = type(error).__name__
    resource.setrlimit(resource.RLIMIT_AS, no_limit)
    print(result)
    if result == "all rows":
        break
""")
    run = subprocess.run([sys.executable, str(script), str(path), str(count)],
                         capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, run.stderr
    assert set(run.stdout.splitlines()) == {"MemoryError", "ArrowMemoryError", "all rows"}


def test_load_rdf_to_list_gives_the_rows_of_the_engines(tmp_path):
    """A default namespace has the KEY "" and a Path its whole text as the label."""
    from triplets import rdf_parser
    path = tmp_path / "a.xml"
    path.write_text('<RDF xmlns="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xml:base="http://base/">'
                    '<Description about="x"/></RDF>')

    def rows(data):
        return [row[1:3] for row in data]

    engine = triplets.parser.parse(path, engine="python_lxml_pandas", return_type="pandas")
    assert rows(rdf_parser.load_RDF_to_list(path)) == rows(engine.itertuples(index=False, name=None))
    assert ("", "http://www.w3.org/1999/02/22-rdf-syntax-ns#") in rows(rdf_parser.load_RDF_to_list(path))


@pytest.mark.parametrize("engine", ["python_lxml_pandas", "python_lxml_arrow"])
def test_lxml_engines_read_a_stream(engine):
    """A file object is read from its start; one that cannot seek, or has only read(), as it is."""
    import io
    from triplets import rdf_parser
    xml = (b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><rdf:Description rdf:about="#x"/></rdf:RDF>')

    class Stream(io.BytesIO):
        name = "a.xml"

        def seekable(self):
            return False

        def seek(self, *args):
            raise io.UnsupportedOperation("seek")

    class ReadOnly:
        name = "a.xml"

        def __init__(self):
            self.read = io.BytesIO(xml).read

    partly_read = io.BytesIO(xml)
    partly_read.name = "a.xml"
    partly_read.read(9)
    read = triplets.parser.get_engine(engine)[1].load_rdf_to_dataframe
    for file_object in (Stream(xml), ReadOnly(), partly_read):
        assert len(read(file_object)) == 6
    assert len(rdf_parser.load_RDF_to_list(ReadOnly())) == 6


@pytest.mark.parametrize("engine", ["python_lxml_pandas", "python_lxml_arrow", "cython_pugixml_arrow"])
def test_engine_logs_its_steps_at_debug(engine, caplog):
    if engine != "python_lxml_pandas":
        pytest.importorskip("pyarrow")
    if engine == "cython_pugixml_arrow":
        pytest.importorskip("triplets.parser.cython_pugixml_arrow")
    with caplog.at_level("INFO", logger="triplets.parser"):
        parse(MINIMAL, engine=engine)
    assert "XML parse" not in caplog.text
    with caplog.at_level("DEBUG", logger="triplets.parser"):
        parse(MINIMAL, engine=engine)
    assert "XML parse: " in caplog.text and "Extraction: " in caplog.text
