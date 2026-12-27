"""cim-spreadsheet round trip: CIM XML -> xlsx / CSV -> CIM XML gives the same triples."""
import shutil
import sys
from pathlib import Path

import pytest
from _parity import SKIP_REASON, SVEDALA_DIR, SVEDALA_FILES

import triplets
from triplets.cli import cim_spreadsheet
from triplets.export_schema import schemas


RDF_MAP = str(schemas.ENTSOE_CGMES_3_0_0_552_ED1)


def triples(paths):
    """(ID, KEY, VALUE) of the model objects, every VALUE as its text."""
    data = triplets.parse(paths)
    meta = data.loc[(data["KEY"] == "Type") & data["VALUE"].isin(["Distribution", "NamespaceMap"]), "ID"]
    data = data[~data["ID"].isin(meta) & (data["KEY"] != "Model.applicationSoftware")]
    return {(str(i), str(k), str(v)) for i, k, v in zip(data["ID"], data["KEY"], data["VALUE"])}


EQ = str(Path(next(path for path in SVEDALA_FILES if "_EQ_" in path)).resolve())


@pytest.fixture(scope="module")
def reference():
    return triples(EQ)


@pytest.fixture
def source(tmp_path, monkeypatch):
    """The EQ copied into the test directory, so the to-cim output stays in tmp_path."""
    if not SVEDALA_DIR.exists():
        pytest.skip(SKIP_REASON)
    monkeypatch.chdir(tmp_path)
    return shutil.copy(EQ, Path(EQ).name)


@pytest.mark.parametrize("fmt, spreadsheet", [("excel", "model.xlsx"), ("csv", "csv")])
def test_round_trip_same_triples(source, reference, fmt, spreadsheet):
    cim_spreadsheet.cim_to_spreadsheet(source, spreadsheet, format=fmt, zip_output=False)
    cim_spreadsheet.spreadsheet_to_cim(spreadsheet, "out", format=fmt, rdf_map=RDF_MAP, zip_output=False)
    assert triples([str(path) for path in Path("out").glob("*.xml")]) == reference


def test_command_line_to_cim(source, reference, monkeypatch):
    """The documented command: cim-spreadsheet -i model.xlsx -o out/ --rdf-map <schema>, here the name of a bundled one."""
    cim_spreadsheet.cim_to_spreadsheet(source, "model.xlsx")
    monkeypatch.setattr(sys, "argv", ["cim-spreadsheet", "-i", "model.xlsx", "-o", "out/",
                                      "--rdf-map", "ENTSOE_CGMES_3.0.0_552_ED1", "--no-zip"])
    cim_spreadsheet.main()
    assert triples([str(path) for path in Path("out").glob("*.xml")]) == reference


def sheets(path):
    import openpyxl
    return set(openpyxl.load_workbook(path, read_only=True).sheetnames)


def test_parser_metadata_left_out_by_default(source, monkeypatch):
    """Same options as cim-diff: NamespaceMap and Distribution (which holds the
    source path) are left out unless --keep-metadata; -ex adds model classes."""
    def run(output, *options):
        monkeypatch.setattr(sys, "argv", ["cim-spreadsheet", "-i", source, "-o", output, *options])
        cim_spreadsheet.main()
        return sheets(output)
    default = run("default.xlsx")
    assert not default & {"NamespaceMap", "Distribution"}
    assert run("fewer.xlsx", "-ex", "ACLineSegment") == default - {"ACLineSegment"}
    everything = run("all.xlsx", "--keep-metadata")
    assert everything == default | {"NamespaceMap", "Distribution"}
    assert run("both.xlsx", "--keep-metadata", "-ex", "ACLineSegment,Terminal") == everything - {"ACLineSegment", "Terminal"}


def test_to_cim_exclusions(source):
    cim_spreadsheet.cim_to_spreadsheet(source, "model.xlsx")
    cim_spreadsheet.spreadsheet_to_cim("model.xlsx", "out", rdf_map=RDF_MAP, zip_output=False,
                                       exclude_objects=["ACLineSegment"])
    types = {value for _, key, value in triples([str(path) for path in Path("out").glob("*.xml")]) if key == "Type"}
    assert "ACLineSegment" not in types and "Terminal" in types


