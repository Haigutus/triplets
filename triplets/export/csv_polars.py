"""CSV export using polars native write_csv.

Exports triplet data to CSV files, one per type. Uses polars for fast I/O.
"""

import os
import logging
from io import BytesIO

import polars as pl

from triplets._header import instance_file_names

logger = logging.getLogger(__name__)


def export_to_csv(data, path=None, multivalue=True, export_to_memory=False, single_file=False, base_filename=None,
                  string_to_number=False):
    """Export triplet data to CSV files using polars.

    Parameters
    ----------
    data : polars.DataFrame
        Triplet dataset with columns [ID, KEY, VALUE, INSTANCE_ID].
    path : str, optional
        Directory path to save CSV files.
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
    from triplets.tools import polars_engine

    def _tableviews(df):
        td = polars_engine.types_dict(df)
        views = {}
        for class_name in td:
            tv = polars_engine.type_tableview(df, class_name, string_to_number=string_to_number, multivalue=multivalue)
            if tv is not None:
                views[class_name] = tv
        return views

    if single_file:
        if base_filename is None:
            base_filename = "export"
        tableviews = _tableviews(data)
        exported_files = []
        for class_type, class_data in tableviews.items():
            file_name = f"{base_filename}_{class_type}.csv"
            output = BytesIO()
            output.name = file_name
            class_data.write_csv(output)
            output.seek(0)
            exported_files.append(output)
    else:
        exported_files = []
        for instance_id, label in instance_file_names(data):
            instance_data = data.filter(pl.col("INSTANCE_ID") == instance_id)
            tableviews = _tableviews(instance_data)
            base_name = os.path.splitext(label)[0]
            for class_type, class_data in tableviews.items():
                file_name = f"{base_name}_{class_type}.csv"
                output = BytesIO()
                output.name = file_name
                class_data.write_csv(output)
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
            with open(export_path, "wb") as f:
                file_object.seek(0)
                f.write(file_object.read())
            exported_file_names.append(file_object.name)
            logger.info(f"Saved {export_path}")
        return exported_file_names
