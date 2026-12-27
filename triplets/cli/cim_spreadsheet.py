"""
CIM Spreadsheet Converter CLI Tool
===================================

Command-line tool for converting between CIM XML (Common Information Model) and
spreadsheet formats (Excel/CSV).

This tool provides bidirectional conversion:
- **CIM to Spreadsheet**: Convert CIM XML files to Excel or CSV format
- **Spreadsheet to CIM**: Convert Excel or CSV files back to CIM XML

The tool automatically detects the conversion direction based on file extensions,
making it simple to use without explicit direction specification.

Installation
------------
Excel files need the ``excel`` extra (``openpyxl``); CSV needs no extra::

    pip install triplets[excel]

Usage
-----
After installation, the tool can be invoked in three ways:

1. **As a command-line tool** (recommended)::

    cim-spreadsheet -i input_file -o output_file

2. **As a Python module**::

    python -m triplets.cli.cim_spreadsheet -i input_file -o output_file

3. **Programmatically** in Python code::

    from triplets.cli.cim_spreadsheet import cim_to_spreadsheet, spreadsheet_to_cim

    # Convert CIM to Excel
    cim_to_spreadsheet('model.xml', 'output.xlsx')

    # Convert Excel to CIM
    spreadsheet_to_cim('data.xlsx', 'cim_output/')

Examples
--------
Convert CIM XML to Excel::

    cim-spreadsheet -i model.xml -o output.xlsx

Convert CIM XML to CSV (auto-zipped)::

    cim-spreadsheet -i model.xml -o output.zip -f csv

Convert Excel back to CIM XML::

    cim-spreadsheet -i output.xlsx -o cim_output/

Disable multivalue mode (keep duplicate ID+KEY pairs as separate rows)::

    cim-spreadsheet -i model.xml -o output.xlsx --no-multivalue

Select specific sheets to convert::

    cim-spreadsheet -i data.xlsx -o output/ --sheets ACLineSegment Substation

Include raw triplets sheet::

    cim-spreadsheet -i data.xlsx -o output/ --triplets-sheet RawData

Explicitly specify conversion direction::

    cim-spreadsheet -i model.xml -o output.xlsx -d to-spreadsheet

Force ZIP output for Excel::

    cim-spreadsheet -i model.xml -o output.zip -f excel -z

Disable ZIP output for CSV::

    cim-spreadsheet -i model.xml -o csv_dir/ -f csv --no-zip

Features
--------
- Auto-detection of conversion direction from file extensions
- Support for both Excel (.xlsx) and CSV formats
- ZIP compression support for output files
- Multivalue mode enabled by default (aggregates/unpacks duplicate ID+KEY pairs into lists)
- Sheet/file selection for both Excel and CSV formats
- Raw triplets import from dedicated Excel sheet or CSV file
- Handles zipped input/output files automatically

Notes
-----
- Every value is written as text and read back as text, so it returns as written:
  numbers (``1.0``, ``8e-5``, ``1.0712249999999999``), the texts ``NaN``, ``NA``,
  ``null``, ``None`` and ``N/A``, a text that starts with ``=`` and the Excel error
  words (``#N/A``, ``#REF!``, ``#DIV/0!``) — text cells in Excel, no formula and
  no error. A number is a text cell in Excel. A cell that is edited into a number
  cell is read as Excel stores the number (``1.0`` -> ``1``, 15 significant digits).
- An empty value is an empty cell, and an empty cell is no value: it is not
  written back.
- Excel limits sheet names to 31 characters. Longer class names (e.g.
  ``SynchronousMachineTimeConstantReactance``) are written as is: openpyxl warns
  and Excel may refuse or rename the sheet. Use CSV for such models.
- The spreadsheet leaves out ``NamespaceMap`` and ``Distribution`` by default, so
  to-cim names each CIM XML ``<uuid>.xml`` and declares the schema profile's
  namespaces. With ``--keep-metadata`` in both directions the name is the
  ``Distribution`` ``label``, the path the model was parsed from.
- to-cim writes one ``Export.zip`` in ``-o``, ``--no-zip`` the XML files. With
  ``--keep-metadata`` and ``--no-zip`` an absolute label overwrites the source XML,
  a relative one is created under ``-o``. Edit the label in the spreadsheet, or
  leave the metadata out, to write elsewhere.
- Without ``--rdf-map`` to-cim warns and writes every class in the triplets
  namespace instead of a CIM profile.

See Also
--------
cim-diff : Tool for comparing CIM XML files
triplets.parse : CIM XML to triplets
triplets.tools.tableviews_to_triplets : Spreadsheet tables to triplets
triplets.export.export_to_cimxml : Triplets to CIM XML
"""