SSH = str(Path(next(path for path in SVEDALA_FILES if "_SSH_" in path)).resolve())


def cim_diff(monkeypatch, capsys, *argv):
    """Run cim-diff; returns (exit code, stdout)."""
    from triplets.cli import cim_diff
    monkeypatch.setattr(sys, "argv", ["cim-diff", *argv])
    with pytest.raises(SystemExit) as exit:
        cim_diff.main()
    return exit.value.code, capsys.readouterr().out


@pytest.mark.parametrize("options, shown, hidden", [
    ([], ["  ACLineSegment"], ["  NamespaceMap", "  Distribution"]),
    (["-ex", "ACLineSegment"], [], ["  ACLineSegment", "  NamespaceMap", "  Distribution"]),
    (["--keep-metadata"], ["  ACLineSegment", "  NamespaceMap", "  Distribution"], []),
    (["--keep-metadata", "-ex", "ACLineSegment,NamespaceMap"], ["  Distribution"], ["  ACLineSegment", "  NamespaceMap"]),
])
def test_cim_diff_exclusions(monkeypatch, capsys, options, shown, hidden):
    """cim-diff takes the shared exclusion options (EQ vs SSH), before or after the files."""
    for argv in ([EQ, SSH, *options], [*options, EQ, SSH]):
        code, out = cim_diff(monkeypatch, capsys, *argv)
        assert code == 1 and out.startswith("--- ")
        assert all(text in out for text in shown)
        assert not any(text in out for text in hidden)


def test_cim_diff_exit_codes(monkeypatch, capsys):
    """As diff: 0 when equal (file names and empty sections only), 1 different, 2 error."""
    code, out = cim_diff(monkeypatch, capsys, EQ, EQ)
    assert code == 0 and out.startswith("--- ") and out.rstrip().endswith("Changed:")
    assert cim_diff(monkeypatch, capsys, EQ, SSH)[0] == 1
    assert cim_diff(monkeypatch, capsys, EQ, "missing.xml")[0] == 2


def test_cim_diff_zip_container_is_metadata(tmp_path, monkeypatch, capsys):
    """The Distribution belongsToContainer row (the zip name) is left out with Distribution: the same
    model in two zips of different names diffs equal; --keep-metadata shows the zip change."""
    import zipfile
    zips = [str(tmp_path / name) for name in ("first.zip", "second.zip")]
    for path in zips:
        with zipfile.ZipFile(path, "w") as bundle:
            bundle.write(EQ, Path(EQ).name)
    code, out = cim_diff(monkeypatch, capsys, *zips)
    assert code == 0 and "belongsToContainer" not in out
    code, out = cim_diff(monkeypatch, capsys, *zips, "--keep-metadata")
    assert code == 1 and "belongsToContainer -> first.zip" in out and "belongsToContainer -> second.zip" in out


def test_cim_diff_report_options(monkeypatch, capsys):
    """--stat prints only the counts; --include narrows the types; --context adds unchanged values."""
    _, full = cim_diff(monkeypatch, capsys, EQ, SSH)
    _, stat = cim_diff(monkeypatch, capsys, EQ, SSH, "--stat")
    assert full.startswith(stat) and len(full) > len(stat)
    assert not any(" -> " in line for line in stat.splitlines())
    _, only = cim_diff(monkeypatch, capsys, EQ, SSH, "--include", "ACLineSegment", "--stat")
    assert "  ACLineSegment" in only and "  Terminal" not in only
    _, only = cim_diff(monkeypatch, capsys, EQ, SSH, "--include", "ACLineSegment,Terminal", "-ex", "Terminal", "--stat")
    assert "  ACLineSegment" in only and "  Terminal" not in only
    _, only = cim_diff(monkeypatch, capsys, EQ, SSH, "--include", "NamespaceMap", "--stat")
    assert "  NamespaceMap" in only and "  ACLineSegment" not in only


