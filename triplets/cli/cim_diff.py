"""
CIM Diff Tool
=============

Command-line tool for comparing CIM XML (Common Information Model) files and
displaying differences in unified diff format.

This tool compares CIM files at the semantic level (object-by-object based on
ID, KEY, VALUE triplets) rather than as plain XML text. This makes it much more
useful for identifying actual data changes while ignoring irrelevant formatting
or ordering differences.

Installation
------------
Install the triplets package::

    pip install triplets

Or install from source::

    git clone https://github.com/Haigutus/triplets.git
    cd triplets
    pip install -e .

Using uv (recommended)::

    uv pip install -e .

Usage
-----
After installation, the tool can be invoked in three ways:

1. **As a command-line tool** (recommended)::

    cim-diff original.xml modified.xml

2. **As a Python module**::

    python -m triplets.cli.cim_diff original.xml modified.xml

3. **Programmatically** in Python code::

    from triplets import parse
    from triplets.tools import print_triplets_diff

    # Load both files
    original = parse(['original.xml'])
    modified = parse(['modified.xml'])

    # Print diff
    print_triplets_diff(original, modified, exclude_objects=['NamespaceMap'], include_objects=['ACLineSegment', 'Terminal'])

Features
--------
- Semantic comparison at triplet level (ID, KEY, VALUE)
- Unified diff format output for easy reading
- Support for ZIP archives (single or nested)
- Parser metadata (NamespaceMap, Distribution) left out unless ``--keep-metadata``
- Only some object types with ``--include``, more left out with ``-ex``
- Unchanged values shown for orientation with ``--context KEY``
- Counts per type only with ``--stat``
- CIM difference models of the changes with ``--output``
- Exit code 0 when equal, 1 when different, 2 on error (as ``diff``)
- Handles large CIM files efficiently

Examples
--------
Basic diff between two CIM files::

    $ cim-diff original.xml modified.xml

Also leave out some model classes::

    $ cim-diff original.xml modified.xml -ex Terminal -ex ConnectivityNode
    $ cim-diff original.xml modified.xml -ex Terminal,ConnectivityNode

Diff everything, parser metadata included::

    $ cim-diff original.xml modified.xml --keep-metadata

Only line segments, with their names, or only the counts::

    $ cim-diff original.xml modified.xml --include ACLineSegment --context IdentifiedObject.name
    $ cim-diff original.xml modified.xml --stat

Diff between ZIP archives::

    $ cim-diff original.zip modified.zip

Also write the changes as a CIM difference model, or those of all models to one ZIP archive::

    $ cim-diff original.xml modified.xml --output diff.xml --rdf-map ENTSOE_CGMES_3.0.0_552_ED1
    $ cim-diff original.zip modified.zip --output diff.zip --rdf-map ENTSOE_CGMES_3.0.0_552_ED1

Output Format
-------------
Counts of removed, added and changed objects per type, then one hunk per
object (sorted by type and ID), keys sorted, ``-`` before ``+``::

    --- original.xml
    +++ modified.xml

    @@ -1,0 +1,0 @@ Removed:
      Terminal 1

    @@ -1,0 +1,0 @@ Added:

    @@ -1,0 +1,0 @@ Changed:
      ACLineSegment 1

    @@ -1,2 +1,2 @@ ACLineSegment c77668c9-6993-4391-8c03-29fc802ad605
    -ACLineSegment.r -> 9.6
    +ACLineSegment.r -> 9.99
     IdentifiedObject.name -> CL15

``-`` lines are only in the original, ``+`` lines only in the modified file,
`` `` lines are unchanged values asked for with ``--context``.

With ``--output`` the changes are also written as CIM difference models (``dm:DifferenceModel``, for a ``dcat:Dataset``
header ``dcatcim:DifferenceSet``). When both inputs have one model, the difference model is between these two. With more
models, each one is compared with the model that its header refers to: the same profile, and the same header ID or the one
that it supersedes. A model without its old version is left out, with a warning. So is a class or KEY that the schema does
not have. A model that is only in the original is left out: a difference model cannot say that a model is removed.

Default Exclusions
------------------
By default, the following object types are excluded from comparison as they
typically contain auto-generated metadata that changes between exports:

- NamespaceMap : XML namespace mappings (contains UUIDs)
- Distribution : File distribution metadata

Use ``--keep-metadata`` to include these in the comparison.

See Also
--------
cim-spreadsheet : Tool for converting between CIM XML and spreadsheet formats
triplets.tools.print_triplets_diff : Core diff function
triplets.cgmes_tools.generate_difference_model : Makes the difference models
"""

