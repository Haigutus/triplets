# -------------------------------------------------------------------------------
# Name:        pandas_engine
# Purpose:     Pandas-based query, filter, diff, transform and mutate tools
#              for triplet (ID, KEY, VALUE, INSTANCE_ID) DataFrames.
#
# Author:      kristjan.vilgo
#
# Copyright:   (c) kristjan.vilgo 2018
# Licence:     MIT
# -------------------------------------------------------------------------------

import logging

import numpy
import pandas

from ._diff_report import print_diff
from ._shared import any_pattern, as_list, types_containing, warn_not_in_data

logger = logging.getLogger(__name__)


def _id_in(data, ids):
    """Which rows of *data* have an ID of the column *ids*; a null ID matches nothing. The IDs go in as
    Python strings: Arrow does not look up a column of another type, such as a dictionary."""
    return data["ID"].isin(ids.dropna().to_numpy(dtype=object))


def _in_triplets(data, triplets, columns):
    """Which rows of *data* have the values of a row of *triplets* in *columns*; a null matches a null."""
    rows = data[columns].reset_index(drop=True)
    if "ID" in columns and triplets["ID"].notna().all():     # most rows have another ID: no join for them
        rows = rows[_id_in(rows, triplets["ID"])]
    found = numpy.zeros(len(data), dtype=bool)
    found[rows.reset_index(names="_row").merge(triplets[columns].drop_duplicates(), on=columns)["_row"]] = True
    return found


def get_namespace_map(data: pandas.DataFrame):
    """
    Extract namespace prefix-to-URI mapping and optional xml:base from a triplet dataset.

    This function searches for a `NamespaceMap` object (identified by ``KEY='Type'`` and ``VALUE='NamespaceMap'``)
    within the dataset. It then collects all key-value pairs under that instance where:
    - ``KEY`` is the namespace prefix (e.g., "cim", "rdf")
    - ``VALUE`` is the full URI (e.g., "http://iec.ch/TC57/2013/CIM-schema-cim16#")

    Special keys:
    - ``xml_base``: Extracted separately if present (used as base URI in RDF).
    - ``Type``: Automatically excluded.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset with columns ['INSTANCE_ID', 'ID', 'KEY', 'VALUE'].

    Returns
    -------
    namespace_map : dict
        Mapping of namespace prefixes to URIs (e.g., ``{"cim": "...", "rdf": "..."}``).
        **Empty dict** if no `NamespaceMap` is found.
    xml_base : str
        Value of ``xml_base`` if defined within the `NamespaceMap`; otherwise ``empty str``.

    Examples
    --------
    >>> ns_map, base = get_namespace_map(triplet_data)
    >>> print(ns_map)
    {'cim': 'http://iec.ch/TC57/2013/CIM-schema-cim16#', 'rdf': 'http://www.w3.org/1999/02/22-rdf-syntax-ns#'}
    >>> print(base)
    'http://example.com/base/'

    >>> ns_map, base = get_namespace_map(empty_data)
    >>> print(ns_map, base)
    {} ""

    Notes
    -----
    - Without a `NamespaceMap` object the result is ``({}, "")``.
    - With several `NamespaceMap` objects their prefixes go into one map; the last row of a prefix wins.
    """
    owners = data.loc[(data["KEY"] == "Type") & (data["VALUE"] == "NamespaceMap"), "ID"]
    if owners.empty:
        return {}, ""

    rows = data.loc[_id_in(data, owners)]
    namespace_map = dict(zip(rows["KEY"], rows["VALUE"]))
    namespace_map.pop("Type", None)
    xml_base = namespace_map.pop("xml_base", "")
    return namespace_map, xml_base


def _numeric_columns(data_view):
    """Convert columns that contain only numbers to numeric dtypes."""
    for column in data_view.columns:
        try:
            data_view[column] = pandas.to_numeric(data_view[column], errors="raise")
        except (ValueError, TypeError):
            pass
    return data_view


def _tableview(rows, data, string_to_number, multivalue, label, index=("ID",)):
    """Shared pivot core for the three tableview functions.

    rows: triplet rows whose *index* columns select the objects; data: full dataset
    providing all triplets of the selected objects. One row per *index* value:
    ``("ID",)`` merges an object's rows from every instance, ``("ID", "INSTANCE_ID")``
    keeps one row per instance.
    """
    if rows.empty:
        logger.warning(f'No data available for {label}')
        return None

    index = list(index)
    selected = rows[index].drop_duplicates()
    # the selected IDs' rows first: the merge then runs on them, not on the whole frame
    object_data = pandas.merge(selected, data[_id_in(data, selected["ID"])], on=index)

    cell = [*index, "KEY"]
    first = ~object_data.duplicated(cell)
    if multivalue:      # only a repeated KEY becomes a list
        repeated = object_data.duplicated(cell, keep=False)
        lists = object_data[repeated].groupby(cell, sort=False, dropna=False, observed=True)["VALUE"].agg(lambda values: values.tolist())
        object_data = object_data.astype({"VALUE": object})
        object_data.loc[repeated & first, "VALUE"] = pandas.Series(lists.to_list(), index=object_data.index[repeated & first], dtype=object)
    data_view = object_data[first].pivot(index=index, columns="KEY", values="VALUE")

    return _numeric_columns(data_view) if string_to_number else data_view


