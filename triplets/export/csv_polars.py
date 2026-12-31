"""CSV export using polars native write_csv.

Exports triplet data to CSV files, one per type. Uses polars for fast I/O.
"""

from functools import partial

import polars

from triplets.tools.polars_engine import triplets_to_tableviews
from .files import export_csv_files


def export_to_csv(data, path=None, multivalue=True, export_to_memory=False, single_file=False, base_filename=None,
                  string_to_number=False):
    """Export triplet data (polars.DataFrame) to CSV files, with each type as a separate file.

    Same parameters and return value as :func:`csv_pandas.export_to_csv`; see there for
    full documentation.
    """
    tableviews = partial(triplets_to_tableviews, string_to_number=string_to_number, multivalue=multivalue)
    return export_csv_files(data, tableviews, polars.DataFrame.write_csv, path, export_to_memory, single_file, base_filename)