import sys
import os
import argparse
import logging
import zipfile
import pandas
from functools import partial
from io import BytesIO
from uuid import uuid4

from ..export import export_to_cimxml
from ..parser import parse
from ..parser.utils import RDF_XML_SUFFIXES
from ..tools import filter_triplets_by_type, tableviews_to_triplets
from . import add_common_arguments, excluded_types, schema_path

# read options of every csv / excel cell: only an empty cell is no value — the texts
# pandas reads as missing by default (NA, NaN, null, None, N/A, nan, …) are values
TEXT_CELLS = {"keep_default_na": False, "na_values": [""]}

# spreadsheet format -> file suffixes; None: any
SUFFIXES = {"excel": (".xlsx", ".xlsm", ".xls"), "csv": (".csv",), None: (".xlsx", ".xlsm", ".xls", ".csv")}


def cim_to_spreadsheet(cim_path, output_path, format=None, zip_output=None, multivalue=True,
                       exclude_objects=(), include_objects=()):
    """
    Convert CIM XML to spreadsheet format (Excel or CSV).

    Handles all orchestration including file I/O, format detection, zipping,
    and conversion through ``triplets.parse``.

    Parameters
    ----------
    cim_path : str
        Path to a CIM XML file, or to a directory or ZIP archive of them
    output_path : str
        Path to output file (for Excel/zipped CSV) or directory (for CSV)
    format : {'excel', 'csv'}, optional
        Output format. If None, auto-detected from output_path extension.
        Defaults to 'excel' if ambiguous.
    zip_output : bool, optional
        Whether to ZIP the output. If None, defaults to True for CSV format,
        False for Excel format.
    multivalue : bool, default True
        If True, aggregate duplicate (ID, KEY) pairs into lists in the output.
        Use False to keep duplicate pairs as separate rows.
    exclude_objects : sequence of str, default ()
        Class names left out, e.g. ``triplets.cli.METADATA_TYPES`` (what the CLI
        leaves out by default).
    include_objects : sequence of str, default ()
        Only these classes (all if empty); ``exclude_objects`` applies after it.

    Raises
    ------
    ImportError
        If openpyxl is not installed and Excel format is requested

    Examples
    --------
    >>> cim_to_spreadsheet('model.xml', 'output.xlsx')
    >>> cim_to_spreadsheet('model.zip', 'output.zip', format='csv')
    >>> cim_to_spreadsheet('model.xml', 'output.xlsx', multivalue=True)
    """

    # Format detection
    if format is None:
        if output_path.endswith((".xlsx", ".xls")):
            format = "excel"
        elif output_path.endswith((".csv", ".zip")) or os.path.isdir(output_path):
            format = "csv"
        else:
            format = "excel"

    # Default zip behavior
    if zip_output is None:
        zip_output = format == "csv" or output_path.endswith(".zip")

    if os.path.isdir(cim_path):
        cim_path = [os.path.join(cim_path, name) for name, _ in _files(cim_path)
                    if name.lower().endswith((*RDF_XML_SUFFIXES, ".zip"))]
    data = parse(cim_path)
    if data.empty:
        raise ValueError(f"no RDF/XML data in {cim_path}")
    data = _selected_types(data, include_objects, exclude_objects, cim_path)

    base_name = os.path.basename(output_path).replace('.zip', '').replace('.xlsx', '').replace('.csv', '')
    if not base_name:
        base_name = 'export'

    if format == "excel":
        excel_file = data.export_to_excel(
            export_to_memory=True,
            multivalue=multivalue,
            single_file=True,
            filename=f"{base_name}.xlsx",
            apply_formatting=True
        )

        if zip_output:
            # Zip the Excel file
            zip_path = output_path if output_path.endswith('.zip') else output_path + '.zip'
            with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(excel_file.name, excel_file.getvalue())
        else:
            # Write directly to file
            with open(output_path, 'wb') as f:
                f.write(excel_file.getvalue())

    elif format == "csv":
        csv_files = data.export_to_csv(
            export_to_memory=True,
            multivalue=multivalue,
            single_file=True,
            base_filename=base_name
        )

        if zip_output:
            # Zip all CSV files
            zip_path = output_path if output_path.endswith('.zip') else output_path + '.zip'
            with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
                for csv_file in csv_files:
                    zf.writestr(csv_file.name, csv_file.getvalue())
        else:
            # Write to directory
            os.makedirs(output_path, exist_ok=True)
            for csv_file in csv_files:
                csv_path = os.path.join(output_path, csv_file.name)
                with open(csv_path, 'wb') as f:
                    f.write(csv_file.getvalue())


