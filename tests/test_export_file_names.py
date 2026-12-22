"""Per-instance Excel / CSV file names: the instance's ``Distribution`` label, as CIM XML
names its files, with the extension replaced and any directory kept."""
import logging; import re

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


def test_duplicate_instance_labels_warn_with_file_and_instance_ids(caplog):
    data = frame(instance("TP.xml", "instance-a"), instance("TP.xml", "instance-b"))
    with caplog.at_level(logging.WARNING, logger="triplets.export"):
        files = export.export_to_cimxml(
            data, export_to_memory=True, export_type="xml_per_instance"
        )
    assert [file.name for file in files] == ["TP.xml", "TP.xml"]
    assert "TP.xml" in caplog.text
    assert "instance-a" in caplog.text
    assert "instance-b" in caplog.text
