# -------------------------------------------------------------------------------
# Name:        export/csv_pandas.py
# Purpose:     Export triplet DataFrames to CSV format
# -------------------------------------------------------------------------------
import os
import logging

from io import BytesIO

from triplets._header import instance_file_names
from triplets.tools import triplets_to_tableviews

logger = logging.getLogger(__name__)


def export_to_csv(data, path=None, multivalue=True, export_to_memory=False, single_file=False, base_filename=None,
                  string_to_number=False):
    """Export triplet data to CSV files, with each type as a separate file.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing RDF data.
    path : str, optional
        Directory path to save CSV file(s).
    multivalue : bool, default True
        If True, aggregate duplicate (ID, KEY) pairs into lists.
    export_to_memory : bool, default False
        If True, return BytesIO objects; if False, save to disk.
    single_file : bool, default False
        If True, export all data using a single base filename. Else one file per
        INSTANCE_ID and type: ``<label>_<type>.csv``, the ``label`` of the instance's
        ``Distribution`` object (the source file name, as CIM XML names its files) without
        its extension — a directory in the label is kept, under *path*; ``<uuid>_<type>.csv``
        without one.
    base_filename : str, optional
        Base filename when single_file=True. If None, uses 'export'.
    string_to_number : bool, default False
        False writes every VALUE as its text. True converts the columns that hold
        only numbers to numbers first, so they are written in the number's form
        (``007`` → ``7``).
    """
    if single_file:
        if base_filename is None:
            base_filename = 'export'
        tableviews = triplets_to_tableviews(data, string_to_number=string_to_number, multivalue=multivalue)
        exported_files = []
        for class_type, class_data in tableviews.items():
            file_name = '{}_{}.csv'.format(base_filename, class_type)
            output = BytesIO()
            output.name = file_name
            output.write(class_data.to_csv().encode('utf-8'))
            output.seek(0)
            exported_files.append(output)
    else:
        exported_files = []
        for instance_id, label in instance_file_names(data):
            instance_data = data[data.INSTANCE_ID == instance_id]
            tableviews = triplets_to_tableviews(instance_data, string_to_number=string_to_number, multivalue=multivalue)
            base_name = os.path.splitext(label)[0]
            for class_type, class_data in tableviews.items():
                file_name = '{}_{}.csv'.format(base_name, class_type)
                output = BytesIO()
                output.name = file_name
                output.write(class_data.to_csv().encode('utf-8'))
                output.seek(0)
                exported_files.append(output)

    if export_to_memory:
        return exported_files
    else:
        if path is None:
            path = os.getcwd()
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