def test_cim_diff_context(tmp_path, monkeypatch, capsys):
    changed = tmp_path / "changed.xml"
    text = Path(EQ).read_text(encoding="utf-8")
    changed.write_text(text.replace("<cim:ACLineSegment.r>", "<cim:ACLineSegment.r>1", 1), encoding="utf-8")
    _, plain = cim_diff(monkeypatch, capsys, EQ, str(changed))
    _, context = cim_diff(monkeypatch, capsys, EQ, str(changed), "--context", "IdentifiedObject.name")
    assert "\n IdentifiedObject.name -> " not in plain
    assert "\n IdentifiedObject.name -> " in context


def test_version(monkeypatch, capsys):
    code, out = cim_diff(monkeypatch, capsys, "--version")
    assert code == 0 and triplets.__version__ in out


def test_to_cim_without_rdf_map(source, caplog):
    """No schema: a warning, and every class written in the triplets namespace."""
    cim_spreadsheet.cim_to_spreadsheet(source, "model.xlsx")
    cim_spreadsheet.spreadsheet_to_cim("model.xlsx", "out", zip_output=False)
    assert "No rdf_map given" in caplog.text
    [written] = Path("out").glob("*.xml")
    assert "<triplets:IdentifiedObject.name>" in written.read_text()


def test_round_trip_with_metadata_writes_to_label(source, reference):
    """--keep-metadata: to-cim writes each instance to its Distribution label, a relative
    label under -o (folders created)."""
    Path("src").mkdir()
    relative = shutil.move(source, "src")
    cim_spreadsheet.cim_to_spreadsheet(relative, "model.xlsx")  # Python API keeps the metadata
    cim_spreadsheet.spreadsheet_to_cim("model.xlsx", "out", rdf_map=RDF_MAP, zip_output=False)
    assert triples([str(Path("out") / relative)]) == reference


