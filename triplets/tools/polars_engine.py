"""Polars-native implementation of triplet data manipulation tools.

Uses polars lazy evaluation, hash joins, and native operations for performance.
Functions built from expressions and joins only take and return a LazyFrame too
(``tools._LAZY``). Their joins set ``maintain_order``: a lazy join returns its rows
in any order otherwise, and the tableviews take the first VALUE of a KEY.
"""

import logging
import polars as pl

from ._diff_report import print_diff

logger = logging.getLogger(__name__)


def _numeric_columns(data_view, index=("ID",)):
    """Cast columns that contain only numbers to Float64 (not the *index* columns)."""
    for col in data_view.columns:
        if col in index:
            continue
        try:
            data_view = data_view.with_columns(pl.col(col).cast(pl.Float64, strict=True))
        except (pl.exceptions.InvalidOperationError, pl.exceptions.ComputeError):
            pass
    return data_view


def _tableview(ids, data, string_to_number, multivalue, label, index=("ID",), sort=True):
    """Shared pivot core for the three tableview functions.

    ids: polars DataFrame with the *index* columns selecting the objects. One row
    per *index* value: ``("ID",)`` merges an object's rows from every instance,
    ``("ID", "INSTANCE_ID")`` keeps one row per instance.
    """
    if ids.is_empty():
        logger.warning(f'No data available for {label}')
        return None

    # semi join keeps data order, so keep="first" and list order match pandas run to run
    index = list(index)
    # null matches null, as in a pandas merge
    object_data = data.join(ids.select(index), on=index, how="semi", nulls_equal=True, maintain_order="left")
    return _pivot(object_data, index, string_to_number, multivalue, sort)


def _pivot(object_data, index, string_to_number, multivalue, sort=True):
    """The selected objects' rows (data order) → one row per *index* value, a column per KEY
    (in order of first appearance)."""
    if multivalue:
        # Aggregate all values per (ID, KEY) into lists, then pivot (maintain_order so
        # the list element order matches the pandas engine's row order).
        agg = object_data.group_by([*index, "KEY"], maintain_order=True).agg(pl.col("VALUE").alias("VALUE"))
        data_view = agg.pivot(on="KEY", index=index, values="VALUE")
        # Match pandas multivalue: single-element lists collapse to the scalar, multi-element
        # lists render as the Python list repr (e.g. "['a', 'b']") — pandas keeps a list object
        # in the cell, which str()/to_csv renders that way.
        lists = [col for col, dtype in data_view.schema.items()
                 if col not in index and dtype == pl.List(pl.String)]
        if lists:
            data_view = data_view.with_columns([
                pl.when(pl.col(col).list.len() == 1)
                .then(pl.col(col).list.first())
                .otherwise(pl.format("['{}']", pl.col(col).list.join("', '")))
                .alias(col)
                for col in lists])
    else:
        # the first VALUE per KEY: one group_by, a filter per KEY (a null KEY is the "null" column)
        keys = object_data["KEY"].unique(maintain_order=True).to_list()
        data_view = object_data.group_by(index).agg(
            [pl.col("VALUE").filter(pl.col("KEY").is_null() if key is None else pl.col("KEY") == key).first()
             .alias("null" if key is None else str(key)) for key in keys])
    if sort:   # rows sorted by ID like the pandas pivot; float sums over a view are then reproducible
        data_view = data_view.sort(index)
    return _numeric_columns(data_view, index) if string_to_number else data_view


def type_tableview(data, type_name, string_to_number=True, type_key="Type", multivalue=False, *, sort=True):
    """Create a table view of all objects of a specified type.

    *type_name* is a string or a sequence of strings; a plain string is treated as a one-item list.
    ``sort=False`` skips sorting the rows by ID (faster; the row order is then not fixed).
    """
    types = [type_name] if isinstance(type_name, str) else list(type_name)
    ids = data.filter((pl.col("KEY") == type_key) & pl.col("VALUE").is_in(types))
    return _tableview(ids, data, string_to_number, multivalue, "/".join(types), sort=sort)