def spreadsheet_to_cim(input_path, output_path, format=None, rdf_map=None,
                       export_type=None, multivalue=True, zip_output=None,
                       sheets=None, triplets_sheet=None, exclude_objects=(), include_objects=()):
    """
    Convert spreadsheet format (Excel or CSV) to CIM XML.

    Handles all orchestration including file I/O, format detection, unzipping,
    sheet selection, raw triplets import, and conversion through
    ``triplets.tools.tableviews_to_triplets`` and ``export_to_cimxml``.

    Parameters
    ----------
    input_path : str
        Path to an Excel or CSV file, or to a directory or ZIP archive of them. The files are
        read as one model: a value that is in several of them counts once. A table without
        an ID column is left out.
    output_path : str
        Path to output directory where CIM XML files will be written
    format : {'excel', 'csv'}, optional
        Read only the files of this format, in a directory or ZIP archive that holds both.
    rdf_map : str, optional
        Path to RDF map JSON file (export schema). Without it every class is
        written in the triplets namespace, with a warning.
    export_type : {'xml_per_instance', 'xml_per_instance_zip_per_all', 'xml_per_instance_zip_per_xml'}, optional
        How to package the CIM XML output. If None, defaults to
        'xml_per_instance_zip_per_all' if zip_output=True, else 'xml_per_instance'
    multivalue : bool, default True
        If True, unpack list values into separate triplets during conversion.
        Use False to keep list values as-is in single triplets.
    zip_output : bool, optional
        Whether to ZIP the output. Defaults to True.
    sheets : list of str, optional
        Specific sheet/file names to convert. For Excel, these are sheet names.
        For CSV, these are base filenames (without .csv extension).
        If None, converts all sheets/files except triplets_sheet.
    triplets_sheet : str, optional
        Name of sheet/file containing raw triplets (ID, KEY, VALUE columns)
        to include in the output. For Excel, this is a sheet name. For CSV,
        this is a base filename (without .csv extension).
        This sheet is not processed as tableview data.
    exclude_objects : sequence of str, default ()
        Class names left out of the export.
    include_objects : sequence of str, default ()
        Only these classes (all if empty); ``exclude_objects`` applies after it.

    Returns
    -------
    result
        Export result from triplets.export.export_to_cimxml()

    Raises
    ------
    ImportError
        If openpyxl is not installed and the input is an Excel file
    ValueError
        If the input has no tables with data, or the triplets sheet no ID, KEY or VALUE column

    Examples
    --------
    >>> spreadsheet_to_cim('data.xlsx', 'output/')
    >>> spreadsheet_to_cim('data.zip', 'output/', sheets=['ACLineSegment', 'Substation'])
    >>> spreadsheet_to_cim('data.xlsx', 'output/', triplets_sheet='RawData')
    """

    tables = _read_tables(input_path, SUFFIXES[format])
    raw_triplets = tables.pop(triplets_sheet, None)
    names = list(tables) if sheets is None else sheets
    for name in [*names, *([triplets_sheet] if triplets_sheet and raw_triplets is None else [])]:
        if name not in tables:
            logging.warning(f"Sheet '{name}' not found in {input_path}, skipping")
        elif "ID" not in tables[name]:
            logging.warning(f"Sheet '{name}' has no ID column, skipping")
    tableviews = {name: tables[name].set_index("ID") for name in names if name in tables and "ID" in tables[name]}
    data = tableviews_to_triplets(tableviews, multivalue=multivalue)
    if raw_triplets is not None:
        if missing := [column for column in ("ID", "KEY", "VALUE") if column not in raw_triplets]:
            raise ValueError(f"Sheet '{triplets_sheet}' of raw triplets has no column {', '.join(missing)}")
        data = pandas.concat([data, raw_triplets[["ID", "KEY", "VALUE"]]], ignore_index=True)
    data = data.drop_duplicates(["ID", "KEY", "VALUE"])   # an object that is in several files
    if data.empty:
        raise ValueError(f"no Excel or CSV tables with data in {input_path}")

    data = _selected_types(data, include_objects, exclude_objects, input_path)

    from triplets._version import get_versions
    version = get_versions()['version']
    tool_version = f"triplets-{version}"
    # Old header (md:FullModel) uses Model.applicationSoftware
    data.set_value_at_key("Model.applicationSoftware", tool_version)
    # New header (dcat:Dataset) uses applicationSoftware (eumd namespace)
    data.set_value_at_key("applicationSoftware", tool_version)

    if "INSTANCE_ID" not in data.columns or data["INSTANCE_ID"].isna().all():
        data["INSTANCE_ID"] = str(uuid4())

    if zip_output is None:
        zip_output = True

    if export_type is None:
        export_type = "xml_per_instance_zip_per_all" if zip_output else "xml_per_instance"

    os.makedirs(output_path, exist_ok=True)

    # Export to CIM XML
    return export_to_cimxml(
        data,
        rdf_map=rdf_map,
        export_type=export_type,
        export_base_path=output_path,
    )


