# Migration: 0.2 → 0.3

<!-- For contributors: edit this file. docs/source/guides/migration_0.2_to_0.3.md includes it in the published docs. -->

What a 0.2 caller changes. The full list is in the
[CHANGELOG](https://github.com/Haigutus/triplets/blob/main/CHANGELOG.md).

## Validation

### Module paths and the accessor

Validation lives in three submodules; the `df.validation` accessor uses the same paths.
`df.shacl` is gone.

| 0.2 | 0.3 module | 0.3 accessor |
|-----|------------|--------------|
| `validation.validate` | `validation.shacl.validate` | `data.validation.shacl.validate` |
| `validation.compile` | `validation.shacl.compile` | – |
| `validation.validate_schema` | `cgmes_tools.validate_by_header` (by header) or `validation.schema.validate` (given profiles) | `data.validation.schema.validate` |
| – | `validation.schema.validate_structure` (cardinality, datatypes, enumerations) | `data.validation.schema.validate_structure` |
| – | `validation.schema.validate_associations` (reference types) | `data.validation.schema.validate_associations` |
| `validation.compile_schema` | `validation.schema.compile` | – |
| `CompiledSchema` | `validation.shacl.CompiledShapes` (what both `compile` functions return) | – |
| `validation.enrich` | `validation.report.enrich` | `violations.validation.report.enrich` |
| `validation.locate_violations` | `validation.report.locate` | `violations.validation.report.locate` |
| `validation.export_to_sarif` | `validation.report.to_sarif` | `violations.validation.report.to_sarif` |
| `validation.export_to_shacl_report` | `validation.report.to_shacl_report` | `violations.validation.report.to_shacl_report` |
| `validation.violations_to_csv` / `_excel` | `validation.report.to_csv` / `to_excel` | `violations.validation.report.to_csv` / `to_excel` |

### SHACL: `scope` is `data_scope`, profiles are `rdf_map_scope`

```python
# 0.2
violations = data.shacl.validate("shapes.ttl", rdf_map=rdf_map, scope=[instance_id])

# 0.3
violations = data.validation.shacl.validate("shapes.ttl", rdf_map=rdf_map, data_scope=[instance_id],
                                            rdf_map_scope=["EQ"])
```

A schema with profile sections (every bundled schema) needs `rdf_map_scope`: the profiles that the run uses, or `"*"` for
all of them.

### Schema validation: by header, or by the profiles you name

0.2 `validate_schema` read each instance's header and checked it against the profiles the
header declares. That is now `cgmes_tools.validate_by_header`; `schema.validate` takes the
profiles from the caller and merges them into one schema. Both run the structure checks
(`schema.validate_structure`) and the association checks (`schema.validate_associations`).

```python
# 0.2
violations = data.shacl.validate_schema(rdf_map)
violations = data.shacl.validate_schema(rdf_map, closed=True, profiles=["EQ"])

# 0.3, a full model loaded (every instance the references point into)
from triplets import cgmes_tools

violations = cgmes_tools.validate_by_header(data, rdf_map)

# 0.3, one file or one profile on its own: structure only
violations = cgmes_tools.validate_by_header(data, rdf_map, associations=False)
violations = data.validation.schema.validate_structure(rdf_map, rdf_map_scope=["EQ"], report_undefined_keys=True)
```

- `closed=` is `report_undefined_keys=`.
- `profiles=` is `rdf_map_scope=` (on `validate_by_header` it overrides the headers).
- Listed profiles are merged into one schema, not run one by one.
- `structure=False` / `associations=False` switch either check off.
- 0.3 reports a reference to an object that is not in the data as `triplets:missing`. 0.2 did not;
  `report_missing_targets=False` turns it off. For one file alone run only the structure checks: every reference to
  another file would be a finding.

### Enrichment is its own call

```python
# 0.2
violations = data.shacl.validate("shapes.ttl", rdf_map=rdf_map, context=True)

# 0.3
violations = data.validation.shacl.validate("shapes.ttl", rdf_map=rdf_map, rdf_map_scope=["EQ"])
violations = violations.validation.report.enrich(data=data, shapes="shapes.ttl", rdf_map=rdf_map,
                                                 rdf_map_scope=["EQ"])
```

### Schema and SHACL results in one report

```python
# 0.2
violations = pandas.concat([schema_violations, shacl_violations])
violations.shacl.to_sarif(path="report.sarif", data=data)

# 0.3: one SARIF file, one run per check
triplets.validation.report.to_sarif([schema_violations, shacl_violations], path="report.sarif", data=data)
```

- Do not use `pandas.concat`: it drops the run metadata, and the schema findings are then
  exported as SHACL findings, in one SHACL run.
- `report.concat_violations` joins several runs of one check (SHACL with SHACL, schema with
  schema) and keeps their metadata. It raises `ValueError` on a mix of the two.
- `to_shacl_report`, `to_csv` and `to_excel` take one frame: write a file per check.

### SHACL findings name their file

The findings of `shacl.validate` have an `INSTANCE_ID` column. The same wrong value in two files gives two findings, one for
each file. A finding about something that is missing has no `INSTANCE_ID`, except when you validate one instance
(`data_scope=[instance_id]`). When you remove repeated findings of several runs, include `INSTANCE_ID` in the key.

### Rules and header KEYs that 0.2 did not check

- A `sh:path` with several steps or with `sh:alternativePath` runs on pandas, polars and duckdb, so a run can have new
  findings. `KEY` is the first KEY of the path. See [Paths](https://github.com/Haigutus/triplets/blob/main/docs/validation.md#paths).
- In the CGMES schemas `Model.version` is an integer (0.2: a string), and `Model.created`, `Model.description`,
  `Model.modelingAuthoritySet`, `Model.profile`, `Model.scenarioTime` and `Model.version` are required (0.2: optional).
  `schema.validate` and `cgmes_tools.validate_by_header` report a header without them. In a SPARQL query with an
  `rdf_map` compare `Model.version` with a number: `1`, not `"001"`.
- The rule table `compiled.ir` has the column `steps`, not `inverse` and `via_type`.

### Unknown keywords raise `TypeError`

0.2 ignored a keyword that it did not know. 0.3 raises `TypeError`, also for the 0.2 keywords `scope=`, `closed=`,
`profiles=` and `context=`. An option of one engine raises with the other engines: `max_workers` is for pandas, polars and
duckdb, `inference` for pyshacl.

pyshacl and `load_dataset` have no `store` option: leave out `store="oxigraph"`. The findings are the same. The `oxigraph`
extra does not install `oxrdflib`: install it yourself if your own code uses it.

## Debug output

No function has a `debug` parameter: the logger level decides what is logged. Leave the argument out. Pass the arguments that
came after it by keyword.

```python
# 0.2
data = pandas.read_RDF(paths, debug=True)
data.export_to_cimxml(rdf_map=rdf_map, debug=True)

# 0.3
logging.basicConfig()
logging.getLogger("triplets").setLevel(logging.DEBUG)     # or triplets.parser, triplets.export
data = pandas.read_RDF(paths)
data.export_to_cimxml(rdf_map=rdf_map)
```

## SPARQL

```python
# 0.2
result = data.sparql.query(query_string, scope=[instance_id])

# 0.3
result = data.sparql.query(query_string, data_scope=[instance_id])
```

## Parsing

`shorten_resources=` is `local_resources=`, in `parse` and `parse_batches`.

- `True` (default): a reference without an underscore, `rdf:resource="#SS1"`, now gives the VALUE
  `SS1`, the ID of `rdf:ID="SS1"` (0.2 kept `#SS1`, which matched nothing).
  An `rdf:about="#Name"` gives the ID `Name` (0.2: `#Name`), so `namespace, name = id.split("#")` raises
  `ValueError` on such a class of an RDFS file. An absolute `rdf:about` keeps its `#`.
- `False` now gives absolute IRIs, resolved against the document's `xml:base` (else
  `parse(default_base=...)`). As in 0.2 it needs a `python_lxml_*` engine (`parse_batches`:
  `python_lxml_arrow`): the compiled engine, which `engine="auto"` picks, raises `ValueError`.

`parse` of a file that does not exist logs a warning and gives no rows for it; 0.2 raised
`FileNotFoundError`.

`rdf_parser.load_RDF_objects_from_XML` is removed: use `parse`, or `rdf_parser.load_RDF_to_list(path)`
for a list of rows. `load_RDF_to_list` has no `keep_ns` parameter, and gives the default
namespace the KEY `""` (0.2: `None`) and a `Path` input its whole path as `label` (0.2: the file name).
`parser.utils.get_namespace_map_from_root` is removed: use `triplets.tools.get_namespace_map(data)`.

## Tableviews and exports

- `triplets_to_tableviews` on a DuckDB connection takes `string_to_number` by keyword
  only, after `multivalue` (0.2 had `string_to_number, multivalue` by position).
- `export_to_excel` and `export_to_csv` write every VALUE as its text by default; pass
  `string_to_number=True` for number cells.
- `export_to_cimxml` writes the files in the order of the instances in the data; on pandas 0.2 sorted
  them by `INSTANCE_ID`. A character XML cannot hold (a control character) raises `ValueError` with both
  engines; the compiled one wrote a file that no XML parser reads.
- With `multivalue=True`, the default of the CSV and Excel exports, the columns of a pandas tableview
  are in the order of the data, `Type` first; 0.2 sorted them by name.
- `export_to_nquads` writes a name the schema does not list, and every name when no `rdf_map` is
  given, under `http://triplets#`; 0.2 wrote `http://iec.ch/TC57/CIM100#`. For the old names pass
  `undefined_namespace="http://iec.ch/TC57/CIM100#"`. `sparql.query` keeps CIM100, so `cim:`
  queries work as before.
- With an `rdf_map`, an Attribute whose value is an IRI (`Model.profile`,
  `Model.modelingAuthoritySet`) is a literal in `export_to_nquads` and `sparql.query`; 0.2 made it a
  resource. A query that matches `<http://…>` finds nothing: match `"http://…"^^xsd:anyURI`, or
  `FILTER(STR(?value) = "http://…")`.

## Tools and CGMES tools

- `update_triplets_from_triplets` and `update_triplets_from_tableview` update a KEY with several values by
  position: the n-th new value replaces the n-th old one. One new value for such a KEY changes the
  first value only; 0.2 wrote it to all of them. `cgmes_tools.update_FullModel_from_dict` does the same,
  and `get_metadata_from_FullModel` gives the first value (0.2: the last). To remove values, use
  `remove_triplets_from_triplets`.
- `update_triplets_from_triplets` on pandas keeps repeated rows of the data; 0.2 kept one of each when
  `add=True`. For the old result call `data = data.drop_duplicates(keep="last", ignore_index=True)` before
  the update.
- The file name of an instance is the `label` of its `Distribution`, else the `label` of an object without a
  `Type` row. The `label` of an object of another type (`rdfs:label`) is data: the exports and the
  `cgmes_tools` functions do not use it as a file name.
- polars `get_object_data` returns an empty frame, not `None`, for an ID the data does not hold.
- `references_to_simple`, `references_from_simple` and `references_simple` leave out an asked column that
  the data lacks; pandas raised `KeyError`, so a typing error in `columns` no longer shows.
- DuckDB `filter_triplets_by_type` takes `type_key` before `table`, as pandas does. Name the table by
  keyword: `filter_triplets_by_type("Terminal", table="my_table")`. By position the table name
  is read as `type_key`, and nothing matches.
- `print_triplets_diff` on DuckDB takes `table` after the new `include_objects`, `context_keys` and
  `stat`: name it by keyword too. On every engine it returns the number of differing
  triplets.
- `cgmes_tools.get_loaded_models` is keyed by the root header's `INSTANCE_ID`, not its ID: two files
  can have the same header ID. For the ID, read it in the frame, which holds every part of the model:
  `models[i].loc[models[i]["INSTANCE_ID"] == i, "ID"]`.
- `cgmes_tools.get_loaded_model_parts` has an `INSTANCE_ID` column.

## Command line

- `cim-spreadsheet` leaves out `NamespaceMap` and `Distribution`; `--keep-metadata` keeps them.
- `triplets.cli.cim_spreadsheet.detect_conversion_direction` takes the input path only.
- `cim-diff` failed on every input in 0.2.0. It exits with 1 when the files differ and 2 on an error;
  `-ex` takes one comma-separated list (`-ex Terminal,Substation`), and `--keep-metadata` replaces
  `--no-default-exclusions`.

## SARIF

The rule IDs, the shape IRIs of schema findings and the tool name of schema runs
(`triplets-rdfs`, was `triplets-shacl`) are new. Stored baselines and open GitHub code scanning
alerts do not match the new results: make the baseline again.

## Requirements

- The `polars` extra needs polars 1.28 or later.
- pandas 3.0.1 or later. (0.3.0 and 0.3.1 also install with pandas 2.0 and 2.1, but parts of them do not work there.)

## Helpers that moved

| 0.2 | 0.3 |
|-----|-----|
| `parser.clean_ID` | `parser.local_id` (also `iri.local_id`) |
| `export.nquads_utils.build_key_metadata` | `iri.namespaces`, `iri.value_types`, `iri.datatypes` |
| `validation.VIOLATION_COLUMNS`, `ENRICHMENT_COLUMNS`, `LOCATION_COLUMNS` | `validation.report`, same names |
| `export_schema.Schemas`, `sanitize_name`, `load_schema_files` | removed; `export_schema.schemas` has the bundled files |
| namespace constants in `export` / `parser` modules (`RDF_NS`, `XSD_NS`, `CIM_NS`, `RDF_TYPE`, `TRIPLETS_NS`, `UUID_RE`) | `triplets.iri` |