def key_tableview(data, key, string_to_number=True, multivalue=False, *, sort=True):
    """Create a table view of all objects with a specified key. ``sort=False`` skips sorting the rows by ID (faster; the row order is then not fixed)."""
    ids = data.filter(pl.col("KEY") == key)
    return _tableview(ids, data, string_to_number, multivalue, key, sort=sort)


def id_tableview(data, id, string_to_number=True, multivalue=False, *, sort=True):
    """Create a table view of objects by ID (single ID, list of IDs, or DataFrame with ID column).
    ``sort=False`` skips sorting the rows by ID (faster; the row order is then not fixed)."""
    if isinstance(id, str):
        id = [id]
    if isinstance(id, list):
        id = pl.DataFrame({"ID": id})

    ids = data.join(id.select("ID"), on="ID", how="semi")
    return _tableview(ids, data, string_to_number, multivalue, id["ID"].to_list(), sort=sort)


def types_dict(data, contains=None, case_insensitive=True):
    """Return dict of {type_name: count}.

    With ``contains``, keep only types whose name contains that substring
    (case-insensitive unless ``case_insensitive=False``).
    """
    # most objects first, ties by type name: the same order on every run and engine
    types = (data.filter(pl.col("KEY") == "Type").group_by(pl.col("VALUE").cast(pl.String))   # by name, not category
             .agg(pl.col("ID").n_unique().alias("count"))
             .sort(["count", "VALUE"], descending=[True, False], nulls_last=True))
    types_dictionary = dict(zip(types["VALUE"].to_list(), types["count"].to_list()))

    if contains is None:
        return types_dictionary
    needle = contains.casefold() if case_insensitive else contains
    key = (lambda t: t.casefold()) if case_insensitive else (lambda t: t)
    return {t: n for t, n in types_dictionary.items() if needle in key(t)}


def get_object_data(data, object_UUID):
    """Get all data for a specific object."""
    obj = data.filter(pl.col("ID") == object_UUID)
    if obj.is_empty():
        return None
    # Return as a simple key-value series (polars doesn't have Series.set_index like pandas)
    return obj.select(["KEY", "VALUE"])


def get_namespace_map(data):
    """Extract namespace map from triplet data.

    Returns ``(namespace_map dict, xml_base)`` — same contract as the pandas engine.
    """
    nsmap_ids = data.filter(
        (pl.col("KEY") == "Type") & (pl.col("VALUE") == "NamespaceMap")
    ).select("ID")
    if nsmap_ids.is_empty():
        return {}, ""
    nsmap_data = nsmap_ids.join(data, on="ID", how="inner").filter(pl.col("KEY") != "Type")
    namespace_map = dict(zip(nsmap_data["KEY"].cast(pl.Utf8).to_list(),
                             nsmap_data["VALUE"].cast(pl.Utf8).to_list()))
    xml_base = namespace_map.pop("xml_base", "")
    return namespace_map, xml_base


def _cast_columns_to_string(data):
    """Cast the triplet columns to Utf8 stringfs (avoids Categorical join/is_in pitfalls)."""
    cols = [c for c in ("ID", "KEY", "VALUE", "INSTANCE_ID") if c in data.columns]
    return data.with_columns([pl.col(c).cast(pl.Utf8) for c in cols])


def references_to(data, reference, levels=1):
    """Objects that reference `reference`, traversing up to `levels`. Matches the
    pandas engine: level 0 is the object itself; level N rows carry level/ID_TO/ID_FROM,
    once per reference. Each reference is followed once, at the lowest level it is
    reached, and the walk stops when a level adds nothing new."""
    data = _cast_columns_to_string(data)
    parts = [data.filter(pl.col("ID") == reference).with_columns(pl.lit(0, dtype=pl.Int64).alias("level"))]
    reached = frontier = {reference}
    for level in range(1, levels + 1):
        links = (data.filter(pl.col("VALUE").is_in(list(frontier)))
                 .select(pl.col("ID").alias("ID_FROM"), pl.col("VALUE").alias("ID_TO"))
                 .unique(maintain_order=True))
        if links.is_empty():
            break
        objs = (data.join(links, left_on="ID", right_on="ID_FROM", how="inner")
                .with_columns(pl.col("ID").alias("ID_FROM"), pl.lit(level, dtype=pl.Int64).alias("level")))
        parts.append(objs)
        # an object already reached had its referrers collected then
        frontier = set(links["ID_FROM"].to_list()) - reached
        reached = reached | frontier
    return pl.concat(parts, how="diagonal_relaxed")


