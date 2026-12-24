"""Per-instance Excel / CSV file names: the instance's ``Distribution`` label, as CIM XML
names its files, with the extension replaced and any directory kept."""
import re

import pandas
import pytest

from triplets import export

COLUMNS = ["ID", "KEY", "VALUE", "INSTANCE_ID"]


def instance(label, instance_id="i1"):
    """One instance: its Distribution label and a Concept whose own rdfs:label is data."""
    return [(f"dist-{instance_id}", "Type", "Distribution", instance_id), (f"dist-{instance_id}", "label", label, instance_id),
            (f"c-{instance_id}", "Type", "Concept", instance_id), (f"c-{instance_id}", "label", "first concept", instance_id)]


def frame(*rows):
    return pandas.DataFrame([row for rows_ in rows for row in rows_], columns=COLUMNS)


def flavor(data, name):
    return pytest.importorskip("polars").from_pandas(data) if name == "polars" else data


CSV_FLAVORS = ["pandas", "polars"]
LABELS = [("../GeneratedData/FaultCauseType.rdf", "../GeneratedData/FaultCauseType"),
          ("a.b.rdf", "a.b"),
          ("plain", "plain")]


@pytest.mark.parametrize("label,base", LABELS)
def test_excel_named_by_distribution_label(label, base):
    pytest.importorskip("openpyxl")
    files = export.export_to_excel(frame(instance(label)), export_to_memory=True)
    assert [file.name for file in files] == [base + ".xlsx"]        # a data label makes no workbook


@pytest.mark.parametrize("name", CSV_FLAVORS)
@pytest.mark.parametrize("label,base", LABELS)
def test_csv_named_by_distribution_label(name, label, base):
    files = export.export_to_csv(flavor(frame(instance(label)), name), export_to_memory=True)
    assert sorted(file.name for file in files) == [f"{base}_Concept.csv", f"{base}_Distribution.csv"]


def test_cimxml_names_its_file_by_the_same_label():
    files = export.export_to_cimxml(frame(instance("../GeneratedData/FaultCauseType.rdf")), export_to_memory=True,
                                    export_type="xml_per_instance")
    assert [file.name for file in files] == ["../GeneratedData/FaultCauseType.rdf"]


@pytest.mark.parametrize("name", CSV_FLAVORS)
def test_instances_get_distinct_names(name):
    """Labels in one directory starting with "..": each instance keeps its own base name."""
    pytest.importorskip("openpyxl")
    data = frame(instance("../GeneratedData/FaultCauseType.rdf", "i1"), instance("../GeneratedData/Concept.rdf", "i2"))
    if name == "pandas":
        assert sorted(file.name for file in export.export_to_excel(data, export_to_memory=True)) == [
            "../GeneratedData/Concept.xlsx", "../GeneratedData/FaultCauseType.xlsx"]
    csv_names = [file.name for file in export.export_to_csv(flavor(data, name), export_to_memory=True)]
    assert len(csv_names) == len(set(csv_names)) == 4


@pytest.mark.parametrize("name", CSV_FLAVORS)
def test_one_file_per_instance(name):
    """An instance with two Distribution objects (merged files) takes the first label, as CIM XML does."""
    data = frame(instance("first.rdf"), [("dist-x", "Type", "Distribution", "i1"), ("dist-x", "label", "second.rdf", "i1")])
    assert sorted(file.name for file in export.export_to_csv(flavor(data, name), export_to_memory=True)) == [
        "first_Concept.csv", "first_Distribution.csv"]
    if name == "pandas":
        pytest.importorskip("openpyxl")
        assert [file.name for file in export.export_to_excel(data, export_to_memory=True)] == ["first.xlsx"]


