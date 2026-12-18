"""Violations reports: context, source locations and exports of a violations frame.

Every function takes the violations DataFrame a validation returned
(``shacl.validate``, ``schema.validate`` / ``validate_structure`` / ``validate_associations``),
or the same frame in polars or arrow (read as pandas, without the run metadata
``attrs``); a frame they return is pandas:

- ``enrich`` — context columns (``ENRICHMENT_COLUMNS``) from the data, shapes and schema;
- ``locate`` — source file positions (``LOCATION_COLUMNS``) from the original files;
- ``to_sarif`` / ``to_shacl_report`` / ``to_csv`` / ``to_excel`` — the exports;
- ``concat_violations`` — several runs' frames as one, run metadata merged;
- ``has_violation`` — whether a frame holds a data Violation (shape notes do not count).
"""
from . import context, locations, shacl_report
from .context import concat_violations, enrich
from .locations import locate
from .sarif import to_sarif
from .shacl_report import has_violation, to_csv, to_excel, to_shacl_report

#: The columns every violations frame has; a validation run adds INSTANCE_ID, some add more (VALUE_KIND, ID_KIND, PROFILE).
VIOLATION_COLUMNS = shacl_report.VIOLATION_COLUMNS
#: The context columns ``enrich`` adds.
ENRICHMENT_COLUMNS = context.ENRICHMENT_COLUMNS
#: The source position columns ``locate`` adds.
LOCATION_COLUMNS = locations.LOCATION_COLUMNS
#: The VIOLATION_TYPE of a run the engine gave up on (pyshacl's ValidationFailure): the report is partial.
VALIDATION_FAILURE = shacl_report.VALIDATION_FAILURE

__all__ = ["enrich", "locate", "to_sarif", "to_shacl_report", "to_csv", "to_excel", "concat_violations",
           "has_violation", "VIOLATION_COLUMNS", "ENRICHMENT_COLUMNS", "LOCATION_COLUMNS", "VALIDATION_FAILURE"]