def references_from(data, reference, levels=1):
    """Objects referenced BY `reference`, traversing up to `levels`. Matches pandas:
    level 0 is the object itself; level N rows carry level/ID_TO/ID_FROM, once per
    reference. Each reference is followed once, at the lowest level it is reached, and
    the walk stops when a level adds nothing new."""
    data = _cast_columns_to_string(data)
    parts = [data.filter(pl.col("ID") == reference).with_columns(pl.lit(0, dtype=pl.Int64).alias("level"))]
    reached = frontier = {reference}
    for level in range(1, levels + 1):
        edges = (data.filter(pl.col("ID").is_in(list(frontier)))
                 .select(pl.col("ID").alias("ID_FROM"), pl.col("VALUE").alias("ID_TO"))
                 .unique(maintain_order=True))
        objs = (edges.join(data, left_on="ID_TO", right_on="ID", how="inner")
                .with_columns(pl.col("ID_TO").alias("ID"), pl.lit(level, dtype=pl.Int64).alias("level")))
        if objs.is_empty():
            break
        parts.append(objs)
        # an object already reached had its references followed then
        frontier = set(objs["ID"].to_list()) - reached
        reached = reached | frontier
    return pl.concat(parts, how="diagonal_relaxed")


def references(data, ID, levels=1):
    """All references to and from an object (both directions), matching pandas."""
    FROM = references_from(data, ID, levels)
    TO = references_to(data, ID, levels)
    return pl.concat([FROM, TO], how="diagonal_relaxed").unique(
        subset=["ID", "KEY", "VALUE", "INSTANCE_ID"], keep="first", maintain_order=True)


def references_all(data):
    """All reference links as (ID_FROM, KEY, ID_TO), matching pandas."""
    data = _cast_columns_to_string(data)
    triples = data.select("ID", "KEY", "VALUE").unique()
    ids = data.select("ID").unique().to_series().to_list()
    return (triples.filter(pl.col("VALUE").is_in(ids))
            .select(pl.col("ID").alias("ID_FROM"), pl.col("KEY"), pl.col("VALUE").alias("ID_TO")))


def references_to_simple(data, reference, columns=["Type"]):
    """Pivot of objects referencing `reference` (index ID_FROM), limited to `columns`."""
    refs = references_to(data, reference, levels=1).unique(subset=["ID_FROM", "KEY"], keep="first")
    view = refs.pivot(on="KEY", index="ID_FROM", values="VALUE")
    keep = [c for c in (columns or []) if c in view.columns]
    return view.select(["ID_FROM", *keep])


def references_from_simple(data, reference, columns=["Type"]):
    """Pivot of objects referenced BY `reference` (index ID_TO), limited to `columns`."""
    refs = references_from(data, reference, levels=1).unique(subset=["ID_TO", "KEY"], keep="first")
    view = refs.pivot(on="KEY", index="ID_TO", values="VALUE")
    keep = [c for c in (columns or []) if c in view.columns]
    return view.select(["ID_TO", *keep])