@pytest.mark.parametrize("name", CSV_FLAVORS)
def test_missing_directories_are_created(name, tmp_path):
    """Like CIM XML: the label's directory and the target path are created."""
    pytest.importorskip("openpyxl")
    data = frame(instance("../GeneratedData/FaultCauseType.rdf"))
    target = tmp_path / "a" / "out"                                 # missing; the label climbs out of it
    if name == "pandas":
        assert export.export_to_excel(data, path=target) == ["../GeneratedData/FaultCauseType.xlsx"]
        export.export_to_excel(data, path=tmp_path / "single" / "all.xlsx", single_file=True)
        assert (tmp_path / "single" / "all.xlsx").exists()
    export.export_to_csv(flavor(data, name), path=target)
    export.export_to_cimxml(data, export_base_path=str(target), export_type="xml_per_instance")
    written = {path.name for path in (tmp_path / "a" / "GeneratedData").iterdir()}
    assert {"FaultCauseType_Concept.csv", "FaultCauseType_Distribution.csv", "FaultCauseType.rdf"} <= written
    assert ("FaultCauseType.xlsx" in written) is (name == "pandas")


@pytest.mark.parametrize("name", CSV_FLAVORS)
def test_unlabelled_instance_gets_a_uuid_name(name):
    """An instance without a Distribution label is written under a new UUID, as CIM XML writes it."""
    pytest.importorskip("openpyxl")
    data = frame(instance("labelled.rdf", "i1"), [("c-i2", "Type", "Concept", "i2"), ("c-i2", "label", "data", "i2")])
    uuid_name = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
    csv_names = sorted(file.name for file in export.export_to_csv(flavor(data, name), export_to_memory=True))
    assert csv_names[1:] == ["labelled_Concept.csv", "labelled_Distribution.csv"]
    assert re.fullmatch(uuid_name.pattern + "_Concept.csv", csv_names[0])
    xml_names = [file.name for file in export.export_to_cimxml(data, export_to_memory=True, export_type="xml_per_instance")]
    assert re.fullmatch(uuid_name.pattern + r"\.xml", xml_names[1])
    if name == "pandas":
        excel_names = [file.name for file in export.export_to_excel(data, export_to_memory=True)]
        assert excel_names[0] == "labelled.xlsx" and re.fullmatch(uuid_name.pattern + r"\.xlsx", excel_names[1])


def shared_name_warnings(caplog):
    return [record.getMessage() for record in caplog.records if "can be read back" in record.getMessage()]


SHARED = frame(instance("TP.xml", "i1"), instance("other.xml", "i2"), instance("TP.rdf", "i3"))
WARNING = "exported by 2 instances, only the last one can be read back: i1, i3"


@pytest.mark.parametrize("name", CSV_FLAVORS)
@pytest.mark.parametrize("engine", ["python_lxml", "cython_pugixml"])
@pytest.mark.parametrize("export_type", ["xml_per_instance", "xml_per_instance_zip_per_xml", "xml_per_instance_zip_per_all"])
def test_cimxml_warns_of_a_shared_file_name(name, engine, export_type, tmp_path, caplog):
    try:
        export.get_cimxml_engine(engine)
    except Exception as error:      # extension not built in this environment
        pytest.skip(f"{engine} not available: {error}")
    data = frame(instance("TP.xml", "i1"), instance("other.xml", "i2"), instance("TP.xml", "i3"))
    names = export.export_to_cimxml(flavor(data, name), engine=engine, export_type=export_type, export_base_path=tmp_path)
    file_name = "TP.zip" if export_type.endswith("zip_per_xml") else "TP.xml"
    assert shared_name_warnings(caplog) == [f"{file_name}: {WARNING}"]
    if not export_type.endswith("zip_per_all"):
        assert sorted(names) == [file_name, file_name, "other" + file_name[2:]]