def type_tableview(data, type_name, string_to_number=True, type_key="Type", multivalue=False, *, sort=True):
    """Create a table view of all objects of a specified type.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing RDF data.
    type_name : str or sequence of str
        Type(s) to select (e.g. ``"ACLineSegment"`` or ``("FullModel", "Dataset")``).
        A plain string is treated as a one-item list.
    string_to_number : bool, optional
        If True, convert columns containing numbers to numeric types (default is True).
    type_key : str, optional
        Key used to identify object types in the dataset (default is 'Type').
    multivalue : bool, optional
        If True, aggregate duplicate (ID, KEY) pairs into lists (default is False).

    sort : bool, default True
        Keyword only. Rows sorted by ID. The pandas pivot always sorts, so False changes nothing here.

    Returns
    -------
    pandas.DataFrame or None
        Pivoted DataFrame with IDs as index and keys as columns, or None if no data is found.

    Examples
    --------
    >>> table = data.type_tableview("ACLineSegment", multivalue=True)
    >>> headers = data.type_tableview(("FullModel", "Dataset"), string_to_number=False)
    """
    types = as_list(type_name)
    rows = data[(data["KEY"] == type_key) & (data["VALUE"].isin(types))]
    return _tableview(rows, data, string_to_number, multivalue, "/".join(types))


def key_tableview(data, key, string_to_number=True, multivalue=False, *, sort=True):
    """Create a table view of all objects with a specified key.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing RDF data.
    key : str
        The key to filter objects by (e.g., 'GeneratingUnit.maxOperatingP').
    string_to_number : bool, optional
        If True, convert columns containing numbers to numeric types (default is True).
    multivalue : bool, optional
        If True, aggregate duplicate (ID, KEY) pairs into lists (default is False).

    sort : bool, default True
        Keyword only. Rows sorted by ID. The pandas pivot always sorts, so False changes nothing here.

    Returns
    -------
    pandas.DataFrame or None
        Pivoted DataFrame with IDs as index and keys as columns, or None if no data is found.

    Examples
    --------
    >>> table = data.key_tableview("GeneratingUnit.maxOperatingP")
    """
    rows = data[data["KEY"] == key]
    return _tableview(rows, data, string_to_number, multivalue, key)


def id_tableview(data, id, string_to_number=True, multivalue=False, *, sort=True):
    """Create a tabular view of a CGMES triplet dataset filtered by ID-s.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing CGMES data.
    id : str or list or pandas.DataFrame
        ID(s) to filter by (single ID, list of IDs, or DataFrame with an ID column).
    string_to_number : bool, optional
        If True, convert columns containing numbers to numeric types (default is True).
    multivalue : bool, optional
        If True, aggregate duplicate (ID, KEY) pairs into lists (default is False).

    sort : bool, default True
        Keyword only. Rows sorted by ID. The pandas pivot always sorts, so False changes nothing here.

    Returns
    -------
    pandas.DataFrame or None
        Pivoted DataFrame with IDs as index and KEYs as columns.

    Examples
    --------
    >>> table = id_tableview(data, 'UUID')
    >>> table = id_tableview(data, ['UUID_1', 'UUID_2'])
    >>> table = id_tableview(data, pandas.DataFrame({"ID": ['UUID_1', 'UUID_2']}))
    """
    ids = as_list(id, "ID")
    return _tableview(data[data["ID"].isin(ids)], data, string_to_number, multivalue, ids)


def references_to_simple(data, reference, columns=["Type"]):
    """Create a simplified table view of objects referencing a specified object.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing RDF data.
    reference : str
        ID of the object to find references to.
    columns : list, optional
        Columns to include in the output table (default is ['Type']).

    Returns
    -------
    pandas.DataFrame
        Pivoted DataFrame with IDs of referencing objects and specified columns.

    Notes
    -----
    - A categorical ID column (``parse(categorical_columns=[..., "ID"])``) is not supported on pandas:
      ``pivot`` raises ``ArrowInvalid``. Use polars, or keep ID a text column (the default).

    Examples
    --------
    >>> table = data.references_to_simple("99722373_VL_TN1")
    """
    reference_data = references_to(data, reference, levels=1).drop_duplicates(["ID_FROM", "KEY"])

    # Convert form triplets to a table view with columns - ID, Type by default
    data_view = reference_data.pivot(index="ID_FROM", columns="KEY", values="VALUE")

    return data_view[[column for column in columns if column in data_view.columns]]