def references_simple(data, reference, columns=None, levels=1):
    """Pivot of the object and everything linked to/from it (index ID), with the
    level/ID_FROM/ID_TO metadata merged back, matching pandas."""
    ref = references(data, reference, levels=levels).unique(subset=["ID", "KEY"], keep="first")
    view = ref.select("ID", "KEY", "VALUE").pivot(on="KEY", index="ID", values="VALUE")
    if not columns:
        columns = [c for c in ("Type", "IdentifiedObject.name") if c in view.columns]
    keep = [c for c in columns if c in view.columns]
    meta = ref.select("ID", "level", "ID_FROM", "ID_TO")
    return (view.select(["ID", *keep])
            .join(meta, on="ID", how="left")
            .unique(subset="ID", keep="first", maintain_order=True)
            .sort("level"))


def filter_triplets_by_type(data, type_name, type_key="Type"):
    """Filter triplet data to only include objects of a specific type (str or list-like of str)."""
    type_names = [type_name] if isinstance(type_name, str) else [str(name) for name in type_name]
    type_ids = data.filter((pl.col("KEY") == type_key) & pl.col("VALUE").is_in(type_names)).select("ID")
    return data.join(type_ids, on="ID", how="semi", maintain_order="left")


def filter_triplets_by_triplets(data, filter_triplet):
    """Return all triplets whose ID appears in filter_triplet (matches pandas: merge on ID)."""
    return data.join(filter_triplet.select("ID"), on="ID", how="semi", maintain_order="left")


def filter_triplets(data, ID=None, KEY=None, VALUE=None, INSTANCE_ID=None, regex=False):
    """Filter triplets by any combination of columns with optional regex.

    Parameters
    ----------
    data : polars.DataFrame
        Triplet dataset with columns [ID, KEY, VALUE, INSTANCE_ID].
    ID, KEY, VALUE, INSTANCE_ID : str or list of str, optional
        Filter value. A list keeps rows matching any of its values. With
        regex=True the value(s) are regex patterns (str.contains).
    regex : bool, default False
        If True, use regex matching (str.contains). If False, exact match.

    Returns
    -------
    polars.DataFrame
        Filtered triplet dataset.
    """
    for col, val in [("ID", ID), ("KEY", KEY), ("VALUE", VALUE), ("INSTANCE_ID", INSTANCE_ID)]:
        if val is None:
            continue
        column = pl.col(col).cast(pl.Utf8)
        if isinstance(val, (list, tuple, set, pl.Series)):
            values = [str(v) for v in val]
            if regex and values:
                data = data.filter(column.str.contains("|".join(f"(?:{v})" for v in values)))
            else:
                data = data.filter(column.is_in(values))
        elif regex:
            data = data.filter(column.str.contains(val))
        else:
            data = data.filter(column == val)
    return data


def filter_triplets_by_value(data, VALUE, detailed=False, type_key="Type", regex=False):
    """Filter to objects that have any triplet matching VALUE.

    Selects every object (ID) with at least one triplet whose VALUE matches
    `VALUE`, then summarizes those objects.

    Parameters
    ----------
    data : polars.DataFrame
        Triplet dataset with columns [ID, KEY, VALUE, INSTANCE_ID].
    VALUE : str
        Value to match. Exact match by default; regex pattern if regex=True.
    detailed : bool, default False
        If True, return all triplets of the matched objects. If False, return
        only the matching rows plus each matched object's `type_key` row, sorted
        by ID with the type row first within each ID group.
    type_key : str, default "Type"
        KEY identifying each object's type row.
    regex : bool, default False
        If True, match VALUE as a regex (str.contains). If False, exact match.

    Returns
    -------
    polars.DataFrame
        Filtered triplet dataset.

    Examples
    --------
    >>> filter_triplets_by_value(data, "DOWGEN_LD1", regex=True)
    """
    probe = filter_triplets(data, VALUE=VALUE, regex=regex)
    detailed_data = filter_triplets_by_triplets(data, probe)

    if detailed:
        return detailed_data

    type_data = detailed_data.filter(pl.col("KEY") == type_key)
    return (
        pl.concat([probe, type_data])
        .unique()
        .sort(by=["ID", pl.col("KEY") == type_key], descending=[False, True])
    )