import argparse
import logging
import sys
from pathlib import Path

from .._header import get_graph_relations, without_graph_ids, without_metadata
from ..cgmes_tools import generate_difference_model
from ..export import export_to_cimxml
from ..iri import load_rdf_map
from ..parser import parse
from ..tools import print_triplets_diff
from . import add_common_arguments, excluded_types, names, schema_path

logger = logging.getLogger(__name__)


def write_difference_models(original_data, changed_data, path, rdf_map):
    """Write the CIM difference models between two versions to *path*.

    Parameters
    ----------
    original_data, changed_data : pandas.DataFrame
        Triplets of the two versions. When each has one model, these two are compared, else each model with the one that
        its header refers to (:func:`triplets.cgmes_tools.generate_difference_model`).
    path : str
        A ``.zip`` archive with one XML file for each difference model, any other name is the XML file of the only one.
    rdf_map : dict
        Export schema.

    Returns
    -------
    bool
        False when there is no difference model. Then no file is written.

    Raises
    ------
    ValueError
        If there are several difference models and *path* is not a ``.zip`` archive, or if the schema does not have the
        class of a header.
    """
    if original_data["INSTANCE_ID"].nunique() == changed_data["INSTANCE_ID"].nunique() == 1:
        changed_data = changed_data.assign(INSTANCE_ID=original_data["INSTANCE_ID"].iloc[0])
    difference = generate_difference_model(original_data, changed_data)
    if difference.empty:
        return False
    export_type = "xml_per_instance_zip_per_all" if path.lower().endswith(".zip") else "xml_per_instance"
    files = export_to_cimxml(difference, rdf_map=rdf_map, export_type=export_type, export_to_memory=True, nested_graphs=True)
    if len(files) > 1:
        raise ValueError(f"{len(files)} difference models do not fit in one XML file: give --output a .zip name")

    # the export leaves out what the schema does not have
    written = parse(files)
    if len(get_graph_relations(written)) < len(get_graph_relations(difference)):
        raise ValueError("the schema does not have the class of the difference model header")
    left_out = without_metadata(without_graph_ids(difference)).remove_triplets_from_triplets(without_graph_ids(written))
    left_out = left_out.drop_duplicates(["ID", "KEY", "VALUE"])
    if not left_out.empty:
        logger.warning("%d triplets are not in %s, the schema does not have their class, KEY or enumeration value: %s",
                       len(left_out), path, ", ".join(sorted(set(left_out["KEY"]))))
    Path(path).write_bytes(files[0].getvalue())
    return True