def references_to(data, reference, levels=1):
    """Retrieve all objects pointing to a specified reference object.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing RDF data.
    reference : str
        ID of the reference object.
    levels : int, optional
        Maximum number of reference levels to traverse (default is 1).

    Returns
    -------
    pandas.DataFrame
        The reference object's triplets at level 0, then the triplets of each referring
        object with ``level``, ``ID_FROM`` (the referring object) and ``ID_TO`` (the
        object it refers to), once per reference.

    Notes
    -----
    - Each reference (``ID_FROM`` → ``ID_TO``) is followed once, at the lowest level it
      is reached, and the walk stops when a level adds nothing new: the result is
      bounded by the data for any ``levels``, also on reference cycles.
    - The referrers of an ID without triplets of its own are still found.
    - TODO: Add the key on which the connection was made.

    Examples
    --------
    >>> refs = data.references_to("99722373_VL_TN1", levels=2)
    """
    # TODO - add the key on which connection was made
    objects_list = [data[data["ID"] == reference].assign(level=0)]
    reached = frontier = {reference}

    for level in range(1, levels + 1):
        references = (data.loc[data["VALUE"].isin(frontier), ["VALUE", "ID"]].drop_duplicates()
                      .set_axis(["ID_TO", "ID_FROM"], axis=1))
        referring_objects = references.merge(data, left_on="ID_FROM", right_on="ID").assign(level=level)
        if referring_objects.empty:
            break
        objects_list.append(referring_objects)
        # an object already reached had its referrers collected then: each reference is followed once
        frontier = set(references["ID_FROM"]) - reached
        reached = reached | frontier

    return pandas.concat(objects_list).reindex(columns=[*data.columns, "level", "ID_TO", "ID_FROM"])


def references_from_simple(data, reference, columns=["Type"]):
    """Create a simplified table view of objects a specified object refers to.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing RDF data.
    reference : str
        ID of the object to find references from.
    columns : list, optional
        Columns to include in the output table (default is ['Type']).

    Returns
    -------
    pandas.DataFrame
        Pivoted DataFrame with IDs of referenced objects and specified columns.

    Examples
    --------
    >>> table = data.references_from_simple("99722373_VL_TN1")
    """
    reference_data = references_from(data, reference, levels=1).drop_duplicates(["ID_TO", "KEY"])

    # Convert form triplets to a table view with columns - ID, Type by default
    data_view = reference_data.pivot(index="ID_TO", columns="KEY", values="VALUE")

    return data_view[[column for column in columns if column in data_view.columns]]


def references_from(data, reference, levels=1):
    """Retrieve all objects a specified object points to.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing RDF data.
    reference : str
        ID of the reference object.
    levels : int, optional
        Maximum number of reference levels to traverse (default is 1).

    Returns
    -------
    pandas.DataFrame
        The reference object's triplets at level 0, then the triplets of each referenced
        object with ``level``, ``ID_FROM`` (the referring object) and ``ID_TO`` (the
        referenced object), once per reference.

    Notes
    -----
    - Each reference (``ID_FROM`` → ``ID_TO``) is followed once, at the lowest level it
      is reached, and the walk stops when a level adds nothing new: the result is
      bounded by the data for any ``levels``, also on reference cycles.
    - TODO: Add the key on which the connection was made.

    Examples
    --------
    >>> refs = data.references_from("99722373_VL_TN1", levels=2)
    """
    # TODO - add the key on which connection was made
    objects_list = [data[data["ID"] == reference].assign(level=0)]
    reached = frontier = {reference}

    for level in range(1, levels + 1):
        references = (data.loc[data["ID"].isin(frontier), ["ID", "VALUE"]].drop_duplicates()
                      .set_axis(["ID_FROM", "ID_TO"], axis=1))
        referenced_objects = references.merge(data, left_on="ID_TO", right_on="ID").assign(level=level)
        if referenced_objects.empty:
            break
        objects_list.append(referenced_objects)
        # an object already reached had its references followed then: each reference is followed once
        frontier = set(referenced_objects["ID"]) - reached
        reached = reached | frontier

    return pandas.concat(objects_list).reindex(columns=[*data.columns, "level", "ID_FROM", "ID_TO"])


def references_all(data):
    """Find all unique references (links) in the dataset.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing RDF data.

    Returns
    -------
    pandas.DataFrame
        DataFrame with columns ['ID_FROM', 'KEY', 'ID_TO'] representing all references.

    Notes
    -----
    - Does not consider INSTANCE_ID in reference matching.

    Examples
    --------
    >>> refs = data.references_all()
    """
    return data[["ID", "KEY", "VALUE"]].drop_duplicates().merge(data[["ID"]].drop_duplicates(), left_on="VALUE", right_on="ID", suffixes=("_FROM", "_TO"))[["ID_FROM", "KEY", "ID_TO"]]


def references_simple(data, reference, columns=None, levels=1):
    """Create a simplified table view of all references to and from a specified object.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing RDF data.
    reference : str
        ID of the object to find references for.
    columns : list, optional
        Columns to include in the output table (default is ['Type', 'IdentifiedObject.name'] if available).
    levels : int, optional
        Number of reference levels to traverse (default is 1).

    Returns
    -------
    pandas.DataFrame
        Pivoted DataFrame with IDs, specified columns, and reference levels.

    Examples
    --------
    >>> table = data.references_simple("99722373_VL_TN1", columns=["Type"])
    """
    reference_data = references(data, reference, levels=levels).drop_duplicates(["ID", "KEY"])

    # Convert form triplets to a table view with columns - ID, Type by default
    data_view = reference_data.pivot(index="ID", columns="KEY", values="VALUE")

    columns = [column for column in columns or ("Type", "IdentifiedObject.name") if column in data_view.columns]
    return data_view[columns].merge(reference_data[["ID", "level", "ID_FROM", "ID_TO"]], on="ID", how="left").drop_duplicates("ID").sort_values("level")