def _value_literal(value):
    """VALUE entries are strings or null — never the string \"None\" or raw numbers."""
    return pl.lit(None, dtype=pl.Utf8) if value is None else pl.lit(str(value))


def set_value_at_key(data, key, value):
    """Set VALUE for all rows with a given KEY (in-place mutation via reassignment)."""
    return data.with_columns(
        pl.when(pl.col("KEY") == key)
        .then(_value_literal(value))
        .otherwise(pl.col("VALUE"))
        .alias("VALUE")
    )


def set_value_at_key_and_id(data, key, value, id):
    """Set VALUE for a specific KEY and ID combination."""
    return data.with_columns(
        pl.when((pl.col("KEY") == key) & (pl.col("ID") == id))
        .then(_value_literal(value))
        .otherwise(pl.col("VALUE"))
        .alias("VALUE")
    )


def triplets_to_tableviews(triplet_df, multivalue=False, *, string_to_number=True, sort=True):
    """Convert triplet DataFrame to dict of tableview DataFrames; ``string_to_number=False``
    keeps every VALUE as its text. ``sort=False`` skips sorting the rows by ID (faster; the row order is then not fixed).

    One pass: every row is tagged with its object's type(s) once, the frame is
    split per type, and each part pivots exactly as ``type_tableview`` does; the
    types in ``types_dict`` order."""
    types = (triplet_df.filter((pl.col("KEY") == "Type") & pl.col("VALUE").is_not_null())
             .select("ID", pl.col("VALUE").cast(pl.String).alias("_TYPE"))
             .unique(maintain_order=True))
    typed = triplet_df.select("ID", "KEY", "VALUE").join(types, on="ID", how="inner", nulls_equal=True,
                                                         maintain_order="left_right")
    parts = {class_name: rows for (class_name,), rows
             in typed.partition_by("_TYPE", as_dict=True, include_key=False, maintain_order=True).items()}
    return {class_name: _pivot(parts[class_name], ["ID"], string_to_number, multivalue, sort)
            for class_name in types_dict(triplet_df) if class_name in parts}


def _tableviews_to_triplets(tableviews, multivalue=False):
    """Convert dict of tableview DataFrames to triplet DataFrame."""
    all_triplets = []
    for class_name, df in tableviews.items():
        if "Type" not in df.collect_schema():
            df = df.with_columns(pl.lit(class_name).alias("Type"))
        triplet = tableview_to_triplets(df, multivalue=multivalue)
        triplet = triplet.filter(pl.col("VALUE").is_not_null())
        all_triplets.append(triplet)
    if not all_triplets:
        return pl.DataFrame(schema={"ID": pl.Utf8, "KEY": pl.Utf8, "VALUE": pl.Utf8, "INSTANCE_ID": pl.Utf8})
    if any(isinstance(triplet, pl.LazyFrame) for triplet in all_triplets):
        all_triplets = [triplet.lazy() for triplet in all_triplets]     # polars concatenates one kind
    return pl.concat(all_triplets)


