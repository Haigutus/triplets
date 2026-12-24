# -------------------------------------------------------------------------------
# Name:        export/excel_pandas.py
# Purpose:     Export triplet DataFrames to Excel format
# -------------------------------------------------------------------------------
import logging
import os

import pandas

from triplets._header import named_instances
from triplets._registry import require
from triplets.tools import triplets_to_tableviews
from .files import export_files, memory_file, save_file

logger = logging.getLogger(__name__)


def _workbook(name, tableviews, apply_formatting):
    """The xlsx file *name*, in memory, one sheet per tableview. A text that starts with ``=`` and an
    Excel error word (``#N/A``, ``#REF!``, ``#DIV/0!``) stay text cells: openpyxl
    writes them as a formula and an error, which read back as no value."""
    get_column_letter = require("openpyxl", "excel").utils.get_column_letter

    output = memory_file(name)
    with pandas.ExcelWriter(output, engine='openpyxl') as writer:
        for class_type, class_data in tableviews.items():
            class_data.to_excel(writer, sheet_name=class_type)
            sheet = writer.sheets[class_type]
            for row in sheet.iter_rows():
                for cell in row:
                    if cell.data_type in ("f", "e"):
                        cell.data_type = "s"
            if apply_formatting:
                for i in range(1, len(class_data.columns) + 2):
                    sheet.column_dimensions[get_column_letter(i)].width = 38
                sheet.freeze_panes = 'B2'
    output.seek(0)
    return output


def export_to_excel(data, path=None, multivalue=True, export_to_memory=False, single_file=False, filename=None, apply_formatting=True,
                    string_to_number=False):
    """Export triplet data to Excel file(s), with each type on a separate sheet.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing RDF data.
    path : str, optional
        Directory path to save Excel file(s), or file path when single_file=True.
    multivalue : bool, default True
        If True, aggregate duplicate (ID, KEY) pairs into lists.
    export_to_memory : bool, default False
        If True, return BytesIO objects; if False, save to disk.
    single_file : bool, default False
        If True, export all data to a single file. Else one file per INSTANCE_ID:
        ``<label>.xlsx``, the ``label`` of the instance's ``Distribution`` object (the
        source file name, as CIM XML names its files) with its extension replaced — a
        directory in the label is kept, under *path*; ``<uuid>.xlsx`` without one.
    filename : str, optional
        Filename to use when single_file=True. If None, uses 'export.xlsx'. A *path*
        that ends in .xlsx names the file itself.
    apply_formatting : bool, default True
        If True, apply column width and freeze panes formatting.
    string_to_number : bool, default False
        False writes every VALUE as a text cell with its text (``1.0`` stays ``1.0``
        and reads back unchanged). True writes the columns that hold only numbers as
        number cells, for sums and charts in Excel: the text form is not kept
        (``1.0`` → ``1``, ``007`` → ``7``).

    Returns
    -------
    BytesIO, str, or list
        Depends on single_file and export_to_memory flags. Data without a ``Type`` row has no
        sheet to write: a warning is logged and there is no file (None with ``single_file=True``).
    """
    def workbook(name, frame, source=None):
        tableviews = triplets_to_tableviews(frame, string_to_number=string_to_number, multivalue=multivalue)
        if not tableviews:
            logger.warning("%s: no object with a Type, no Excel file", source or name)
            return None
        return _workbook(name, tableviews, apply_formatting)

    path = os.fspath(path or "")
    if not single_file:
        files = [(instance_id, workbook(os.path.splitext(name)[0] + ".xlsx", frame, f"INSTANCE_ID {instance_id}"))
                 for instance_id, name, frame in named_instances(data)]
        return export_files([file for file in files if file[1]], path, export_to_memory)
    if path.endswith(".xlsx") and not export_to_memory and not os.path.isdir(path):
        path, filename = os.path.split(path)
    file_object = workbook("export.xlsx" if filename is None else filename, data)
    if export_to_memory or file_object is None:
        return file_object
    save_file(file_object, os.path.join(path, file_object.name))
    return file_object.name