def references(data, ID, levels=1):
    """Retrieve all references (to and from) a specified object.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing RDF data.
    ID : str
        ID of the object to find references for.
    levels : int, optional
        Number of reference levels to traverse (default is 1).

    Returns
    -------
    pandas.DataFrame
        DataFrame containing triplets of all references to and from the object.

    Examples
    --------
    >>> refs = data.references("99722373_VL_TN1", levels=2)
    """
    FROM = references_from(data, ID, levels)
    TO = references_to(data, ID, levels)
    return pandas.concat([FROM, TO]).drop_duplicates(["ID", "KEY", "VALUE", "INSTANCE_ID"])


def types_dict(data, contains=None, case_insensitive=True):
    """Return a dictionary of object types and their occurrence counts.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing RDF data.
    contains : str, optional
        If given, keep only types whose name contains this substring.
    case_insensitive : bool, default True
        If True, the ``contains`` match ignores letter case.

    Returns
    -------
    dict
        Dictionary with object types as keys and their counts as values: most objects
        first, ties by type name.

    Examples
    --------
    >>> types = data.types_dict()
    >>> print(types)
    {'ACLineSegment': 10, 'PowerTransformer': 5, ...}
    >>> data.types_dict(contains="Settlement")
    {'MarketEvaluationPoint': 3, ...}
    """
    # Count distinct objects per type, not Type-declaration rows: an object
    # re-declared across instances (EQ/SSH/TP/SV) must count once. Matches the
    # polars (n_unique) and duckdb (COUNT DISTINCT) engines.
    type_rows = data[data.KEY == "Type"].drop_duplicates(subset=["ID", "VALUE"])
    # most objects first, ties by type name: the same order on every run and engine
    counts = type_rows["VALUE"].value_counts()
    types_dictionary = (counts.sort_index(key=lambda names: names.astype(str))   # by name, not category
                        .sort_values(ascending=False, kind="stable").to_dict())

    return types_containing(types_dictionary, contains, case_insensitive)


def _string_or_none(value):
    """VALUE entries are strings or null — never the string "None" or raw numbers."""
    return None if pandas.api.types.is_scalar(value) and pandas.isna(value) else str(value)


def set_value_at_key(data, key, value):
    """Set the value for all instances of a specified key.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing RDF data.
    key : str
        The key to update.
    value : str
        The new value to set for the specified key.

    Returns
    -------
    pandas.DataFrame
        *data*, changed in place.

    Notes
    -----
    - TODO: Add debug logging for key, initial value, and new value.
    - TODO: Store changes in a changes DataFrame.

    Examples
    --------
    >>> data.set_value_at_key("label", "new_label")
    """
    data.loc[data[data.KEY == key].index, "VALUE"] = _string_or_none(value)  # TODO add changes to change DataFrame
    return data


def set_value_at_key_and_id(data, key, value, id):
    """Set the value for a specific key and ID.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing RDF data.
    key : str
        The key to update.
    value : str
        The new value to set.
    id : str
        The ID of the object to update.

    Returns
    -------
    pandas.DataFrame
        *data*, changed in place.

    Examples
    --------
    >>> data.set_value_at_key_and_id("label", "new_label", "uuid1")
    """
    data.loc[data[(data.ID == id) & (data.KEY == key)].index, "VALUE"] = _string_or_none(value)
    return data


def triplets_to_tableviews(triplet_df, multivalue=False, *, string_to_number=True, sort=True):
    """Convert triplet DataFrame to dict of tableview DataFrames.

    Parameters
    ----------
    triplet_df : pandas.DataFrame
        Triplet dataset with columns [ID, KEY, VALUE, INSTANCE_ID].
    multivalue : bool, default False
        If True, aggregate duplicate (ID, KEY) pairs into lists.
    string_to_number : bool, default True
        If True, convert columns containing numbers to numeric types; False keeps
        every VALUE as its text (``1.0`` stays ``1.0``).

    sort : bool, default True
        Keyword only. Rows sorted by ID. The pandas pivot always sorts, so False changes nothing here.

    Returns
    -------
    dict
        {class_name: tableview_df}
    """
    types = (triplet_df.loc[(triplet_df["KEY"] == "Type") & triplet_df["VALUE"].notna(), ["ID", "VALUE"]]
             .drop_duplicates().rename(columns={"VALUE": "_TYPE"}))
    parts = dict(tuple(triplet_df[["ID", "KEY", "VALUE"]].merge(types, on="ID").groupby("_TYPE", observed=True)))
    return {name: _tableview(parts[name], parts[name][["ID", "KEY", "VALUE"]], string_to_number, multivalue, name)
            for name in types_dict(triplet_df) if name in parts}