def tableview_to_triplets(data, multivalue=False, instance_id=None):
    """Convert a table view back to triplet format.

    An empty tableview cell is not a triplet — those holes are dropped (matches the
    pandas and duckdb engines). Pass ``instance_id`` to stamp an ``INSTANCE_ID``
    column, the same way ``update_triplets_from_tableview`` does.
    """
    # polars melt (unpivot)
    columns = data.collect_schema().names()          # .columns warns on a LazyFrame
    id_col = "ID" if "ID" in columns else columns[0]
    value_cols = [c for c in columns if c != id_col]
    triplet_df = data.unpivot(
        on=value_cols,
        index=id_col,
        variable_name="KEY",
        value_name="VALUE",
    )

    if multivalue:
        # Invert the multivalue encoding (see _tableview): multi-element lists render as
        # "['a', 'b']", single values stay bare, holes are null. Decode with native string
        # expressions (vectorised, Rust): a cell is a list only if it starts with "[" and
        # ends with "]" (after trimming outer whitespace) — then strip the brackets, split
        # on comma, and strip surrounding whitespace + quotes per element. Tolerant of
        # spacing/quote-style variation, unlike a fixed "', '" split. (map_elements + eval
        # was unsafe and slow, and explode no longer accepts the resulting Object dtype.)
        v = pl.col("VALUE").str.strip_chars()
        is_list = v.str.starts_with("[") & v.str.ends_with("]")
        as_list = (
            pl.when(is_list)
            .then(v.str.strip_chars("[]").str.split(",")
                  .list.eval(pl.element().str.strip_chars().str.strip_chars("'\"")))
            .otherwise(pl.concat_list("VALUE"))
        )
        triplet_df = triplet_df.with_columns(as_list.alias("VALUE")).explode("VALUE")

    triplet_df = triplet_df.cast({"VALUE": pl.Utf8, "KEY": pl.Utf8, "ID": pl.Utf8})
    # an empty tableview cell is not a triplet — drop the holes
    triplet_df = triplet_df.filter(pl.col("VALUE").is_not_null())
    if instance_id is not None:
        triplet_df = triplet_df.with_columns(pl.lit(instance_id).alias("INSTANCE_ID"))
    return triplet_df


def update_triplets_from_triplets(data, update_data, update=True, add=True):
    """Update existing and/or add new rows from another triplet dataset.

    Merge keys are ID+KEY (plus INSTANCE_ID when update_data carries it), matching
    the pandas engine. Join keys are cast to Utf8 so a Categorical KEY in `data`
    joins cleanly with a string KEY in `update_data`.
    """
    merge_cols = ["ID", "KEY"]
    if "INSTANCE_ID" in update_data.collect_schema():
        merge_cols = ["ID", "KEY", "INSTANCE_ID"]
    data = data.with_columns([pl.col(c).cast(pl.Utf8) for c in merge_cols])
    update_data = update_data.with_columns([pl.col(c).cast(pl.Utf8) for c in merge_cols])

    if update:
        # overwrite only VALUE on matched (ID,KEY[,INSTANCE_ID]); keep other columns
        # (e.g. INSTANCE_ID) of the original row, matching the pandas engine.
        new_value = update_data.select(merge_cols + ["VALUE"]).rename({"VALUE": "_new_value"})
        data = (data.join(new_value, on=merge_cols, how="left", maintain_order="left")
                .with_columns(pl.coalesce(["_new_value", "VALUE"]).alias("VALUE"))
                .drop("_new_value"))
    if add:
        new = update_data.join(data.select(merge_cols), on=merge_cols, how="anti", maintain_order="left")
        data = pl.concat([data, new], how="diagonal_relaxed")
    return data


def update_triplets_from_tableview(data, tableview, update=True, add=True, instance_id=None):
    """Update triplet data from a tableview DataFrame."""
    triplet = tableview_to_triplets(tableview, instance_id=instance_id)
    return update_triplets_from_triplets(data, triplet, update=update, add=add)


def remove_triplets_from_triplets(from_triplet, what_triplet, columns=["ID", "KEY", "VALUE"]):
    """Remove rows from one triplet that match another (anti-join)."""
    return from_triplet.join(what_triplet.select(columns), on=columns, how="anti", maintain_order="left")


def diff_triplets(old_data, new_data):
    """Rows unique to old (left_only) or new (right_only), matching the pandas
    outer-merge shape: columns [ID, KEY, VALUE, INSTANCE_ID_OLD, INSTANCE_ID_NEW, _merge].
    A missing VALUE comes back as ""."""
    # join keys must share a dtype (a Categorical frame meets a String one after edits);
    # a missing VALUE is "" on both sides, as in every engine
    old, new = [data.with_columns(pl.col("ID", "KEY", "VALUE").cast(pl.String).fill_null(""), pl.lit(True).alias(flag))
                for data, flag in ((old_data, "_in_old"), (new_data, "_in_new"))]
    merged = old.join(new, on=["ID", "KEY", "VALUE"], how="full", suffix="_NEW", coalesce=True)
    merged = merged.with_columns(
        pl.when(pl.col("_in_old").is_null()).then(pl.lit("right_only"))
        .when(pl.col("_in_new").is_null()).then(pl.lit("left_only"))
        .otherwise(pl.lit("both")).alias("_merge")
    ).filter(pl.col("_merge") != "both")
    merged = merged.rename({"INSTANCE_ID": "INSTANCE_ID_OLD"})
    return merged.select(["ID", "KEY", "VALUE", "INSTANCE_ID_OLD", "INSTANCE_ID_NEW", "_merge"])


