# Exports

<!-- For contributors: edit this file. docs/source/guides/exports.md includes it in the published docs. -->

## Formats and Engines

| Format | Function | Engine |
|--------|----------|--------|
| CIM XML | `export_to_cimxml` | `cython_pugixml` when available, else `python_lxml`. Choose with `engine=` |
| N-Quads | `export_to_nquads` | `polars` when installed, else `pandas`, which is slower. Choose with `engine=` |
| CSV | `export_to_csv` | polars for a polars DataFrame, else pandas |
| Arrow | `export_to_arrow` | none: it gives the four columns as a `pyarrow.Table` |
| Excel | `export_to_excel` | pandas. A polars DataFrame is converted first |
| NetworkX | `export_to_networkx` | pandas. A polars DataFrame is converted first. Not on DuckDB connections |

CIM XML, N-Quads, CSV and Excel are written to disk. With `export_to_memory=True` you get `BytesIO` objects with a `.name`
instead.

**DuckDB connections.** `con.export_to_nquads` with the polars engine reads the table in batches, so the table can be larger
than the memory. The pandas engine and all other formats load the whole table. `con.read_rdf(paths)` loads files into the
table one at a time, and `append=True` keeps the rows that are there.

## CIM XML Engines

| Engine | Requires | Speed |
|--------|----------|------|
| `cython_pugixml` | the compiled extension and pyarrow: `pip install triplets[arrow]` | about 8 times faster |
| `python_lxml` | lxml and pandas, always installed | the core engine |

Short names: `performance` and `pugixml` mean `cython_pugixml`, `lxml` and `pandas` mean `python_lxml`.

Both engines write the same data. Only the white space and the place of generated prefixes differ. A namespace without a
prefix gets one (`ns0`, `ns1`, …): `cython_pugixml` declares it on the root, `python_lxml` on the elements that use it.