def _tableviews_to_triplets(tableviews, multivalue=False):
    """Convert dict of tableview DataFrames to triplet DataFrame.

    Parameters
    ----------
    tableviews : dict
        {class_name: tableview_df}
    multivalue : bool, default False
        If True, unpack list values into separate triplets.

    Returns
    -------
    pandas.DataFrame
        Triplet DataFrame with columns [ID, KEY, VALUE] (and INSTANCE_ID when
        *tableviews* is empty).
    """
    all_triplets = []
    for class_name, df in tableviews.items():
        if 'Type' not in df.columns:
            df = df.assign(Type=class_name)
        triplet = tableview_to_triplets(df, multivalue=multivalue)
        triplet = triplet[triplet['VALUE'].notna()]
        all_triplets.append(triplet)
    if not all_triplets:
        return pandas.DataFrame(columns=['ID', 'KEY', 'VALUE', 'INSTANCE_ID'])
    return pandas.concat(all_triplets, ignore_index=True)


def get_object_data(data, object_UUID):
    """Retrieve data for a specific object by its UUID.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing RDF data.
    object_UUID : str
        UUID of the object to retrieve.

    Returns
    -------
    pandas.Series
        Series with keys as index and values for the specified object.

    Examples
    --------
    >>> obj_data = data.get_object_data("uuid1")
    """
    return data[data["ID"] == str(object_UUID)].set_index("KEY")["VALUE"]


def tableview_to_triplets(data, multivalue=False, instance_id=None):
    """Convert a table view back to a triplet format.

    Parameters
    ----------
    data : pandas.DataFrame
        Pivoted DataFrame (table view) to convert.
    multivalue : bool, optional
        If True, unpack list values into separate triplets (default is False).
    instance_id : str, optional
        If given, stamp an ``INSTANCE_ID`` column on the result (default None).

    Returns
    -------
    pandas.DataFrame
        Triplet DataFrame with columns ['ID', 'KEY', 'VALUE'] (plus 'INSTANCE_ID'
        when ``instance_id`` is given).

    Notes
    -----
    An empty tableview cell is not a triplet — those holes are dropped so this is a
    faithful inverse of the tableview build (matches the duckdb engine's
    ``WHERE VALUE IS NOT NULL``). ``INSTANCE_ID`` is not carried by a tableview;
    pass ``instance_id`` to stamp it, the same way ``update_triplets_from_tableview``
    does.
    """
    triplet_df = (data if "ID" in data.columns else data.reset_index()).melt(id_vars="ID", value_name="VALUE", var_name="KEY")

    if multivalue:
        import ast
        def _ensure_list(val):
            if isinstance(val, str) and val.startswith("[") and val.endswith("]"):
                try:
                    parsed = ast.literal_eval(val)
                    if isinstance(parsed, list):
                        return parsed
                except (ValueError, SyntaxError):
                    pass
            return val

        triplet_df["VALUE"] = triplet_df["VALUE"].apply(_ensure_list)
        triplet_df = triplet_df.explode("VALUE")

    # nullable string dtype: numbers become text, melt's NaN holes stay null
    # (plain astype(str) made them literal "nan" strings / mixed nan objects)
    triplet_df = triplet_df.astype("string")
    # an empty tableview cell is not a triplet — drop the holes
    triplet_df = triplet_df.dropna(subset=["VALUE"]).reset_index(drop=True)
    if instance_id is not None:
        triplet_df["INSTANCE_ID"] = instance_id
    return triplet_df


def update_triplets_from_triplets(data, update_data, update=True, add=True):
    """Update values and/or add new rows from another triplet dataset.

    The n-th value of a KEY in *update_data* replaces the n-th value of that KEY of the
    object in *data*, so a KEY with several values keeps each of them. Values of *data*
    that *update_data* does not reach stay; ``remove_triplets_from_triplets`` removes.

    Parameters
    ----------
    data : pandas.DataFrame
        Original triplet dataset to update.
    update_data : pandas.DataFrame
        Triplet dataset containing updates or new data. Without an INSTANCE_ID column
        it updates the object in every instance, and a value it repeats counts once: keep
        the column when the rows come from several instances.
    update : bool, optional
        If True, replace the values that exist (default is True).
    add : bool, optional
        If True, add the rows that have no value to replace (default is True).

    Returns
    -------
    pandas.DataFrame
        Updated triplet dataset.

    Examples
    --------
    >>> updated_data = data.update_triplets_from_triplets(update_data)
    """
    keys = ["ID", "KEY", "INSTANCE_ID"]
    if "INSTANCE_ID" not in update_data.columns:
        keys = ["ID", "KEY"]
        update_data = update_data.drop_duplicates([*keys, "VALUE"])
    data = data.reset_index(drop=True)
    place = [column for column in ("ID", "KEY", "INSTANCE_ID") if column in data.columns]
    old = data.loc[_id_in(data, update_data["ID"]), place]
    old = old.assign(_n=old.groupby(place, observed=True, dropna=False).cumcount(), _row=old.index)
    new = update_data.assign(_n=update_data.groupby(keys, observed=True, dropna=False).cumcount())
    changes = new.merge(old[[*keys, "_n", "_row"]], on=[*keys, "_n"], how="left")
    known = changes["_row"].notna()

    if update:
        data.iloc[changes.loc[known, "_row"].astype(int), data.columns.get_loc("VALUE")] = changes.loc[known, "VALUE"]
    if add and not known.all():
        data = pandas.concat([data, changes.loc[~known, [*keys, "VALUE"]]], ignore_index=True)
    return data


