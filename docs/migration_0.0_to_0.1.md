# Migration: 0.0 → 0.1

> **Single source of truth:** edit this file only. The published docs include it
> from `docs/source/guides/migration_0.0_to_0.1.md` via MyST `{include}`.

## Breaking changes

#### Python 3.11 minimum

Python 3.10 is not supported.

### `to_networkx()` renamed to `export_to_networkx()`

```python
# Old
graph = data.to_networkx()

# New
graph = data.export_to_networkx()
```

### Arrow-backed dtypes (when using pyarrow engines)

When pyarrow is installed (extra `arrow`), `parse` gives the columns the pyarrow types `string[pyarrow]` and
`dictionary<...>[pyarrow]`, not `object` or `str`.

This affects code that:
- Uses `.str` accessor on filtered columns — may fail with `"Can only use .str accessor with string values"`
- Checks `dtype == object` or `dtype == str`
- Does in-place mutation on categorical columns

**Fix:** Convert to plain strings where needed:

```python
# Before (may fail with pyarrow dtypes)
data[data.KEY.str.contains(pattern)]

# After (works with any dtype)
data[data["KEY"].astype(str).str.contains(pattern)]
```

To avoid arrow dtypes entirely, use the pandas-only engine:

```python
data = pandas.read_RDF(files, engine="python_lxml_pandas")  # always returns plain str dtypes
```

### Dictionary-encoded KEY and INSTANCE_ID columns

With an arrow engine, `KEY` and `INSTANCE_ID` are dictionary-encoded (categorical), which needs less memory. Code that
expects string columns can fail:

```python
# Check if a column is categorical
print(data["KEY"].dtype)  # dictionary<values=string, indices=int32, ordered=0>[pyarrow]

# Convert to plain strings if needed
data["KEY"] = data["KEY"].astype(str)
```

## Deprecations

The functions in `rdf_parser.py` still work. They give a `DeprecationWarning` and call the new modules. A future version may
remove them.

### Import paths

| Old (0.0) | New (0.1) |
|-----------|-----------|
| `triplets.rdf_parser.type_tableview` | `triplets.tools.type_tableview` |
| `triplets.rdf_parser.key_tableview` | `triplets.tools.key_tableview` |
| `triplets.rdf_parser.types_dict` | `triplets.tools.types_dict` |
| `triplets.rdf_parser.filter_by_type` | `triplets.tools.filter_triplets_by_type` |
| `triplets.rdf_parser.references_to` | `triplets.tools.references_to` |
| `triplets.rdf_parser.export_to_excel` | `triplets.export.export_to_excel` |
| `triplets.rdf_parser.export_to_csv` | `triplets.export.export_to_csv` |
| `triplets.rdf_parser.export_to_cimxml` | `triplets.export.export_to_cimxml` |
| `triplets.rdf_parser.export_to_networkx` | `triplets.export.export_to_networkx` |
| All other `rdf_parser.*` query/filter/diff functions | `triplets.tools.*` |

The old names in the tables below work too, with a `DeprecationWarning`. A future version may remove them.

### tools renames

Function names have the form `<action>_<format>_<qualifier>`: "triplets" is the ID/KEY/VALUE/INSTANCE_ID table, "tableview"
is the table with one row per object.

| Old (0.0) | New (0.1) |
|-----------|-----------|
| `filter_by_type` | `filter_triplets_by_type` |
| `filter_by_triplet` | `filter_triplets_by_triplets` |
| `set_VALUE_at_KEY` | `set_value_at_key` |
| `set_VALUE_at_KEY_and_ID` | `set_value_at_key_and_id` |
| `update_triplet_from_triplet` | `update_triplets_from_triplets` |
| `update_triplet_from_tableview` | `update_triplets_from_tableview` |
| `remove_triplet_from_triplet` | `remove_triplets_from_triplets` |
| `triplet_to_tableviews` | `triplets_to_tableviews` |
| `tableview_to_triplet` | `tableview_to_triplets` |
| `tableviews_to_triplet` | `tableviews_to_triplets` |
| `diff_between_triplet` | `diff_triplets` |
| `diff_between_INSTANCE` | `diff_triplets_by_instance` |
| `print_triplet_diff` | `print_triplets_diff` |

The new names are the same in `triplets.tools`, as methods of the data (`data.filter_triplets_by_type(...)`) and on the
`.triplets` accessor.

### cgmes_tools renames

| Old (0.0) | New (0.1) |
|-----------|-----------|
| `cgmes_tools.draw_relations_to` | `cgmes_tools.draw_references_to` |
| `cgmes_tools.draw_relations_from` | `cgmes_tools.draw_references_from` |
| `cgmes_tools.draw_relations` | `cgmes_tools.draw_references` |
| `cgmes_tools.statistics_GeneratingUnit_types` | `cgmes_tools.count_GeneratingUnit_types` |
| `cgmes_tools.generate_instances_ID` | `cgmes_tools.generate_instance_ids` |
| `cgmes_tools.get_model_data` | `cgmes_tools.get_model_triplets` |

### Triplets are always strings (or null)

`ID`, `KEY` and `VALUE` hold strings or null, never numbers or other objects:

- `tableview_to_triplets` and the functions that update from a tableview write numbers as text. An empty cell stays null;
  0.0 wrote the text `"nan"`.
- `set_value_at_key` and `set_value_at_key_and_id` write a value as its text. `None` stays null.

If your code makes triplet rows with numbers, convert them: `data["VALUE"].astype(str)`.

### `export_to_cimxml` exports schema-defined content only by default

With `export_undefined=False`, the default, the export leaves out every class and KEY that the schema does not define. That
includes `Distribution` and `NamespaceMap`, which the parser adds. `export_undefined=True` writes them in the namespace
`http://triplets#`; 0.0 wrote them without a namespace.

The export finds the profile of an instance by its header: `Model.messageType`, `keyword`, `Model.profile` or `conformsTo`
is compared with the `ProfileMetadata` of the schema.

### Accessor namespace

Use the methods on the `.triplets` accessor. The methods directly on the data (`data.type_tableview(...)`) work too.

```python
# pandas / polars
df.triplets.type_tableview("ACLineSegment")

# DuckDB connection — same method names, different object
con.triplets.type_tableview("ACLineSegment").df()
```

pandas, polars and DuckDB have the same names on `.triplets`. DuckDB returns a relation: call `.df()` or `.pl()` for a
DataFrame.

## New modules

| Module | Content |
|---|---|
| `triplets.parser` | read CIM RDF/XML |
| `triplets.tools` | query, filter, compare and change triplets |
| `triplets.export` | Excel, CSV, CIM XML, N-Quads, NetworkX |
| `triplets.export_schema` | the schemas for the export |
| `triplets.cli` | `cim-spreadsheet`, `cim-diff` |
| `triplets.rdf_parser` | the old names |