@pytest.mark.parametrize("name", CSV_FLAVORS)
def test_csv_and_excel_warn_of_a_shared_file_name(name, tmp_path, caplog):
    """Labels that differ in the extension only: one warning per call, with every file."""
    pytest.importorskip("openpyxl")
    export.export_to_csv(flavor(SHARED, name), path=tmp_path)
    assert [set(message.split(": ")[0].split(", ")) for message in shared_name_warnings(caplog)] == [
        {"TP_Concept.csv", "TP_Distribution.csv"}]
    assert shared_name_warnings(caplog)[0].endswith(WARNING)
    caplog.clear()
    export.export_to_excel(flavor(SHARED, name), path=tmp_path)
    assert shared_name_warnings(caplog) == [f"TP.xlsx: {WARNING}"]


def test_no_warning_where_nothing_is_lost(tmp_path, caplog):
    """Files in memory keep their own content; distinct names and one file for all share none."""
    pytest.importorskip("openpyxl")
    files = export.export_to_cimxml(SHARED, export_to_memory=True)
    assert [file.name for file in files] == ["TP.zip", "other.zip", "TP.rdf.zip"]
    export.export_to_csv(SHARED, export_to_memory=True)
    export.export_to_excel(SHARED, export_to_memory=True)
    export.export_to_csv(SHARED, path=tmp_path, single_file=True)
    export.export_to_cimxml(SHARED, export_base_path=tmp_path, export_type="xml_per_instance")
    assert not shared_name_warnings(caplog)


def test_in_memory_archives_are_at_their_start():
    data = frame(instance("a.xml", "i1"))
    for export_type in ("xml_per_instance_zip_per_xml", "xml_per_instance_zip_per_all"):
        file_object, = export.export_to_cimxml(data, export_to_memory=True, export_type=export_type)
        assert file_object.read() == file_object.getvalue() != b""


@pytest.mark.parametrize("flavor", ["pandas", "polars"])
@pytest.mark.parametrize("exporter", ["export_to_csv", "export_to_excel"])
def test_one_file_per_instance_needs_instance_id(exporter, flavor):
    pytest.importorskip("openpyxl")
    data = SHARED.drop(columns="INSTANCE_ID")
    data = pytest.importorskip("polars").from_pandas(data) if flavor == "polars" else data
    with pytest.raises(ValueError, match="INSTANCE_ID"):
        getattr(export, exporter)(data, export_to_memory=True)
    assert getattr(export, exporter)(data, export_to_memory=True, single_file=True)


def test_excel_returns_the_name_it_writes(tmp_path):
    pytest.importorskip("openpyxl")
    assert export.export_to_excel(SHARED, path=tmp_path / "one.xlsx", single_file=True) == "one.xlsx"
    assert [file.name for file in tmp_path.iterdir()] == ["one.xlsx"]
    file = export.export_to_excel(SHARED, path=tmp_path / "one.xlsx", filename="two.xlsx", single_file=True, export_to_memory=True)
    assert file.name == "two.xlsx"


@pytest.mark.parametrize("flavor", ["pandas", "polars"])
def test_csv_of_no_typed_object_is_no_file(flavor, tmp_path, caplog):
    data = frame([("a", "name", "A", "i2")])
    data = pytest.importorskip("polars").from_pandas(data) if flavor == "polars" else data
    assert export.export_to_csv(data, path=tmp_path) == [] == list(tmp_path.iterdir())
    assert "no CSV file" in caplog.text


@pytest.mark.parametrize("single_file", [True, False])
def test_excel_of_no_typed_object_is_no_file(single_file, tmp_path, caplog):
    """A workbook needs a sheet: an instance without a Type row is left out with a warning."""
    pytest.importorskip("openpyxl")
    untyped = [("a", "name", "A", "i2")]
    assert not export.export_to_excel(frame(untyped), path=tmp_path, single_file=single_file)
    source = "export.xlsx" if single_file else "INSTANCE_ID i2"
    assert f"{source}: no object with a Type" in caplog.text and not list(tmp_path.iterdir())
    export.export_to_excel(frame(untyped, instance("eq.xml")), path=tmp_path, single_file=single_file)
    assert len(list(tmp_path.iterdir())) == 1