def update_triplets_from_tableview(data, tableview, update=True, add=True, instance_id=None):
    """Update or add triplets from a table view.

    Parameters
    ----------
    data : pandas.DataFrame
        Original triplet dataset to update.
    tableview : pandas.DataFrame
        Table view containing updates or new data.
    update : bool, optional
        If True, update existing ID-KEY pairs (default is True).
    add : bool, optional
        If True, add new ID-KEY pairs (default is True).
    instance_id : str, optional
        Instance ID to assign to new triplets (default is None).

    Returns
    -------
    pandas.DataFrame
        Updated triplet dataset.

    Examples
    --------
    >>> updated_data = data.update_triplets_from_tableview(table_view, instance_id="uuid1")
    """
    update_triplet = tableview_to_triplets(tableview, instance_id=instance_id)
    return update_triplets_from_triplets(data, update_triplet, update, add)


def remove_triplets_from_triplets(from_triplet, what_triplet, columns=["ID", "KEY", "VALUE"]):
    """Remove triplets from one dataset that match another.

    Parameters
    ----------
    from_triplet : pandas.DataFrame
        Original triplet dataset.
    what_triplet : pandas.DataFrame
        Triplet dataset to remove from the original.
    columns : list, optional
        Columns to match for removal (default is ['ID', 'KEY', 'VALUE']).

    Returns
    -------
    pandas.DataFrame
        Dataset with matching triplets removed.

    Examples
    --------
    >>> result = remove_triplets_from_triplets(data, to_remove)
    """
    return from_triplet[~_in_triplets(from_triplet, what_triplet, columns)]


def filter_triplets_by_triplets(data, filter_triplet):
    """Filter triplet DataFrame using IDs from another DataFrame.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing CGMES data.
    filter_triplet : pandas.DataFrame
        DataFrame containing at least the column ID to filter by.

    Returns
    -------
    pandas.DataFrame
        Filtered DataFrame with columns ['ID', 'KEY', 'VALUE', 'INSTANCE_ID'].

    Examples
    --------
    >>> filtered = filter_triplets_by_triplets(data, filter_triplet)
    """

    return data[_id_in(data, filter_triplet["ID"])]


def filter_triplets_by_type(data, type_name, type_key="Type"):
    """Filter triplet dataset by objects of a specific type.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing RDF data.
    type_name : str or list-like of str
        Object type(s) to filter by (e.g., 'ACLineSegment'); list, tuple, set, Series or array.
    type_key : str
        Key used in triplet to indicate type, by default "Type"

    Returns
    -------
    pandas.DataFrame
        Filtered triplet dataset containing only objects of the specified type(s).

    Examples
    --------
    >>> filtered = filter_triplets_by_type(data, "ACLineSegment")
    >>> filtered = filter_triplets_by_type(data, ["ACLineSegment", "Terminal"])
    """
    type_names = as_list(type_name)
    return data[_id_in(data, data.ID[(data.KEY == type_key) & data.VALUE.isin(type_names)])]


def filter_triplets(data, ID=None, KEY=None, VALUE=None, INSTANCE_ID=None, regex=False):
    """Filter triplets by any combination of columns with optional regex.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset with columns [ID, KEY, VALUE, INSTANCE_ID].
    ID, KEY, VALUE, INSTANCE_ID : str or list of str, optional
        Filter value. A list keeps rows matching any of its values. With
        regex=True the value(s) are regex patterns (re.search).
    regex : bool, default False
        If True, use regex matching (re.search). If False, exact match.

    Returns
    -------
    pandas.DataFrame
        Filtered triplet dataset.

    Examples
    --------
    >>> filter_triplets(data, KEY="Type", VALUE="ACLineSegment")
    >>> filter_triplets(data, KEY=["Type", "IdentifiedObject.name"])
    >>> filter_triplets(data, VALUE=".*Substation.*", regex=True)
    """
    for col, val in [("ID", ID), ("KEY", KEY), ("VALUE", VALUE), ("INSTANCE_ID", INSTANCE_ID)]:
        if val is None:
            continue
        values, column = as_list(val), data[col].astype(str)
        data = data[column.str.contains(any_pattern(values), na=False) if regex and values
                    else column.isin(values)]
    return data


def filter_triplets_by_value(data, VALUE, detailed=False, type_key="Type", regex=False):
    """Filter to objects that have any triplet matching VALUE.

    Selects every object (ID) with at least one triplet whose VALUE matches
    `VALUE`, then summarizes those objects.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset with columns [ID, KEY, VALUE, INSTANCE_ID].
    VALUE : str
        Value to match. Exact match by default; regex pattern if regex=True.
    detailed : bool, default False
        If True, return all triplets of the matched objects. If False, return
        only the matching rows plus each matched object's `type_key` row, sorted
        by ID with the type row first within each ID group.
    type_key : str
        Key identifying each object's type row, by default "Type".
    regex : bool, default False
        If True, use regex matching (re.search). If False, exact match.

    Returns
    -------
    pandas.DataFrame
        Filtered triplet dataset.

    Examples
    --------
    >>> filter_triplets_by_value(data, "DOWGEN_LD1", regex=True)
    """
    probe = filter_triplets(data, VALUE=VALUE, regex=regex)
    detailed_data = filter_triplets_by_triplets(data, probe)

    if detailed:
        return detailed_data

    type_data = detailed_data[detailed_data.KEY == type_key]
    combined = pandas.concat([probe, type_data]).drop_duplicates()
    return (combined
            .assign(_type_first=combined.KEY != type_key)
            .sort_values(["ID", "_type_first"], kind="stable")
            .drop(columns="_type_first")
            .reset_index(drop=True))