@pytest.mark.parametrize("fmt, spreadsheet", [("excel", "model.xlsx"), ("csv", "csv")])
def test_round_trip_keeps_texts_that_read_as_missing_or_formula(tmp_path, monkeypatch, fmt, spreadsheet):
    """NaN is a legal xsd:float text and NA a legal name: only an empty cell is no value;
    a text starting with = is a text cell, not a formula."""
    import pandas
    monkeypatch.chdir(tmp_path)
    texts = ["NaN", "NA", "null", "None", "N/A", "nan", "=1+2", "INF", "#N/A", "#REF!", "#DIV/0!"]
    rows = [(f"00000000-0000-0000-0000-{n:012d}", key, value, "i1") for n, text in enumerate(texts)
            for key, value in (("Type", "ACLineSegment"), ("IdentifiedObject.name", text))]
    data = pandas.DataFrame(rows, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
    data.export_to_cimxml(rdf_map=None, export_type="xml_per_instance", export_base_path=str(tmp_path))
    (model,) = [path.name for path in tmp_path.glob("*.xml")]   # relative: to-cim writes the label under out
    cim_spreadsheet.cim_to_spreadsheet(model, spreadsheet, format=fmt, zip_output=False)
    cim_spreadsheet.spreadsheet_to_cim(spreadsheet, "out", format=fmt, zip_output=False)
    back = triplets.parse([str(path) for path in Path("out").glob("*.xml")])
    assert sorted(back.loc[back["KEY"] == "IdentifiedObject.name", "VALUE"]) == sorted(texts)


# ── input: every place a table can be in, on a two-object model (no test data needed) ──
BREAKER = "ID,Type,IdentifiedObject.name\nb1,Breaker,B1\n"
LINE = "ID,Type,IdentifiedObject.name\nl1,Line,L1\n"


def to_cim(monkeypatch, source, *options):
    """{ID: name} of the model that the command writes."""
    monkeypatch.setattr(sys, "argv", ["cim-spreadsheet", "-i", str(source), "-o", "out", "--no-zip", *options])
    cim_spreadsheet.main()
    data = triplets.parse([str(path) for path in Path("out").glob("*.xml")])
    names = data[data["KEY"] == "IdentifiedObject.name"]
    return dict(zip(names["ID"], names["VALUE"]))


def zipped(name, **files):
    import zipfile
    with zipfile.ZipFile(name, "w") as archive:
        for member, content in files.items():
            archive.writestr(member.replace("__", "/").replace("_dot_", "."), content)
    return name


def workbook(**tables):
    import io
    import pandas
    pytest.importorskip("openpyxl")
    buffer = io.BytesIO()
    with pandas.ExcelWriter(buffer) as writer:
        for name, text in tables.items():
            pandas.read_csv(io.StringIO(text)).to_excel(writer, sheet_name=name, index=False)
    return buffer.getvalue()


@pytest.fixture
def here(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_to_cim_from_a_zipped_workbook(here, monkeypatch):
    source = zipped("book.zip", book_dot_xlsx=workbook(Breaker=BREAKER, Line=LINE))
    assert to_cim(monkeypatch, source) == {"b1": "B1", "l1": "L1"}


def test_to_cim_from_csv_file_directory_and_zip(here, monkeypatch):
    (here / "Breaker.csv").write_text(BREAKER)
    assert to_cim(monkeypatch, "Breaker.csv") == {"b1": "B1"}
    shutil.rmtree("out")
    assert to_cim(monkeypatch, here) == {"b1": "B1"}
    shutil.rmtree("out")
    # the same table name in two folders: both are read
    source = zipped("two.zip", a__Breaker_dot_csv=BREAKER, b__Breaker_dot_csv=BREAKER.replace("b1", "b2"))
    assert to_cim(monkeypatch, source) == {"b1": "B1", "b2": "B1"}


def test_to_cim_format_selects_the_files(here, monkeypatch):
    source = zipped("both.zip", book_dot_xlsx=workbook(Line=LINE), Breaker_dot_csv=BREAKER)
    assert to_cim(monkeypatch, source, "-f", "csv") == {"b1": "B1"}


def test_to_cim_triplets_sheet(here, monkeypatch, caplog):
    raw = "ID,KEY,VALUE\nl1,Type,Line\nl1,IdentifiedObject.name,L1\n"
    source = zipped("raw.zip", Breaker_dot_csv=BREAKER, Raw_dot_csv=raw)
    assert to_cim(monkeypatch, source, "-t", "Raw") == {"b1": "B1", "l1": "L1"}
    shutil.rmtree("out")
    assert to_cim(monkeypatch, source, "--sheets", "Breaker", "Missing", "-t", "Absent") == {"b1": "B1"}
    assert "'Missing' not found" in caplog.text and "'Absent' not found" in caplog.text


@pytest.mark.parametrize("direction", ["to-cim", "to-spreadsheet"])
def test_input_without_data_is_an_error(here, monkeypatch, capsys, direction):
    monkeypatch.setattr(sys, "argv", ["cim-spreadsheet", "-i", zipped("empty.zip", readme_dot_txt="x"), "-o", "out.xlsx", "-d", direction])
    with pytest.raises(SystemExit) as stop:
        cim_spreadsheet.main()
    assert stop.value.code == 1 and "empty.zip" in capsys.readouterr().err
    assert not Path("out.xlsx").exists()


@pytest.mark.parametrize("input_name, output", [("model.xml", "out.xlsx"), ("model.xml", "out.zip"), ("Line.csv", "Export.zip")])
def test_types_that_are_not_in_the_input_leave_the_output_file(here, monkeypatch, capsys, input_name, output):
    Path("Line.csv").write_text(LINE)
    Path("model.xml").write_text('''<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns:cim="http://cim#">
        <cim:Line rdf:about="urn:uuid:l1"/></rdf:RDF>''')
    Path(output).write_text("before")
    monkeypatch.setattr(sys, "argv", ["cim-spreadsheet", "-i", input_name, "-o", output, "--include", "Lien"])
    with pytest.raises(SystemExit):
        cim_spreadsheet.main()
    assert "no object with a Type" in capsys.readouterr().err and Path(output).read_text() == "before"


def test_direction_comes_from_the_input(here):
    (here / "xml").mkdir()
    (here / "xml" / "a.xml").write_text("<x/>")
    detect = cim_spreadsheet.detect_conversion_direction
    assert detect("model.xml") == detect(str(here / "xml")) == detect(zipped("m.zip", a_dot_xml="<x/>")) == "to-spreadsheet"
    assert detect("data.xlsx") == detect("DATA.XLSM") == detect(zipped("t.ZIP", a_dot_csv=BREAKER)) == "to-cim"
    assert detect(zipped("both.zip", a_dot_xml="<x/>", notes_dot_csv=BREAKER)) == "to-spreadsheet"
    with pytest.raises(ValueError, match="--direction"):
        detect("data.txt")


def test_to_cim_reads_the_files_as_one_model(here, monkeypatch):
    """The same table as CSV and Excel, and one object in two files: every value once."""
    more = "ID,Type,Switch.open\nb1,Breaker,true\n"
    source = zipped("model.zip", Breaker_dot_csv=BREAKER, book_dot_xlsx=workbook(Breaker=BREAKER),
                    ssh_dot_xlsx=workbook(Breaker=more))
    assert to_cim(monkeypatch, source) == {"b1": "B1"}
    [written] = Path("out").glob("*.xml")
    back = triplets.parse(str(written))
    assert sorted(back.loc[back["ID"] == "b1", "KEY"]) == ["IdentifiedObject.name", "Switch.open", "Type"]


def test_to_cim_leaves_out_what_is_no_table(here, monkeypatch, caplog):
    """The lock file of Excel, the companions of a macOS archive, a sheet without an ID column."""
    book = workbook(Breaker=BREAKER, Notes="text\nhello\n")
    source = zipped("book.zip", **{"~$book_dot_xlsx": "x", "__MACOSX/._book_dot_xlsx": "x", "book_dot_XLSX": book})
    assert to_cim(monkeypatch, source) == {"b1": "B1"}
    assert "'Notes' has no ID column" in caplog.text


@pytest.mark.parametrize("name, content", [("absent.zip", None), ("broken.zip", "x")])
def test_unreadable_input_is_a_message(here, monkeypatch, capsys, caplog, name, content):
    if content:
        (here / name).write_text(content)
    monkeypatch.setattr(sys, "argv", ["cim-spreadsheet", "-i", name, "-o", "out"])
    with pytest.raises(SystemExit) as stop:
        cim_spreadsheet.main()
    assert stop.value.code == 1 and "Error: " in capsys.readouterr().err and "Traceback" not in caplog.text


def test_triplets_sheet_without_a_column_names_it(here, monkeypatch, capsys):
    source = zipped("raw.zip", Raw_dot_csv="ID,VALUE\nl1,Line\n")
    monkeypatch.setattr(sys, "argv", ["cim-spreadsheet", "-i", source, "-o", "out", "-t", "Raw"])
    with pytest.raises(SystemExit):
        cim_spreadsheet.main()
    assert "'Raw' of raw triplets has no column KEY" in capsys.readouterr().err


def test_directory_to_a_zipped_workbook(source, reference, monkeypatch):
    """A directory of CIM XML in; ``-o x.zip -f excel`` writes the workbook in a ZIP archive."""
    import zipfile
    Path("xml").mkdir()
    shutil.move(source, "xml")
    monkeypatch.setattr(sys, "argv", ["cim-spreadsheet", "-i", "xml", "-o", "model.zip", "-f", "excel"])
    cim_spreadsheet.main()
    assert zipfile.ZipFile("model.zip").namelist() == ["model.xlsx"]
    cim_spreadsheet.spreadsheet_to_cim("model.zip", "out", rdf_map=RDF_MAP, zip_output=False)
    assert triples([str(path) for path in Path("out").glob("*.xml")]) == reference
