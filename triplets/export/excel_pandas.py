# -------------------------------------------------------------------------------
# Name:        export/excel_pandas.py
# Purpose:     Export triplet DataFrames to Excel format
# -------------------------------------------------------------------------------
import os
import logging

from io import BytesIO

import pandas

from triplets._header import instance_file_names
from triplets.tools import triplets_to_tableviews

logger = logging.getLogger(__name__)


def _write_sheets(output, tableviews, apply_formatting):
    """One sheet per tableview into *output*. A text that starts with ``=`` and an
    Excel error word (``#N/A``, ``#REF!``, ``#DIV/0!``) stay text cells: openpyxl
    writes them as a formula and an error, which read back as no value."""
    from openpyxl.utils import get_column_letter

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
        Filename to use when single_file=True. If None, uses 'export.xlsx'.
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
        Depends on single_file and export_to_memory flags.
    """
    if single_file:
        if filename is None:
            filename = 'export.xlsx'

        tableviews = triplets_to_tableviews(data, string_to_number=string_to_number, multivalue=multivalue)
        output = BytesIO()
        output.name = filename

        _write_sheets(output, tableviews, apply_formatting)

        output.seek(0)

        if export_to_memory:
            return output
        else:
            path = os.getcwd() if path is None else os.fspath(path)
            if os.path.isdir(path) or not path.endswith('.xlsx'):
                export_path = os.path.join(path, filename)
            else:
                export_path = path
            os.makedirs(os.path.dirname(export_path) or ".", exist_ok=True)
            with open(export_path, 'wb') as f:
                f.write(output.read())
            logger.info(f'Saved {export_path}')
            return filename
    else:
        exported_files = []

        for instance_id, label in instance_file_names(data):
            instance_data = data[data.INSTANCE_ID == instance_id]
            tableviews = triplets_to_tableviews(instance_data, string_to_number=string_to_number, multivalue=multivalue)
            file_name = os.path.splitext(label)[0] + '.xlsx'
            output = BytesIO()
            output.name = file_name

            _write_sheets(output, tableviews, apply_formatting)

            output.seek(0)
            exported_files.append(output)

        if export_to_memory:
            return exported_files
        else:
            path = os.getcwd() if path is None else os.fspath(path)
            exported_file_names = []
            for file_object in exported_files:
                export_path = os.path.join(path, file_object.name)
                os.makedirs(os.path.dirname(export_path) or ".", exist_ok=True)
                with open(export_path, 'wb') as f:
                    file_object.seek(0)
                    f.write(file_object.read())
                exported_file_names.append(file_object.name)
                logger.info(f'Saved {export_path}')
            return exported_file_names