def diff_triplets(old_data, new_data):
    """Compute the difference between two Triplet DataFrames.

    Parameters
    ----------
    old_data : pandas.DataFrame
        Original triplet dataset.
    new_data : pandas.DataFrame
        New triplet dataset to compare against.

    Returns
    -------
    pandas.DataFrame
        DataFrame containing triplets unique to old_data or new_data, with an '_merge' column
        indicating 'left_only' (in old_data) or 'right_only' (in new_data). A missing VALUE is "".

    Examples
    --------
    >>> diff = diff_triplets(old_data, new_data)
    """
    old_data, new_data = [data.assign(VALUE=data["VALUE"].fillna("")) for data in (old_data, new_data)]  # missing VALUE is "", as in every engine
    return old_data.merge(new_data, on=["ID", "KEY", "VALUE"], how='outer', indicator=True, suffixes=("_OLD", "_NEW"), sort=False).query("_merge != 'both'")


def apply_triplets_diff(data, diff, instance_id=None):
    """Apply a diff of two triplet datasets: the triplets only in the old data are removed, those only in the new data are
    added. ``old_data.apply_triplets_diff(diff_triplets(old_data, new_data))`` has the triplets of *new_data*.
    A diff does not count equal triplets: when *data* has one twice in an instance, both are removed or both stay.

    A triplet to remove that *data* does not have is logged as a warning, a triplet to add that it has already is not
    added again.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset to change.
    diff : pandas.DataFrame
        The result of :func:`diff_triplets`: columns ID, KEY, VALUE and ``_merge``, ``left_only`` for the triplets to
        remove and ``right_only`` for the triplets to add. INSTANCE_ID_OLD and INSTANCE_ID_NEW are read only when *data*
        has several instances and *instance_id* is None.
    instance_id : str, optional
        The instance to change. With None it is the only instance of *data*. When *data* has several, the triplets are
        removed from each of them, and the added ones keep the INSTANCE_ID that the diff has for them
        (``INSTANCE_ID_NEW``).

    Returns
    -------
    pandas.DataFrame
        Changed triplet dataset.

    Examples
    --------
    >>> diff = old_data.diff_triplets(new_data)
    >>> updated_data = old_data.apply_triplets_diff(diff)
    """
    return _replace_triplets(data, diff[diff["_merge"] == "left_only"], diff[diff["_merge"] == "right_only"],
                             "INSTANCE_ID_NEW", instance_id)


def rollback_triplets_diff(data, diff, instance_id=None):
    """Take a diff of two triplet datasets back: the opposite of :func:`apply_triplets_diff`, with the same parameters.
    ``new_data.rollback_triplets_diff(diff_triplets(old_data, new_data))`` has the triplets of *old_data*. Added triplets
    without an *instance_id* keep ``INSTANCE_ID_OLD``.

    Examples
    --------
    >>> diff = old_data.diff_triplets(new_data)
    >>> old_data = new_data.rollback_triplets_diff(diff)
    """
    return _replace_triplets(data, diff[diff["_merge"] == "right_only"], diff[diff["_merge"] == "left_only"],
                             "INSTANCE_ID_OLD", instance_id)


def _replace_triplets(data, removed, added, added_instance, instance_id):
    """*data* without the triplets *removed* and with the triplets *added*. A missing VALUE is "", as in the diff."""
    if instance_id is None and data["INSTANCE_ID"].notna().all() and data["INSTANCE_ID"].nunique() == 1:
        instance_id = data["INSTANCE_ID"].iloc[0]
    if instance_id is None:
        columns = ["ID", "KEY", "VALUE"]
        added = added.drop(columns="INSTANCE_ID", errors="ignore").rename(columns={added_instance: "INSTANCE_ID"})
    else:
        columns = ["ID", "KEY", "VALUE", "INSTANCE_ID"]
        removed, added = removed.assign(INSTANCE_ID=instance_id), added.assign(INSTANCE_ID=instance_id)

    rows, removed, new = [side.assign(VALUE=side["VALUE"].fillna("")) for side in (data, removed, added)]
    removed = removed.drop_duplicates(columns)
    found = _in_triplets(rows, removed, columns)
    warn_not_in_data(len(removed) - len(rows[found].drop_duplicates(columns)), len(removed))
    added = added[~_in_triplets(new, rows[~found & _id_in(rows, new["ID"])], columns)]

    # the string and dictionary columns of the data stay what they are; a category cannot take new values
    dtypes = {column: dtype for column, dtype in data.dtypes[["ID", "KEY", "VALUE", "INSTANCE_ID"]].items()
              if isinstance(dtype, pandas.api.extensions.ExtensionDtype) and not isinstance(dtype, pandas.CategoricalDtype)}
    return pandas.concat([data[~found], added[["ID", "KEY", "VALUE", "INSTANCE_ID"]].astype(dtypes)], ignore_index=True)


