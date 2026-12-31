# -------------------------------------------------------------------------------
# Name:        export/csv_pandas.py
# Purpose:     Export triplet DataFrames to CSV format
# -------------------------------------------------------------------------------
from functools import partial

import pandas

from triplets.tools import triplets_to_tableviews
from .files import export_csv_files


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
    tableviews = partial(triplets_to_tableviews, string_to_number=string_to_number, multivalue=multivalue)
    return export_csv_files(data, tableviews, pandas.DataFrame.to_csv, path, export_to_memory, single_file, base_filename)
