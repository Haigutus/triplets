# Parsers

<!-- For contributors: edit this file. docs/source/guides/parsers.md includes it in the published docs. -->

## Engines

Three engines read CIM RDF/XML. `engine="auto"` uses the first one in this table that is available:

| Engine | Requires | Speed |
|--------|----------|-------|
| `cython_pugixml_arrow` | the compiled extension and pyarrow: `pip install triplets[arrow]` | about 10 times faster |
| `python_lxml_arrow` | pyarrow: `pip install triplets[arrow]` | same as below |
| `python_lxml_pandas` | lxml and pandas, always installed | the core engine |

Short names: `performance` and `pugixml` mean `cython_pugixml_arrow`, `native` means `python_lxml_pandas`.

All engines give the same rows. The compiled engine has these limits:

- It does not support `local_resources=False`, see [Options](#options).
- Inside a value, it drops white space that stands alone between two comments, CDATA sections or processing
  instructions. The python engines keep it.
- It needs a file object with a `seek` method.
- It passes a file that declares entities in its DTD to `python_lxml_arrow`.

Each engine module has a function `load_rdf_to_dataframe(path_or_fileobject, …)` that reads one file.

How to build the compiled extension from source: [building.md](building.md#local-development-build).

## Turtle, TriG, N-Triples and N-Quads

`parse()`, `pandas.read_RDF`, `polars.read_rdf`, `parse_batches()` and DuckDB's `con.read_rdf` also read files that end in
`.ttl`, `.trig`, `.nt` or `.nq`, also from a zip and together with RDF/XML files:

```python
import pandas
import triplets

data = pandas.read_RDF(["EQ.xml", "SSH.ttl", "models.trig"])
```

They give the same rows and names as RDF/XML. [serd](https://github.com/drobilla/serd) reads them, in the compiled extension:
it needs `pip install triplets[arrow]`, and without it `parse()` raises `ImportError`. `engine=` chooses the engine for the
RDF/XML files only. A wrong file raises `ValueError` with its name, and with the line and the column when the syntax of
Turtle, TriG or N-Triples is wrong. An IRI with a space is an error, and so is a file with blank nodes named both as `_:b1`
and as `_:B1`.

**Each graph with statements is one instance**, with its own `INSTANCE_ID` and [metadata rows](#metadata-rows), as if it came
from its own file:

```turtle
<urn:uuid:catalog> cim:Catalog.model <urn:uuid:model-1> .
GRAPH <urn:uuid:model-1> { <urn:uuid:line> cim:ACLineSegment.r 2 }
```

| ID | KEY | VALUE | INSTANCE_ID |
|---|---|---|---|
| `catalog` | `Catalog.model` | `model-1` | `i0` |
| `model-1` | `Type` | `Graph` | `i1` |
| `line` | `ACLineSegment.r` | `2` | `i1` |

The name of a graph is the ID of an object in this graph, so a reference to the graph finds it. Its `Type` is `Graph`, or what
the graph states: a graph with the name of its header has the object `FullModel`, and no row is added.

A [CIM difference model](#cim-difference-models) can be one file with a graph for each of its KEYs, or have its graphs in
separate files. `cgmes_tools.apply_difference_model` and the CIM XML export use it like one from CIM XML.

- Every `rdf:type` is the KEY `Type`. These formats have no element name, so an object with two types has two `Type` rows
  (see [Types](#types-type-vs-rdftype)). An object without `rdf:type` has no `Type` row. In CIM XML the same object is an
  `rdf:Description`, with the VALUE `Description`.
- A reference to an `http://…#…` IRI stays whole, so it finds its object, when the IRI is an ID in the same file, is the name
  of a graph, or has the form `http://…#_…`. CIM XML always takes the part after the `#`.
- A converter can write the `#_<ID>` of a CIM XML file as `http://base#_<ID>`. Such an ID stays whole and does not match the
  `<ID>` of another file. Convert to `urn:uuid:<ID>`, or write `<#_<ID>>` in a file without `@base`: with one it is the same
  as `http://base#_<ID>`.
- A `%XX` in an IRI stays as written, as in CIM XML. `read_nquads` reads `%20` as a space.
- A graph without statements is not read, so a reference to it finds nothing. When a header refers to such a graph with
  `reverseDifferences` or `forwardDifferences`, `cgmes_tools.apply_difference_model` leaves this difference model out, with a
  warning. For a difference model without removed statements leave out the KEY.
- `read_nquads` is the reverse of `export_to_nquads`: it takes the name of the graph as `INSTANCE_ID` and adds no rows.
- An ID that is a blank node gets a new name in each parse, so blank nodes of two files are never the same.
- `context=True` of `parse()`, `pandas.read_RDF` and `polars.read_rdf` adds the column `CONTEXT` with what the text of a VALUE does not tell: `rdf_value_kind` (`iri`, `blank` or
  `literal`), `rdf_datatype` and `rdf_language`. It is empty for the rows that the parser adds, and for RDF/XML files. The
  exports do not use it.

## Streaming — `parse_batches()`

`parse_batches(paths, engine="auto", ...)` returns a `pyarrow.RecordBatchReader` with one batch per file. A file is
parsed when you read its batch, so the whole dataset is never in memory. DuckDB's `con.read_rdf(...)` uses it.

- All four columns are plain strings. There is no `categorical_columns` and no `string_type`.
- It needs one of the two arrow engines. With `python_lxml_pandas` it raises `ValueError`.
- `max_workers=n` parses up to `n` files ahead, in file order. At most `n + 1` batches are in memory.

`iter_all_xml()` gives the RDF/XML files one at a time, and reads a zip member only when it is needed. `find_all_xml()`
gives all of them as a list. `suffixes=triplets.parser.RDF_SUFFIXES` also finds the Turtle, TriG, N-Triples and N-Quads files. A zip member is a `BytesIO` with `.name` (its name in the zip) and `.container` (the file name of
the zip).

## Metadata rows

The parser adds two objects to every instance: a file, or a named graph. An instance from a named graph of TriG or N-Quads
also gets the object `Graph`.

| Type | KEY | VALUE |
|---|---|---|
| `Distribution` | `label` | the path as you gave it, the `.name` of a file object, or the name of a zip member inside the zip |
| `Distribution` | `fileName` | the file name: `label` after its last `/` or `\`. `/data/models/x.xml` gives `x.xml` |
| `Distribution` | `belongsToContainer` | only for a file from a zip: the file name of the zip, by the same rule. For a zip inside a zip, the inner one |
| `NamespaceMap` | a prefix of the root element or of the Turtle file, `""` for the default namespace | its namespace |
| `NamespaceMap` | `xml_base` | the `xml:base` of the root element, only if it is an absolute IRI. The last `@base` of a Turtle file |
| `Graph` | | only the `Type` row. Its ID is the name of the graph. Not added if the graph states a `Type` for this ID |

`fileName` and `belongsToContainer` stay the same when `update_filename_from_FullModel` changes the `label`.

`Distribution` and `NamespaceMap` get new IDs in every parse. The objects are not part of the model. A `Graph` object is, if
something refers to it or if it has other statements:

| Where | What happens to them |
|---|---|
| CIM XML export | written only with `export_undefined=True` or without an `rdf_map`. The `""` row is never written: it is the `xmlns` of the root element |
| `cim-diff`, `cim-spreadsheet` | left out. `--keep-metadata` keeps them |
| `content_hash` | left out, and the headers `FullModel`, `DifferenceModel` and `DifferenceSet` and the object `Statements` too, unless you change `ignore_types` |
| SHACL validation | left out |
| N-Quads export, SPARQL | kept, with names in the `undefined_namespace`, such as `http://triplets#belongsToContainer` |

## CIM difference models

A CIM difference model has two properties in its header with objects inside them, not a value: `dm:reverseDifferences`, the
statements that were removed, and `dm:forwardDifferences`, the statements that were added. `dm:preconditions` can be a
third.

The file is read as three instances, each with its own `INSTANCE_ID` and [metadata rows](#metadata-rows): the header, the
removed statements and the added statements. The instance of a property has a `Statements` object, which stands for all
statements of this instance. The property in the header refers to it by its ID:

| ID | KEY | VALUE | INSTANCE_ID |
|---|---|---|---|
| `05edbf91` | `Type` | `DifferenceModel` | `i0` |
| `05edbf91` | `Model.Supersedes` | `52a409c9` | `i0` |
| `05edbf91` | `reverseDifferences` | `h1` | `i0` |
| `05edbf91` | `forwardDifferences` | `h2` | `i0` |
| `h1` | `Type` | `Statements` | `i1` |
| `fc908c16` | `Type` | `Description` | `i1` |
| `fc908c16` | `AnalogLimit.value` | `99` | `i1` |
| `h2` | `Type` | `Statements` | `i2` |
| `fc908c16` | `Type` | `Description` | `i2` |
| `fc908c16` | `AnalogLimit.value` | `100` | `i2` |

- `Statements` is the class of these properties in the RDFS of the headers. The file has no such object, so its ID is new in
  each parse. `cim-diff` and `content_hash` leave it out. `content_hash` still has the row that refers to it, if this row is
  not in the header of a difference model: add the class of your object to `ignore_types`.
- `Description` is the `Type` of an `rdf:Description`: the file does not say the class of the object.
- An empty property is an instance with the `Statements` object only.
- An object next to the header, outside these properties, is in the instance of the header.

The KEY decides which properties are read like this, not `rdf:parseType="Statements"`: the CGMES 2.4.15 files of ENTSO-E
write it without the `rdf` prefix. The option `graph_keys` has the list. Its default is `triplets.parser.GRAPH_KEYS`, the
KEYs of CGMES and of the network codes. To add your own:

```python
import pandas
import triplets
from triplets.parser import GRAPH_KEYS

data = pandas.read_RDF("model.xml", graph_keys=[*GRAPH_KEYS, "myGraph"])
```

A KEY is the name without its prefix. The property is one of an object of the file, it is not inside another named graph. A
property with a text or a reference is read as always. The objects inside a property that is not in the list are not read,
so keep `GRAPH_KEYS` for difference models.

A KEY that you add is read and [written](exports.md#cim-difference-models) like the others. `apply_difference_model` and
`rollback_difference_model` use only the KEYs of `GRAPH_KEYS`.

How to apply, roll back and make difference models: [difference_models.md](difference_models.md).

## Persistent instance IDs

`INSTANCE_ID` names one parsed file, or one named graph: of a [CIM difference model](#cim-difference-models), or of a
[TriG or N-Quads file](#turtle-trig-n-triples-and-n-quads). It is on
every row of the file, on the validation findings, and it is the graph name in N-Quads and SPARQL.

### Why a parse gives random IDs

Every parse gives each file a new random UUID, so the same file read twice gets two IDs. Other IDs can be the same for two
files, and then their rows become one instance:

- **Header ID** (`rdf:about` of `md:FullModel` or `dcat:Dataset`): different files can have the same one, for example a
  network code file and a grid situation file.
- **File name**: two folders or zips can hold the same name.
- **Hash of the content**: two copies of a file have the same one. It also has to read every row.

The file name is in the `label` row. `enrich` and the SARIF export take it from there.

### Keep an ID you already have

- `export_to_nquads` writes `INSTANCE_ID` as the graph name, and `read_nquads` reads it back.
- `tableview_to_triplets` and `update_triplets_from_tableview` take `instance_id=`.

### Persistent IDs for a use case

Replace the `INSTANCE_ID` column after parsing. Nothing in triplets needs the ID from the parse. The short form uses the
header ID of each file:

```python
import pandas
import triplets

paths = ["EQ.xml", "SSH.xml"]
data = pandas.read_RDF(paths)

headers = data.query("KEY == 'Type' and VALUE in ['FullModel', 'Dataset']")
new_id = dict(zip(headers["INSTANCE_ID"], headers["ID"]))   # random ID -> header ID
assert len(set(new_id.values())) == len(new_id), "header IDs are reused"
data["INSTANCE_ID"] = data["INSTANCE_ID"].map(new_id)
```

An instance without such a header gets no ID here: a file without one, and the three instances of a difference model.
Add `.fillna(data["INSTANCE_ID"])` to keep their random ones. Other rules work the same way, with a dict from the random
ID to the new one:

| Use case | Rule | Same ID when | Watch out |
|---|---|---|---|
| Graph per model in a store: loading it again replaces the graph | header ID | the header ID is the same | files with the same header ID become one instance |
| Graph per model version, also when header IDs are reused | hash of the header object | the header rows are the same (profile, version, scenario time, created) | any change in the header gives a new ID |
| Compare the validation results of two runs | hash of the content (no header, no parser metadata) | the content is the same | any change gives a new ID; two copies of a file become one instance |
| Follow one file while it is edited | file label | the path as given is the same | a moved file gets a new ID |

A named graph of a difference model has the label of its file and no header, and its `Statements` object has a new ID in
each parse. For it make the ID from the header ID of the file and the KEY that refers to it, such as `forwardDifferences`.

With every rule, check that no two instances get the same ID:

```python
import hashlib
import uuid

import pandas
import triplets

paths = ["EQ.xml", "SSH.xml"]
data = pandas.read_RDF(paths)
data["INSTANCE_ID"] = data["INSTANCE_ID"].astype(str)
types = data.loc[data["KEY"] == "Type", ["INSTANCE_ID", "ID", "VALUE"]]
headers = types.loc[types["VALUE"].isin(["FullModel", "Dataset"]), ["INSTANCE_ID", "ID"]]
metadata = types.loc[types["VALUE"].isin(["FullModel", "Dataset", "Distribution", "NamespaceMap"]),
                     ["INSTANCE_ID", "ID"]]
distributions = types.loc[types["VALUE"] == "Distribution", ["INSTANCE_ID", "ID"]]


def rows_of(objects, inside=True):
    """Rows of each instance's own *objects*, or (inside=False) all its other rows."""
    hit = data.merge(objects.assign(hit=True), on=["INSTANCE_ID", "ID"], how="left")["hit"].notna()
    return data[hit.to_numpy() == inside]


def digest(rows):
    """Name-based UUID of the rows, independent of row order and library version."""
    lines = sorted(rows["ID"].astype(str) + "\t" + rows["KEY"].astype(str) + "\t" + rows["VALUE"].astype(str))
    return str(uuid.uuid5(uuid.NAMESPACE_URL, hashlib.sha256("\n".join(lines).encode()).hexdigest()))


labels = rows_of(distributions).query("KEY == 'label'")
by_header_id = dict(zip(headers["INSTANCE_ID"], headers["ID"]))
by_header = {instance: digest(rows) for instance, rows in rows_of(headers).groupby("INSTANCE_ID")}
by_content = {instance: digest(rows) for instance, rows in rows_of(metadata, inside=False).groupby("INSTANCE_ID")}
by_label = {instance: str(uuid.uuid5(uuid.NAMESPACE_URL, label))
            for instance, label in zip(labels["INSTANCE_ID"], labels["VALUE"])}

persistent = by_content
if len(set(persistent.values())) < len(persistent):
    raise ValueError("two instances would get one INSTANCE_ID")
data["INSTANCE_ID"] = data["INSTANCE_ID"].map(persistent).fillna(data["INSTANCE_ID"])
```

An instance without an ID from the rule (no header, no label) keeps its ID from the parse. Do not use `content_hash()` in
place of `digest`: its value changes with the engine and the library version.

## String layout — `parse(..., string_type=...)`

`string_type` chooses the Arrow type of the string columns:

| `string_type` | Arrow type |
|---|---|
| `"auto"` (default) | `string_view` for `return_type="polars"`: polars takes it without a copy. Else `utf8` |
| `"utf8"` | `string`, with 32-bit offsets |
| `"large_utf8"` | `large_string`, with 64-bit offsets |
| `"string_view"` | `string_view`. Without pyarrow 16 or newer it raises `ValueError` |

It applies to every column that is not in `categorical_columns`: by default ID and VALUE. The columns in
`categorical_columns` are dictionary columns. `python_lxml_pandas` ignores `string_type`.

## Call Sequence

```
pandas.read_RDF([paths])
|
'-> parser.parse(paths, engine="auto")
    |
    |-> get_engine("auto")
    |   cython_pugixml_arrow, else python_lxml_arrow, else python_lxml_pandas
    |
    |-> find_all_xml(paths)            # the files, also those inside zips
    |
    |-> for each file: engine.load_rdf_to_dataframe(file)
    |       |
    |       |  python_lxml_pandas          python_lxml_arrow          cython_pugixml_arrow
    |       |  -----------------           -----------------          --------------------
    |       |  lxml parse                  lxml parse                 pugixml parse (C++)
    |       |  read_cimrdf_xml() rows      read_cimrdf_xml() rows     rows in C++
    |       |  pandas.DataFrame            pyarrow.RecordBatch        pyarrow.RecordBatch
    |
    |-> for each .ttl, .trig, .nt, .nq: turtle.load_rdf_to_dataframe(file)
    |       serd (C) -> columns with full IRIs -> the short names of triplets.iri -> pyarrow.RecordBatch
    |
    |-> join the files into one table
    |-> encode categorical_columns     # pandas: category, arrow: dictionary
    |
    '-> convert to return_type        # pandas.DataFrame, polars.DataFrame or pyarrow.Table
```

What `parse()` does with each source:

| Source | Result |
|---|---|
| a path or file object with a name that ends in `.xml`, `.rdf`, `.owl` (RDF/XML), `.ttl`, `.trig`, `.nt` or `.nq` (upper or lower case) | parsed. A file that is not well-formed raises an error |
| `.zip` | every member with one of these endings is parsed, also in a zip inside the zip. Other members are skipped |
| an `.owl` member of a zip that is not RDF/XML, such as Turtle | skipped with a warning |
| a missing file, a file that is not a zip, another ending, a file object without a `.name` | skipped with a warning |
| no file left | an empty result and a warning |

## File Layout

```
triplets/parser/
|-- __init__.py              # parse(), parse_batches(), get_engine(), read_rdf
|-- utils.py                 # iter_all_xml, find_all_xml; read_cimrdf_xml and iter_rdf_rows: XML -> rows, for both lxml engines
|-- nquads.py                # read_nquads: N-Quads / N-Triples -> triplets
|-- turtle.py                # Turtle, TriG, N-Triples, N-Quads -> pyarrow.RecordBatch; the reader of the SHACL shapes
|-- cython_serd_arrow.pyx    # serd (C) -> pyarrow.RecordBatch with full IRIs
|-- python_rdflib.py         # rdflib -> the same table, for SHACL shapes
|-- python_lxml_pandas.py    # lxml -> pandas.DataFrame
|-- python_lxml_arrow.py     # lxml -> pyarrow.RecordBatch
'-- cython_pugixml_arrow.pyx # pugixml (C++) -> pyarrow.RecordBatch
```

How engine files are named: [Development Notes](development.md#engine-file-names).

## Usage

```python
import pandas
import polars
import triplets

# the fastest engine that is available
data = pandas.read_RDF(["grid_EQ.xml", "data.zip"])

# choose the engine
path = "grid_EQ.xml"
data = pandas.read_RDF(path, engine="python_lxml_pandas")
data = pandas.read_RDF(path, engine="python_lxml_arrow")
data = pandas.read_RDF(path, engine="cython_pugixml_arrow")

# polars DataFrame
data = polars.read_rdf(["grid_EQ.xml"])

# choose what you get
table = triplets.parser.parse(path, return_type="arrow")
data = triplets.parser.parse(path, return_type="polars")
```

## The ID / KEY / VALUE contract

All engines write the same short names. `triplets.iri` has one function for each rule:

| Column | Holds | Rule |
|---|---|---|
| `ID` | bare UUID or name | `local_id`: removes one of `urn:uuid:`, `#_`, `#`, `_` from the start. So `rdf:resource="#x"` refers to `rdf:ID="x"` |
| `KEY` | `Class.attribute` or `Type` | the element name without its namespace. In N-Quads and SPARQL `local_key`: `dcterms:issued` gives `issued` |
| `VALUE` of `Type` | class, such as `Breaker` | the element name without its namespace |
| `VALUE`, reference | ID, or an enumeration value such as `PhaseCode.ABC` | `local_value`: the ID rule. Then an `http(s)` IRI with `#` keeps only the part after its last `#` or `/`. Other IRIs stay whole, also one that ends in `#` or `/` |
| `VALUE`, literal | the text | unchanged. An empty element gives `""` |
| `INSTANCE_ID` | bare UUID | new for each file (or [named graph](#cim-difference-models)) and each parse, see [Persistent instance IDs](#persistent-instance-ids) |

N-Quads, SPARQL and SHACL reports use full IRIs, made with the export schema: see
[terminology.md](terminology.md#local-and-absolute). They write a character that an IRI cannot hold as `%XX` (`a b` becomes
`urn:uuid:a%20b`), and `read_nquads` and SPARQL change it back.

### Types: `Type` vs `rdf:type`

RDF/XML can give the type of an object in two ways. They get two different KEYs:

```xml
<cim:Breaker rdf:about="urn:uuid:b1">                         <!-- the element name -->
  <rdf:type rdf:resource="http://iec.ch/TC57/CIM100#Switch"/>  <!-- a child element -->
</cim:Breaker>
<rdf:Description rdf:about="urn:uuid:d1">                     <!-- no type in the element name -->
  <rdf:type rdf:resource="http://www.w3.org/2002/07/owl#Ontology"/>
</rdf:Description>
```

| KEY | Meaning | CIM XML export | N-Quads, SPARQL |
|---|---|---|---|
| `Type` | the element name. CIM data has one per object | the element name (`<cim:Breaker …>`) | `rdf:type` with the IRI of the class |
| `Type` with the VALUE `Description` | an `rdf:Description` element: not a class | `<rdf:Description …>` in a difference model or with `export_undefined=True`, else left out | no `rdf:type` |
| `type` | an `rdf:type` child element | see [Known limitations](#known-limitations) | see [Known limitations](#known-limitations) |

- N-Quads has only `rdf:type`. `read_nquads(type_key=…)` chooses the KEY for it: `"Type"` (default) or
  another name such as `"type"`, for objects with several types.
- `filter_triplets_by_type`, `filter_triplets_by_value` and `type_tableview` (pandas and polars) also take `type_key`.
  `export_to_cimxml` calls it `class_KEY`.

### Known limitations

- **A KEY has no namespace**, also with `local_resources=False`. `rdf:type` and `dcterms:type` are both the KEY
  `type`. The exports write a `type` row as `dcterms:type` with a bundled schema, and as `http://triplets#type` without a
  schema. They never write an `rdf:type` child element.
- **CIM XML has no `%XX` escapes.** The export writes `rdf:resource="urn:uuid:a b"`, and the parsers read `#_a%20b` as
  `a%20b`.
- **`read_nquads` reads `%20` as a space**, also when the ID or reference had the text `%20` before the export.
- **`http(s)` IRIs as IDs do not join in CIM XML.** `rdf:about="http://x#L1"` gives the ID `http://x#L1`, but
  `rdf:resource="http://x#L1"` gives the VALUE `L1`. `read_nquads` and SPARQL `CONSTRUCT` keep the reference whole when an
  object with this ID is in the same data, or when it has the form `http://…#_…`.
- **The parsers do not use a schema.** They read `http://iec.ch/TC57/CIM100#RotatingMachine.p` as `RotatingMachine.p`. The
  exports put a namespace back only under a KEY that the schema has as an enumeration, or as an Association with
  `value_prefix` `""`.
- **Blank nodes are not supported.** `read_nquads` reads `_:b0` as the ID `b0`, which is exported as `<urn:uuid:b0>`. With
  `local_resources=False` an `rdf:nodeID` stays as written.
- **`read_nquads` drops datatypes and language tags.** The table holds only text. The exports write them again from the schema.
- **`undefined_namespace` has two defaults**, one for the exports and one for SPARQL and SHACL: see
  [terminology.md](terminology.md#prefixes).

## Options

`parse()`, `pandas.read_RDF` and `polars.read_rdf` take:

| Option | Default | Meaning |
|---|---|---|
| `engine` | `"auto"` | for RDF/XML, see [Engines](#engines) |
| `return_type` | `"pandas"` | `"pandas"`, `"polars"` or `"arrow"`. For `polars.read_rdf` the default is `"polars"` |
| `local_resources` | `True` | `True`: short IDs and VALUEs. Filter an enumeration with `ControlAreaTypeKind.Interchange`, not with the full IRI. `False`: full IRIs, see below |
| `default_base` | `"http://triplets#"` | the base for `local_resources=False` when the file has no absolute `xml:base` |
| `categorical_columns` | `("INSTANCE_ID", "KEY")` | columns to encode, which saves memory. `None`: no column. The other columns are plain strings, on every engine |
| `string_type` | `"auto"` | see [String layout](#string-layout--parse-string_type) |
| `max_workers` | `None` | number of threads. Each thread parses one file and has it in memory. The lxml engines gain little: they make the rows in Python |
| `graph_keys` | `GRAPH_KEYS` | the KEYs with objects inside them, each read as its own instance, see [CIM difference models](#cim-difference-models) |
| `context` | `False` | `True`: add the column `CONTEXT`, see [Turtle, TriG, N-Triples and N-Quads](#turtle-trig-n-triples-and-n-quads) |

**`local_resources=False`** gives full IRIs for IDs and references, for example to read an RDFS schema. The base is the
absolute `xml:base` of the file, else `default_base`, never the path of the file. With `http://iec.ch/TC57/CIM100`,
`rdf:about="#ACLineSegment"` becomes `http://iec.ch/TC57/CIM100#ACLineSegment`. The compiled engine raises `ValueError`, also
when `"auto"` chooses it: use `engine="python_lxml_pandas"` or `"python_lxml_arrow"`.

**`groupby("INSTANCE_ID")`** on a filtered pandas DataFrame also gives an empty group for each instance that you filtered out,
when an arrow engine parsed it. `observed=True` does not help. Do one of these:

- skip the empty groups: `if len(frame)`
- group by text: `data["INSTANCE_ID"].astype(str)`
- parse with `categorical_columns=("KEY",)`

## Debug Output

The parser follows the Python logging level. At `DEBUG` it logs the files it finds and the time of each step:

```python
import logging

import pandas
import triplets

logging.basicConfig(level=logging.DEBUG)

data = pandas.read_RDF(["grid_EQ.xml"])
```

```
DEBUG:triplets.parser.utils:Added: grid_EQ.xml
DEBUG:triplets.parser.cython_pugixml_arrow:[grid_EQ.xml] XML parse: 0.052 s
```

The python engines log the times as `triplets.parser.utils`. The engine is logged only when you give `engine=`.
`triplets.engines()` shows what `"auto"` chooses.