def main():
    """
    CLI entry point for cim-diff tool.

    Parses command-line arguments and executes comparison of two CIM XML files,
    displaying differences in unified diff format.

    Command-Line Usage
    ------------------
    Basic usage::

        cim-diff original.xml modified.xml

    Also leave out some classes::

        cim-diff original.xml modified.xml -ex Terminal -ex ACLineSegment

    Without exclusions::

        cim-diff original.xml modified.xml --keep-metadata

    Also write a CIM difference model::

        cim-diff original.xml modified.xml -o diff.xml -r ENTSOE_CGMES_3.0.0_552_ED1

    Parameters
    ----------
    original_file : str (positional)
        Path to original CIM XML file or ZIP archive
    changed_file : str (positional)
        Path to modified CIM XML file or ZIP archive
    -ex, --exclude_objects : str, repeatable
        Object type name (without namespace/prefix) left out of the diff;
        repeat or comma-separate for more.
    --include : str, repeatable
        Only these object types; repeat or comma-separate for more.
    --keep-metadata : flag
        Also diff NamespaceMap and Distribution, left out by default.
    --context : str, repeatable
        Keys whose unchanged values are shown in each changed object.
    --stat : flag
        Only the Removed / Added / Changed counts per type.
    -o, --output : str
        Also write the changes as a CIM difference model to this XML file, or to a ``.zip`` archive when there are more.
        Not with ``--include``, ``-ex`` and ``--keep-metadata``: a difference model has every change.
    -r, --rdf-map : str
        Export schema for ``--output``: path of a JSON file or name of a bundled one.

    Exit Codes
    ----------
    0 : No differences
    1 : Differences (shown on stdout)
    2 : Error (bad arguments, unreadable file, no difference model to write)

    Notes
    -----
    The diff is performed on the semantic triplet level (ID, KEY, VALUE),
    not on raw XML text. This means:

    - XML formatting differences are ignored
    - Element ordering differences are ignored
    - Only actual data value changes are shown
    - Object type filtering happens before comparison

    See Also
    --------
    triplets.parser.parse : Loads CIM XML into triplet format
    triplets.tools.print_triplets_diff : Prints differences between triplet DataFrames
    """
    parser = argparse.ArgumentParser(
        description="""Create diff in Unified format for XML RDF CIM files.
        Diff is per object (ID KEY VALUE) not per XML line in file.
        The input can be xml, zip(xml), zip(zip(xml))""",
        epilog="""Copyright (c) Kristjan Vilgo 2026; Licence: MIT"""
    )
    parser.add_argument('original_file', type=str, help='Original file path')
    parser.add_argument('changed_file', type=str, help='Changed file path')
    add_common_arguments(parser, "the diff")
    parser.add_argument('--context', action='extend', type=names, default=[], metavar='KEY',
                        help='Also show the unchanged values of these keys in each changed object, '
                             'e.g. --context IdentifiedObject.name. Repeat or comma-separate for more')
    parser.add_argument('--stat', action='store_true', help='Only the removed / added / changed counts per type')
    parser.add_argument('-o', '--output', metavar='FILE',
                        help='Also write the changes as a CIM difference model to this XML file, or those of several '
                             'models to a .zip archive. Needs --rdf-map')
    parser.add_argument('-r', '--rdf-map', type=schema_path, metavar='SCHEMA',
                        help='Export schema for --output: path of a JSON file or name of a bundled one, '
                             'such as ENTSOE_CGMES_3.0.0_552_ED1')

    args = parser.parse_args()
    if args.output and not args.rdf_map:
        parser.error("--output needs --rdf-map")
    if args.output and (args.include or args.exclude_objects or args.keep_metadata):
        parser.error("--include, -ex and --keep-metadata do not go with --output: a difference model has every change")
    logging.basicConfig(level=logging.WARNING)

    try:
        original_data = without_graph_ids(parse([args.original_file]))
        changed_data = without_graph_ids(parse([args.changed_file]))
        rdf_map = load_rdf_map(args.rdf_map)
    except Exception as error:
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(2)
    for path, data in ((args.original_file, original_data), (args.changed_file, changed_data)):
        if len(data) == 0:   # a missing or non-RDF input parses empty (with a warning)
            print(f"Error: no RDF/XML data in {path}", file=sys.stderr)
            sys.exit(2)

    # Distribution is left out via excluded_types, so --keep-metadata can show it
    differences = print_triplets_diff(original_data, changed_data, file_id_object=None,
                                      exclude_objects=excluded_types(args), include_objects=args.include,
                                      context_keys=args.context, stat=args.stat)
    if args.output:
        try:
            if write_difference_models(original_data, changed_data, args.output, rdf_map):
                differences = True             # also when the changes of several models cancel out in the report
            elif differences:
                raise ValueError("no difference model: only header values differ, a file has no full model header, or no "
                                 "changed model is a version of an original one (the same profile, and the same header ID "
                                 "or the one that it supersedes)")
        except Exception as error:
            print(f"Error: {error}", file=sys.stderr)
            sys.exit(2)
    sys.exit(1 if differences else 0)

if __name__ == "__main__":
    main()