How to build the compiled extension from source: [building.md](building.md#local-development-build).

### Names that the schema does not have

CIM XML uses the profiles that the header of the file declares. A class, KEY or enumeration value that they do not have is
undefined. N-Quads uses all profiles of the schema.

| | `export_to_cimxml` | `export_to_nquads` |
|---|---|---|
| `export_undefined` | `False` (default): left out. `True`: written | `True` (default): written. `False`: left out |
| `undefined_namespace` | the namespace of these names, `http://triplets#` by default | the same |

For CIM XML:

- Enumeration values that are left out are listed in one warning per file.
- If the schema has profiles and the header declares none of them, every name is undefined, and a warning says so.
- Without an `rdf_map` every name is undefined. All of them are written, with a warning.
- When undefined names are written, a class or KEY that is not an XML name (`My Class`, `1a`) raises `ValueError`.

An empty `undefined_namespace` raises `ValueError` in both formats when undefined names are written.

### Characters

Tab, line feed and carriage return in an ID or a VALUE are the same after reading the file again. In the `comment` a
carriage return becomes a line feed. XML cannot hold the other control characters, U+FFFE and U+FFFF. Both engines raise
`ValueError` for them, and `cython_pugixml` names the ID and the KEY.

### IDs and references

The schema gives the attribute and the `value_prefix` of each class and each reference KEY:

| In the table | In CIM XML |
|---|---|
| ID | attribute and `value_prefix` of the class: `rdf:ID="_<ID>"` or `rdf:about="urn:uuid:<ID>"` |
| ID of an undefined class, or with an enumeration value as `Type` | `rdf:about="urn:uuid:<ID>"` |
| ID that is a full IRI (`http://`, `https://`, `urn:`) | `rdf:about="<ID>"` |
| reference | `value_prefix` of the KEY: `rdf:resource="#_<VALUE>"` or `"urn:uuid:<VALUE>"` |
| reference that is a full IRI | `rdf:resource="<VALUE>"` |
| enumeration value | its namespace in the profiles of the file + VALUE |
| VALUE of an Association with `value_prefix` `""`, such as the NC `PropertyReference` keys | the same. If the profiles of the file do not have the name, its namespace in any profile |
| VALUE of a KEY with a full namespace as `value_prefix` (`http://…#`) | `value_prefix` + VALUE |

N-Quads and SPARQL use the same IRIs, but a bare ID or reference is always `urn:uuid:<ID>`, never `_` or `#_`. So the `ED1`
and `ED2` schemas give the same N-Quads.

### ID prefix

A class in your own schema can have an [ID prefix](terminology.md#prefixes): a full namespace as `value_prefix`, such as
`http://example.org/`. CIM XML then has ID prefix + ID as `rdf:about`, and the parsers read this IRI as the ID.
`export_to_nquads`, `sparql.query` and `shacl.validate` use the same IRI, so their results do not have the bare ID. To
compare them with your table, run `triplets.iri.absolute_ids(data, rdf_map)` on the table.

Limits:

- A reference under a KEY without this `value_prefix` stays `urn:uuid:<VALUE>`. In SPARQL and pyshacl it does not point to
  the object with the prefixed ID.
- An ID without its `Type` row in the table is written as `urn:uuid:<ID>`. Run `absolute_ids` before you filter the table.
- `export_to_nquads` writes a `pyarrow.RecordBatchReader` without ID prefixes. A DuckDB connection does get them. A
  `RecordBatchReader` needs the polars engine.

### CIM difference models

A [difference model](parsers.md#cim-difference-models) is three instances. `export_difference_model` writes them to one file:

```python
cgmes_tools.export_difference_model(difference, schemas.ENTSOE_CGMES_3_0_0_552_ED1)
```

It takes the other parameters of `export_to_cimxml` too. It raises `ValueError`, and writes no file, when:

- a header does not refer to removed or added statements, or the data does not have them
- an instance is no part of a difference model, such as a full model.

It calls `export_to_cimxml` with `nested_graphs=True`, which has no such check: an instance that another one refers to as a
named graph goes inside the file of this one. Use it for a model with your own
[`graph_keys`](parsers.md#cim-difference-models).

Without this option `export_to_cimxml` does not look for named graphs, and each instance is a file of its own. The files of
one model have the same name, so on disk only the last one is left. With an `rdf_map` that one is empty, as a named graph has
no header, unless `export_undefined=True`. The log has a warning for both.

An instance with a `Statements` object is written inside the property that refers to this object:
`<dm:forwardDifferences rdf:parseType="Statements">`. The `Statements` object is not written. It is the same for every KEY
that you added to [`graph_keys`](parsers.md#cim-difference-models). The file name and the profiles are those of the instance
with the header.

An object with the `Type` `Description` is written as `rdf:Description` with `rdf:about`:
`"#_<ID>"` with an `ED1` schema, `"urn:uuid:<ID>"` with an `ED2` schema. An object without a `Type` row, as `read_nquads`
gives it, is an `rdf:Description` too. These files are always written by `python_lxml`.

Limits:

- Each named graph needs its own `INSTANCE_ID`, as the parsers give it. If it has the one of the header, there is a warning
  in the log, and the statements are written next to the header.
- A named graph that a named graph refers to is not written.
- An instance with a `Statements` object that nothing refers to is exported like any other instance without a header.

### Datatypes and languages

- `datatypes=True` writes `rdf:datatype` on literals, from the `xsd:type` in the schema. `xsd:string` gets none. N-Quads
  has the datatypes whenever you give an `rdf_map`.
- A KEY with a [`language`](export_schemas.md#fixed-language-tag-language) in the schema gets `xml:lang="<tag>"`, with or
  without `datatypes=True`, and no `rdf:datatype`. In N-Quads it is `"text"@<tag>`.

### For contributors

Both engine modules have the function
`generate_xml(instance_data, rdf_map, namespace_map, class_KEY, export_undefined, comment, datatypes, undefined_namespace)`,
which gives `{"filename": str, "file": bytes}` for one instance. `export_to_cimxml` loads the schema once and calls the
`_generate_xml` of the engine for each instance. `cython_pugixml` reads pandas and polars data. For
`python_lxml`, polars data is converted to pandas first.

## Excel and CSV File Names

| Function | Default | `single_file=True` |
|---|---|---|
| `export_to_excel` | `<label>.xlsx` for each instance, one sheet per class | `export.xlsx`, or the name in `filename=` |
| `export_to_csv` | `<label>_<Class>.csv` for each instance and class | `export_<Class>.csv`, or the name in `base_filename=` |

`<label>` is the source file name without its extension: the `label` of the first `Distribution` object of the instance,
else of the first object without a `Type` row. CIM XML files get their name from it too. An instance without such a
`label` gets a new UUID as its name. In Excel and CSV each instance of a [difference model](parsers.md#cim-difference-models)
has its own files, those of the named graphs with the KEY in the name: `EQ_diff.xlsx`, `EQ_diff_forwardDifferences.xlsx`.

The files go to `path` (`export_base_path` for CIM XML), and a directory in the `label` is kept under it. Missing
directories are created. **An absolute `label` ignores `path`.** A file parsed as `/data/x.xml` is exported to `/data/`, and
CIM XML with `export_type="xml_per_instance"` then replaces the source file. To write somewhere else, change the `label`.

Rows of an object without a `Type` row are left out:

| | `export_to_excel` | `export_to_csv` |
|---|---|---|
| an instance without a `Type` row | no file, and a warning with its `INSTANCE_ID` | no file |
| no object at all has a `Type` | a warning, returns `[]`, or `None` with `single_file=True` | a warning, returns `[]` |

Without the column `INSTANCE_ID` both need `single_file=True`, else they raise `ValueError`.

## Instances with the Same File Name

Two instances can get the same file name: `TP.xml` from two zips, or `TP.xml` and `TP.rdf`, which are both `TP.xlsx`. On
disk the last one replaces the others, and in a zip a reader finds only the last one. The export logs a warning with the
file names and the INSTANCE_IDs. To keep all files:

- give the `Distribution` objects different `label` values before the export, or
- use `export_to_memory=True`, which returns every file. This does not help inside the one zip of
  `XML_PER_INSTANCE_ZIP_PER_ALL`.

## Debug Output

The CIM XML export follows the Python logging level. At `DEBUG` it logs the time of each step. `python_lxml` also logs each
class and KEY that it leaves out:

```python
import logging

logging.basicConfig()
logging.getLogger("triplets.export").setLevel(logging.DEBUG)
```

## Call Sequence (CIM XML)

```
data.export_to_cimxml(rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1)
|
'-> export.export_to_cimxml(data, engine="auto")
    |
    |-> get_cimxml_engine("auto")      # cython_pugixml, else python_lxml
    |
    |-> split_instances(data)          # one XML file per INSTANCE_ID; nested_graphs=True: _nest_graphs(data)
    |
    |-> for each instance: engine._generate_xml(instance, rdf_map, ...)
    |       |
    |       |-> cimxml_utils.resolve_instance_config()
    |       |   |-> file name: label of the Distribution object, or a new UUID
    |       |   |-> profiles: all that the header declares, merged
    |       |   |   (Model.messageType, keyword, Model.profile, conformsTo)
    |       |   '-> prefixes: namespace_map=, else the NamespaceMap object, else the schema
    |       |
    |       |  python_lxml                     cython_pugixml
    |       |  -----------                     --------------
    |       |  lxml elements, row by row       Arrow columns -> pugixml (C++)
    |       |
    |       '-> {"filename": ..., "file": ...}
    |
    '-> files per export_type:
        |-> XML_PER_INSTANCE             -> one XML file per instance
        |-> XML_PER_INSTANCE_ZIP_PER_ALL -> all XML files in one zip, global_zip_filename="Export.zip"
        '-> XML_PER_INSTANCE_ZIP_PER_XML -> one zip per XML file (default)
```

Any other `export_type` raises `ValueError`, and so does a table without one of the four columns.

## File Layout

```
triplets/export/
|-- __init__.py                # export_to_cimxml(), export_to_csv(), export_to_nquads(), export_to_arrow(), ExportType
|-- files.py                   # writes the files: in memory, zip, disk; the CSV files for both CSV engines
|-- cimxml_utils.py            # file name, profiles and prefixes of an instance, for both CIM XML engines
|-- cimxml_pandas.py           # CIM XML with lxml
|-- cimxml_pugixml.py          # CIM XML with the compiled extension
|-- cimxml_cython_pugixml.pyx  # the extension: Arrow -> pugixml (C++) -> XML
|-- csv_pandas.py              # CSV with pandas
|-- csv_polars.py              # CSV with polars
|-- nquads_utils.py            # N-Quads terms
|-- nquads_pandas.py           # N-Quads with pandas
|-- nquads_polars.py           # N-Quads with polars
|-- excel_pandas.py            # Excel with openpyxl
'-- networkx_pandas.py         # NetworkX graph
```

How engine files are named: [Development Notes](development.md#engine-file-names).

## Usage

```python
import pandas
import triplets
from triplets.export_schema import schemas

data = pandas.read_RDF(["grid.zip"])

# CIM XML, with the fastest engine that is available
files = data.export_to_cimxml(
    rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1,
    export_type="xml_per_instance",
    export_to_memory=True,
)

# choose the engine. Without export_to_memory the files go to export_base_path, by default the current directory
files = data.export_to_cimxml(rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1, engine="python_lxml")
files = data.export_to_cimxml(rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1, engine="cython_pugixml")

# N-Quads. The schema gives the namespaces and datatypes
data.export_to_nquads("grid.nq", rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED2)

# CIM XML with rdf:datatype
files = data.export_to_cimxml(rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1, datatypes=True)

# Arrow: a pyarrow.Table with ID, KEY, VALUE, INSTANCE_ID
table = data.export_to_arrow()

# other formats
data.export_to_csv(export_to_memory=True)
data.export_to_excel(export_to_memory=True)
graph = data.export_to_networkx()

# the same functions on .triplets (pandas and polars)
data.triplets.export_to_cimxml(rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1)

import duckdb
con = duckdb.connect()
con.read_rdf(["grid.zip"])
con.export_to_nquads("grid.nq")
con.triplets.export_to_csv(export_to_memory=True)
```