def diff_triplets_by_instance(data, INSTANCE_ID_1, INSTANCE_ID_2):
    """Identify differences between two loaded instances, by their INSTANCE_ID in the same triplet DataFrame.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing two or more instances.
    INSTANCE_ID_1 : str
        UUID of the first INSTANCE.
    INSTANCE_ID_2 : str
        UUID of the second INSTANCE.

    Returns
    -------
    pandas.DataFrame
        DataFrame containing triplets that differ between the two model parts.

    Examples
    --------
    >>> diff = diff_triplets_by_instance('uuid1', 'uuid2')
    """
    return data[data["INSTANCE_ID"].isin([INSTANCE_ID_1, INSTANCE_ID_2])].drop_duplicates(["ID", "KEY", "VALUE"], keep=False)


def print_triplets_diff(old_data, new_data, file_id_object="Distribution", file_id_key="label", exclude_objects=None,
                        include_objects=None, context_keys=None, stat=False):
    """Print a unified diff of two triplet datasets, one hunk per changed object.

    Parameters
    ----------
    old_data : pandas.DataFrame
        Original triplet dataset.
    new_data : pandas.DataFrame
        New triplet dataset to compare against.
    file_id_object : str, optional
        Object type holding the file names, left out of the diff (default is 'Distribution').
    file_id_key : str, optional
        Key whose values name the files in the ``---`` / ``+++`` lines (default is 'label').
        The file names are read before any filtering.
    exclude_objects : list, optional
        Object types left out of the diff (default is None).
    include_objects : list, optional
        Only objects of these types are diffed (default is None: all); ``exclude_objects`` applies after it.
    context_keys : list, optional
        Keys whose unchanged values are shown in each hunk as `` `` context lines,
        e.g. ``["IdentifiedObject.name"]``.
    stat : bool, optional
        Print only the Removed / Added / Changed counts per type.

    Returns
    -------
    int
        Number of differing triplets (0 when the datasets match).

    Notes
    -----
    Nice diff viewer https://diffy.org/

    Examples
    --------
    >>> print_triplets_diff(old_data, new_data, exclude_objects=["NamespaceMap"],
    ...                     context_keys=["IdentifiedObject.name"])
    """
    old_labels = old_data.loc[old_data["KEY"] == file_id_key, "VALUE"].tolist()
    new_labels = new_data.loc[new_data["KEY"] == file_id_key, "VALUE"].tolist()
    excluded = [*(exclude_objects or []), *([file_id_object] if file_id_object else [])]
    if include_objects:
        old_data, new_data = filter_triplets_by_type(old_data, include_objects), filter_triplets_by_type(new_data, include_objects)
    old_data, new_data = [data[~_id_in(data, filter_triplets_by_type(data, excluded)["ID"])] for data in (old_data, new_data)]
    diff = diff_triplets(old_data, new_data)
    keys = ["Type", *(context_keys or [])]
    related = pandas.concat([
        data.loc[_id_in(data, diff["ID"]) & data["KEY"].isin(keys), ["ID", "KEY", "VALUE"]].assign(side=side)
        for side, data in (("old", old_data), ("new", new_data))]).astype({"VALUE": object}).fillna({"VALUE": ""})
    return print_diff(diff[["ID", "KEY", "VALUE"]].assign(_merge=diff["_merge"].astype(str)).itertuples(index=False, name=None),
                      related.itertuples(index=False, name=None), old_labels, new_labels, context_keys, stat)


def content_hash(data, ignore_types=("Distribution", "NamespaceMap", "FullModel", "DifferenceModel", "DifferenceSet", "Statements", "Graph"),
                 columns=("ID", "KEY", "VALUE"), order_sensitive=False):
    """Deterministic identity hash of the triplet content (blake2b hex).

    Row-order-invariant by default: vectorized row hashes (hash_pandas_object)
    combined with commutative count/sum/xor — no sort, single pass. With
    ``order_sensitive=True`` the row hashes are digested in row order, so the
    same rows in a different order produce a different digest. Engine-specific —
    the pandas/polars/duckdb engines use their native row-hash primitives for
    speed, so digests are stable within an engine and library version but NOT
    comparable across engines.
    ``ignore_types`` drops whole objects of volatile metadata types (export
    bookkeeping like FullModel timestamps), so the same grid content hashes
    the same across re-exports; pass ``()`` to hash everything. ``columns``
    excludes INSTANCE_ID by default, making the hash independent of how the
    content is split across instances.
    """
    import hashlib

    import numpy

    if ignore_types:
        # a few metadata objects: ~isin is faster here than an anti-merge, which copies the frame
        drop = data.loc[(data["KEY"] == "Type") & data["VALUE"].isin(ignore_types), "ID"]
        data = data[~_id_in(data, drop)]
    hashes = pandas.util.hash_pandas_object(data[list(columns)], index=False).to_numpy()
    if order_sensitive:
        return hashlib.blake2b(hashes.tobytes(), digest_size=16).hexdigest()
    combined = (len(hashes), int(hashes.sum(dtype=numpy.uint64)),
                int(numpy.bitwise_xor.reduce(hashes)) if len(hashes) else 0)
    return hashlib.blake2b(repr(combined).encode(), digest_size=16).hexdigest()