def _selected_types(data, include_objects, exclude_objects, source):
    """The objects of the included types without those of the excluded types; ValueError when none is left."""
    if include_objects:
        data = filter_triplets_by_type(data, include_objects)
    data = data[~data["ID"].isin(filter_triplets_by_type(data, exclude_objects)["ID"])]
    if not (data["KEY"] == "Type").any():
        raise ValueError(f"no object with a Type to write from {source}")
    return data


def _files(path):
    """[(name, open file factory)] of a file, or of every file in a directory or ZIP archive,
    without the hidden companions Excel (``~$book.xlsx``) and macOS (``._book.xlsx``) leave there."""
    if os.path.isdir(path):
        found = [(name, partial(open, os.path.join(path, name), "rb")) for name in sorted(os.listdir(path))]
    elif path.lower().endswith(".zip"):
        archive = zipfile.ZipFile(path)
        found = [(name, partial(archive.open, name)) for name in archive.namelist()]
    else:
        found = [(path, partial(open, path, "rb"))]
    return [(name, opened) for name, opened in found if not os.path.basename(name).startswith(("~$", "._"))]


def _read_tables(path, suffixes):
    """{sheet name or CSV base name: table} of a file, a directory or a ZIP of files with one of *suffixes*."""
    tables = {}
    for name, opened in _files(path):
        if not name.lower().endswith(suffixes):
            continue
        with opened() as source:
            found = ({os.path.basename(name)[:-4]: pandas.read_csv(source, dtype=str, **TEXT_CELLS)}
                     if name.lower().endswith(".csv")
                     else pandas.read_excel(BytesIO(source.read()), sheet_name=None, dtype=str, **TEXT_CELLS))
        for table_name, table in found.items():
            tables.setdefault(table_name, []).append(table)
    return {name: pandas.concat(parts, ignore_index=True) for name, parts in tables.items()}


def detect_conversion_direction(input_path):
    """
    Auto-detect the conversion direction from the file extensions of the input.

    Parameters
    ----------
    input_path : str
        Path to a file, a directory or a ZIP archive

    Returns
    -------
    str
        Either 'to-spreadsheet' or 'to-cim'

    Raises
    ------
    ValueError
        If conversion direction cannot be determined from file extensions

    Notes
    -----
    A .xml/.rdf/.owl file is 'to-spreadsheet', an Excel or CSV file 'to-cim'; so is a
    directory or ZIP archive that holds one. RDF/XML comes first when it holds both.

    Examples
    --------
    >>> detect_conversion_direction('model.xml')
    'to-spreadsheet'
    >>> detect_conversion_direction('data.xlsx')
    'to-cim'
    """

    names = [name.lower() for name, _ in _files(input_path)]
    for direction, suffixes in (("to-spreadsheet", RDF_XML_SUFFIXES), ("to-cim", SUFFIXES[None]),
                                ("to-spreadsheet", (".zip",))):   # a ZIP archive of ZIP archives
        if any(name.endswith(suffixes) for name in names):
            return direction
    raise ValueError("Cannot auto-detect conversion direction. "
                     "Please specify --direction (to-spreadsheet or to-cim)")


