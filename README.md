### About:

 - Reads CIM RDF/XML into one table with four columns: `ID`, `KEY`, `VALUE`, `INSTANCE_ID`
 - The table is a pandas or polars DataFrame, or a table in DuckDB
 - Works with every CIM version and namespace
 - Reads XML files and zip files (with one or more XML files inside)
 - All files go into the same table. `INSTANCE_ID` tells which file a row comes from: filter on it to get one file. A CIM difference model
   has three: for the header, the removed statements and the added statements

The words used in the documentation are explained in [docs/terminology.md](https://github.com/Haigutus/triplets/blob/main/docs/terminology.md).

### Documentation:
https://haigutus.github.io/triplets

Upgrading from 0.2? See [docs/migration_0.2_to_0.3.md](https://github.com/Haigutus/triplets/blob/main/docs/migration_0.2_to_0.3.md).
From 0.0.x: [docs/migration_0.0_to_0.1.md](https://github.com/Haigutus/triplets/blob/main/docs/migration_0.0_to_0.1.md).

### To get started:

```shell
# Core: pandas and lxml
pip install triplets

# With pyarrow: parsing is about 10 times faster
pip install triplets[arrow]
```

Extras:

| Extra | What it adds |
|-------|---------|
| `arrow` | the compiled parser and the compiled CIM XML export |
| `polars` | polars DataFrames (`polars.read_rdf`, `data.triplets`) |
| `duckdb` | DuckDB connections (`data.read_rdf`, SQL over the triplets) |
| `sparql` | SPARQL queries with rdflib |
| `oxigraph` | SPARQL queries with oxigraph, faster than rdflib |
| `validation` | SHACL validation (rdflib and pyshacl) |
| `excel` | Excel export |
| `networkx` / `visualization` | networkx graph export |

A third SPARQL engine, qlever, is not in the packages. You build it from source:
[docs/building.md](https://github.com/Haigutus/triplets/blob/main/docs/building.md).

```python
import pandas
import triplets

path = "CGMES_v2.4.15_RealGridTestConfiguration_v2.zip"
data = pandas.read_RDF([path])
```

### Result:

![image](https://user-images.githubusercontent.com/11408965/64228384-53350500-ceef-11e9-9a8b-473ed1dc6e4d.png)


Get all objects of one class as a table. Each row is an object, each column a KEY, and the values come from
all loaded files (EQ, SSH, TP, SV, …):

```python
data.type_tableview("ACLineSegment")
```

![image](https://user-images.githubusercontent.com/11408965/64228433-7eb7ef80-ceef-11e9-81d4-43e39ecf099d.png)


### Export:

```python
from triplets.export_schema import schemas
from triplets.export import ExportType

data.export_to_cimxml(
    rdf_map=schemas.ENTSOE_CGMES_2_4_15_552_ED1,
    export_type=ExportType.XML_PER_INSTANCE_ZIP_PER_XML,
)
```

An export schema (`rdf_map`) defines the classes, KEYs and namespaces to write. These come with the package:

| Data | `schemas.` |
|------|-----------|
| CGMES 2.4.15 | `ENTSOE_CGMES_2_4_15_552_ED1`, `ENTSOE_CGMES_2_4_15_552_ED2` |
| CGMES 3.0.0 | `ENTSOE_CGMES_3_0_0_552_ED1`, `ENTSOE_CGMES_3_0_0_552_ED2` |
| NC profiles 2.4.1 | `ENTSOE_NC_2_4_1_552_ED1`, `ENTSOE_NC_2_4_1_552_ED2` |
| NC profiles 2.5.0 | `ENTSOE_NC_2_5_0_552_ED1`, `ENTSOE_NC_2_5_0_552_ED2` |

`ED1` and `ED2` are the two editions of the CIM XML file format (IEC 61970-552). Each file is written with the
profiles its header declares.

More examples are in the [examples](https://github.com/Haigutus/triplets/tree/main/examples) folder.

## Parser engines

The parser has three engines. The fastest one that is installed is used:

| Engine | Install | Speed |
|--------|---------|-------|
| `cython_pugixml_arrow` | `pip install triplets[arrow]` | about 10 times faster |
| `python_lxml_arrow` | `pip install triplets[arrow]` | same as below |
| `python_lxml_pandas` | `pip install triplets` | the core engine |

The compiled engine is in the packages for Linux, macOS (Apple Silicon) and Windows.

The exports, SPARQL and validation choose their engine the same way. See the choice, or change it for all calls:

```python
triplets.engines()                        # the engine in use for each part of the library
triplets.set_engine(parser_cimxml="python_lxml_pandas", sparql="rdflib")
triplets.set_engine(parser_cimxml="auto") # choose automatically again
```

`engine=` in a call wins over `set_engine`. Filters, tableviews and references run in the library of the
object you call them on: a pandas DataFrame gives a pandas DataFrame, a polars DataFrame gives a polars DataFrame.

## Polars

```python
import polars
import triplets

data = polars.read_rdf(["grid_EQ.xml", "data.zip"])   # returns polars DataFrame

data.triplets.get_types_count()
data.triplets.type_tableview("ACLineSegment")
data.triplets.filter_triplets(KEY="Type", VALUE=".*Generator.*", regex=True)
data.triplets.export_to_csv(export_to_memory=True)
data.triplets.export_to_nquads("/tmp/output.nq")
data = polars.read_nquads("/tmp/output.nq")           # reads the N-Quads back into triplets
```

`pandas.read_nquads` and `triplets.read_nquads` read N-Quads too.

## DuckDB

```python
import duckdb
import triplets

data = duckdb.connect()                              # default table "triplets"
data = duckdb.connect("grid.duckdb", table="grid", schema="cim")  # your own table and schema
# the database file remembers them: duckdb.connect("grid.duckdb") uses cim.grid again

data.read_rdf(["grid_EQ.xml", "data.zip"])           # replaces the table
data.read_rdf(["update.zip"], append=True)           # adds rows
data.get_types_count()
data.type_tableview("ACLineSegment").df()
data.filter_triplets(KEY="Type", VALUE=".*Sub.*", regex=True).df()
data.references_to("some-uuid").df()
data.export_to_nquads("/tmp/output.nq")

# Another table for one call; set_triplets_table(...) changes it for all calls
data.types_dict(table="other", schema="main")

# SQL
data.sql('SELECT VALUE, COUNT(*) FROM "cim"."grid" WHERE KEY = \'Type\' GROUP BY VALUE').df()

# The same functions are on .triplets, as on pandas and polars
data.triplets.type_tableview("ACLineSegment").df()
data.triplets.get_types_count()
```

## SPARQL queries

Query the loaded data with SPARQL 1.1. It works on pandas, polars and DuckDB data. `SELECT` gives a DataFrame,
`ASK` gives True or False, and `CONSTRUCT` gives triplets:

```python
PREFIXES = """
PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
PREFIX cim: <http://iec.ch/TC57/CIM100#>
"""
names = data.sparql.query(PREFIXES + "SELECT ?s ?name WHERE { ?s cim:IdentifiedObject.name ?name }")
```

There are three engines. The first one in this table that is installed is used:

| Engine | Install |
|--------|---------|
| `qlever` | build from source: [docs/building.md](https://github.com/Haigutus/triplets/blob/main/docs/building.md) |
| `oxigraph` | `pip install triplets[oxigraph]` |
| `rdflib` | `pip install triplets[sparql]` |

qlever is the fastest and rdflib the slowest. Details: [docs/sparql.md](https://github.com/Haigutus/triplets/blob/main/docs/sparql.md).

## Differences between two versions

```python
import pandas
import triplets
from triplets.export_schema import schemas

# any triplets: which ones were removed and which ones were added
diff = old_data.diff_triplets(new_data)
new_data = old_data.apply_triplets_diff(diff)
old_data = new_data.rollback_triplets_diff(diff)

# CIM difference models: the model is found by the header
data = triplets.cgmes_tools.apply_difference_model(pandas.read_RDF("EQ.xml"), pandas.read_RDF("EQ_diff.xml"))

# make one from two versions, and write it
difference = triplets.cgmes_tools.generate_difference_model(old_data, new_data)
triplets.cgmes_tools.export_difference_model(difference, schemas.ENTSOE_CGMES_3_0_0_552_ED1)
```

Details: [docs/difference_models.md](https://github.com/Haigutus/triplets/blob/main/docs/difference_models.md).

## SHACL validation

Check the data against SHACL shape files or against an export schema. The result is a DataFrame with one row per
finding. It is empty when there is nothing to report. All engines give the same columns:

```python
import triplets
from triplets.export_schema import schemas

rdf_map = schemas.ENTSOE_CGMES_3_0_0_552_ED1
# SHACL shapes
violations = data.validation.shacl.validate("shapes.ttl", rdf_map=rdf_map, rdf_map_scope=["EQ"])

# export schema: required and repeated KEYs, datatypes, enumeration values. Here for an EQ file
violations = data.validation.schema.validate_structure(rdf_map, rdf_map_scope=["EQ", "OP", "SC"])

# a full model: each file against the profiles its header declares, and the classes its references point to
violations = triplets.cgmes_tools.validate_by_header(data, rdf_map)

# add the file, the class and name of the object, and the descriptions from the shapes and the schema
violations = violations.validation.report.enrich(data=data, rdf_map=rdf_map)

# SARIF, for GitHub and other SARIF viewers: one result per rule, with examples
violations.validation.report.to_sarif(path="report.sarif")

# SHACL validation report: the format comes from the file name
violations.validation.report.to_shacl_report(path="report.ttl")
violations.validation.report.to_shacl_report(path="report.xml", report_source="model.xml",
                                             report_references=["equipment.ttl"])
```

The first installed engine of `polars`, `pandas`, `pyshacl` is used. Choose `engine="duckdb"` for data that does not
fit in memory. Rules written in SPARQL (`sh:sparql`) use the SPARQL engine; they are slow on rdflib, so install
`triplets[oxigraph]` for them.
Details: [docs/validation.md](https://github.com/Haigutus/triplets/blob/main/docs/validation.md).

## Accessor namespace

The functions are on `data.triplets` for pandas and polars DataFrames and for DuckDB connections, with the same
names. They are also directly on the object:

```python
# pandas / polars
data.triplets.type_tableview("ACLineSegment")
data.type_tableview("ACLineSegment")             # the same

# DuckDB: the result is a relation, .df() or .pl() makes a DataFrame of it
data.triplets.type_tableview("ACLineSegment").df()
```

## Cache lifecycle

Validation keeps compiled shapes and SPARQL keeps the loaded data in memory, so the next call is faster. Free
that memory with `triplets.clear_caches()`, or use a `with` block:

```python
import triplets

with triplets.cache_scope():
    ...            # what is cached here is freed at the end of the block

triplets.clear_caches()   # frees everything
```

## CLI tools

Install the commands with [uv](https://docs.astral.sh/uv/), or run them without installing:

```shell
uv tool install "triplets[arrow,excel]"        # installs cim-spreadsheet and cim-diff
uv tool upgrade triplets
uvx --from "triplets[arrow,excel]" cim-diff original.xml modified.xml   # run once
```

`excel` is needed for `.xlsx` files. `arrow` makes parsing faster.

```shell
cim-spreadsheet -i model.xml -o output.xlsx                  # one sheet per class
cim-spreadsheet -i output.xlsx -o out/ --rdf-map schema.json  # back to CIM XML
cim-diff original.xml modified.xml
cim-diff original.xml modified.xml -ex Terminal,ConnectivityNode   # also leave out these classes
cim-diff original.xml modified.xml --keep-metadata            # also diff NamespaceMap, Distribution
cim-diff original.xml modified.xml --include ACLineSegment --context IdentifiedObject.name
cim-diff original.xml modified.xml --stat                     # counts per type only
cim-diff original.xml modified.xml -o diff.xml --rdf-map ENTSOE_CGMES_3.0.0_552_ED1   # also write a CIM difference model
```

`--rdf-map` is the path of an [export schema](https://github.com/Haigutus/triplets/blob/main/docs/export_schemas.md), or the
name of a bundled one.

Options of both tools:

| Option | Meaning |
|--------|---------|
| `--include TYPE` | keep only these classes |
| `-ex TYPE` | leave out these classes |
| `--keep-metadata` | keep `NamespaceMap` and `Distribution`, the rows the parser adds (namespaces, file path and name) |

Give several classes with commas, or repeat the option.

`cim-diff --context KEY` also shows KEY for every changed object. `cim-diff` exits with 0 when the models are the
same, 1 when they differ and 2 on an error.

`cim-diff --output` also writes the changes as [CIM difference models](https://github.com/Haigutus/triplets/blob/main/docs/difference_models.md#cim-diff):
one to an XML file, those of several models to a `.zip` archive.

`cim-spreadsheet` back to CIM XML:

- The result is one zip, `Export.zip`, in `-o`. `--no-zip` writes the XML files themselves. They are named `<uuid>.xml`.
- With `--keep-metadata` in both directions, the files keep the path they were read from. Together with `--no-zip`, an
  absolute path overwrites the source file, and a relative path is created under `-o`.
- Without `--rdf-map` the classes and KEYs are written in the triplets namespace, with a warning.
- Values are written as text and come back unchanged. A number cell that you make in Excel keeps only about 15 digits.
- Excel allows 31 characters in a sheet name. Use CSV (`-f csv`) for models with longer class names.

## Performance

Times for RealGrid, a CGMES 2.4.15 test model with 1.14 million rows. Run the benchmarks with
`pytest -m performance`. The results are in `tests/performance_results/`.

| Operation | pandas | polars | DuckDB |
|-----------|--------|--------|--------|
| parse (compiled engine) | 127 ms | 151 ms | 262 ms |
| `type_tableview` | 67 ms | 19 ms | 43 ms |
| `filter_triplets_by_type` | 33 ms | 9 ms | 45 ms |
| `get_types_count` | 35 ms | 8 ms | 8 ms |

Most functions of `triplets.rdf_parser` are deprecated and give a `DeprecationWarning`. Their replacements are in
[docs/migration_0.0_to_0.1.md](https://github.com/Haigutus/triplets/blob/main/docs/migration_0.0_to_0.1.md).