def diff_triplets_by_instance(data, INSTANCE_ID_1, INSTANCE_ID_2):
    """Triplets that differ between two instances in the dataset (symmetric difference
    on ID/KEY/VALUE), matching pandas drop_duplicates(keep=False)."""
    scope = data.filter(pl.col("INSTANCE_ID").is_in([INSTANCE_ID_1, INSTANCE_ID_2]))
    return scope.filter(pl.len().over(["ID", "KEY", "VALUE"]) == 1)


def print_triplets_diff(old_data, new_data, file_id_object="Distribution", file_id_key="label", exclude_objects=None,
                        include_objects=None, context_keys=None, stat=False):
    """Print a unified diff of two triplet datasets; returns the number of
    differing triplets. Same output and options as the pandas engine."""
    old_data, new_data = [data.with_columns(pl.col("ID", "KEY", "VALUE").cast(pl.String).fill_null("")) for data in (old_data, new_data)]
    old_labels = old_data.filter(pl.col("KEY") == file_id_key)["VALUE"].to_list()
    new_labels = new_data.filter(pl.col("KEY") == file_id_key)["VALUE"].to_list()
    excluded = [*(exclude_objects or []), *([file_id_object] if file_id_object else [])]
    if include_objects:
        old_data, new_data = filter_triplets_by_type(old_data, include_objects), filter_triplets_by_type(new_data, include_objects)
    old_data, new_data = [data.join(filter_triplets_by_type(data, excluded).select("ID"), on="ID", how="anti")
                          for data in (old_data, new_data)]
    diff = diff_triplets(old_data, new_data)
    keys = ["Type", *(context_keys or [])]
    related = pl.concat([
        data.filter(pl.col("ID").is_in(diff["ID"].implode()) & pl.col("KEY").is_in(keys))
        .select("ID", "KEY", "VALUE", pl.lit(side).alias("side"))
        for side, data in (("old", old_data), ("new", new_data))])
    return print_diff(diff.select("ID", "KEY", "VALUE", "_merge").iter_rows(), related.iter_rows(),
                      old_labels, new_labels, context_keys, stat)


def content_hash(data, ignore_types=("Distribution", "NamespaceMap", "FullModel"),
                 columns=("ID", "KEY", "VALUE"), order_sensitive=False):
    """Deterministic identity hash of the triplet content (blake2b hex) —
    row-order-invariant by default via native row hashes (hash_rows) combined
    with commutative count/sum/xor — no sort, single pass. With
    ``order_sensitive=True`` the row hashes are digested in row order, so the
    same rows in a different order produce a different digest. Engine-specific:
    not comparable across engines (see pandas_engine)."""
    import hashlib

    import numpy

    if ignore_types:
        drop = (data.filter(pl.col("KEY") == "Type")
                .join(pl.DataFrame({"VALUE": list(ignore_types)}), on="VALUE", how="semi")
                .select("ID").unique())
        data = data.join(drop, on="ID", how="anti")
    hashes = data.select(list(columns)).hash_rows().to_numpy()
    if order_sensitive:
        return hashlib.blake2b(hashes.tobytes(), digest_size=16).hexdigest()
    combined = (len(hashes), int(hashes.sum(dtype=numpy.uint64)),
                int(numpy.bitwise_xor.reduce(hashes)) if len(hashes) else 0)
    return hashlib.blake2b(repr(combined).encode(), digest_size=16).hexdigest()