def main():
    """
    CLI entry point for cim-spreadsheet tool.

    Parses command-line arguments and executes the appropriate conversion
    (CIM-to-spreadsheet or spreadsheet-to-CIM) with auto-detection of
    conversion direction.

    Command-Line Usage
    ------------------
    Basic conversion (auto-detect direction)::

        cim-spreadsheet -i input_file -o output_file

    Explicit direction::

        cim-spreadsheet -i model.xml -o output.xlsx -d to-spreadsheet
        cim-spreadsheet -i data.xlsx -o output/ -d to-cim

    Format specification::

        cim-spreadsheet -i model.xml -o output.zip -f csv
        cim-spreadsheet -i data.zip -o output/ -f csv

    Advanced options::

        cim-spreadsheet -i model.xml -o output.xlsx --no-multivalue  # disable multivalue mode
        cim-spreadsheet -i data.xlsx -o output/ --sheets Sheet1 Sheet2
        cim-spreadsheet -i data.xlsx -o output/ --triplets-sheet RawData
        cim-spreadsheet -i model.xml -o output.xlsx -z  # force ZIP
        cim-spreadsheet -i model.xml -o output.xlsx -ex Terminal,ConnectivityNode
        cim-spreadsheet -i model.xml -o output.xlsx --keep-metadata

    Exit Codes
    ----------
    0 : Successful conversion
    1 : Error during conversion (see stderr for details)

    See Also
    --------
    cim_to_spreadsheet : Function for CIM to spreadsheet conversion
    spreadsheet_to_cim : Function for spreadsheet to CIM conversion
    detect_conversion_direction : Auto-detection logic
    """
    parser = argparse.ArgumentParser(
        description="Convert between CIM XML and Spreadsheet (Excel/CSV) formats. "
                    "Conversion direction is auto-detected from file extensions."
    )

    # Common arguments
    parser.add_argument("--input", "-i", required=True, help="Input file or directory")
    parser.add_argument("--output", "-o", required=True, help="Output file or directory")
    parser.add_argument("--direction", "-d", choices=["to-spreadsheet", "to-cim"], help="Conversion direction (auto-detected if not specified)")
    parser.add_argument("--format", "-f", choices=["excel", "csv"], help="Spreadsheet format (auto-detected if not specified)")
    parser.add_argument("--no-multivalue", action="store_false", dest="multivalue", help="Disable multivalue mode (keep duplicate (ID, KEY) pairs as separate rows/triplets instead of aggregating into lists)")
    parser.set_defaults(multivalue=True)
    parser.add_argument("--zip", "-z", action="store_true", dest="zip_output", help="Zip output")
    parser.add_argument("--no-zip", action="store_false", dest="zip_output", help="Do not zip output")
    parser.set_defaults(zip_output=None)
    add_common_arguments(parser, "the output")

    # Spreadsheet to CIM specific arguments
    parser.add_argument("--rdf-map", "-r", type=schema_path, help="Path to RDF map JSON or name of a bundled one, such as ENTSOE_CGMES_3.0.0_552_ED1 (for to-cim conversion)")
    parser.add_argument("--export-type", "-e", choices=["xml_per_instance", "xml_per_instance_zip_per_all", "xml_per_instance_zip_per_xml"], help="How to package CIM XML export (for to-cim conversion)")
    parser.add_argument("--sheets", "-s", nargs='+', help="Specific sheet/file names to convert (Excel sheet names or CSV base filenames)")
    parser.add_argument("--triplets-sheet", "-t", help="Sheet/file name containing raw triplets (ID, KEY, VALUE) to include (Excel sheet name or CSV base filename)")

    args = parser.parse_args()

    logging.basicConfig(level=logging.WARNING)

    try:
        direction = args.direction or detect_conversion_direction(args.input)
        if direction == "to-spreadsheet":
            cim_to_spreadsheet(
                args.input,
                args.output,
                format=args.format,
                zip_output=args.zip_output,
                multivalue=args.multivalue,
                exclude_objects=excluded_types(args),
                include_objects=args.include
            )
            print(f"Converted {args.input} → {args.output}")

        elif direction == "to-cim":
            spreadsheet_to_cim(
                args.input,
                args.output,
                format=args.format,
                rdf_map=args.rdf_map,
                export_type=args.export_type,
                multivalue=args.multivalue,
                zip_output=args.zip_output,
                sheets=args.sheets,
                triplets_sheet=args.triplets_sheet,
                exclude_objects=excluded_types(args),
                include_objects=args.include
            )
            print(f"Converted {args.input} → {args.output}")

    except Exception as e:
        # an input that cannot be read needs the message only
        logging.log(logging.DEBUG if isinstance(e, (ValueError, OSError, zipfile.BadZipFile)) else logging.ERROR,
                    "Error during conversion", exc_info=True)
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

if __name__ == "__main__":
    main()
