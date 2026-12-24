"""A missing optional package names the extra that installs it."""
import sys

import pandas
import pytest

import triplets

from triplets._rdflib_loader import load_dataset

DATA = pandas.DataFrame([("b", "Type", "Breaker", "i1")], columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])
FINDINGS = pandas.DataFrame(columns=triplets.validation.report.VIOLATION_COLUMNS)


@pytest.mark.parametrize("module, extra, call", [
    ("networkx", "networkx", lambda: DATA.export_to_networkx()),
    ("openpyxl", "excel", lambda: DATA.export_to_excel(export_to_memory=True)),
    ("openpyxl", "excel", lambda: triplets.validation.report.to_excel(FINDINGS, export_to_memory=True)),
    ("rdflib", "validation", lambda: triplets.validation.shacl.validate(DATA, "shapes.ttl", engine="pandas")),
    ("rdflib", "validation", lambda: triplets.validation.report.to_shacl_report(FINDINGS, export_to_memory=True)),
    ("rdflib", "sparql", lambda: load_dataset(DATA)),
])
def test_message_names_the_extra(monkeypatch, module, extra, call):
    monkeypatch.setitem(sys.modules, module, None)   # import raises ModuleNotFoundError
    with pytest.raises(ModuleNotFoundError, match=rf"{module} is not installed\. Install with: pip install triplets\[{extra}\]"):
        call()
