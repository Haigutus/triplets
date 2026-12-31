# SPARQL

`sparql.query(data, query_string)` runs a SPARQL query on a pandas or polars DataFrame, an arrow table or a DuckDB
connection. DataFrames and connections have the same function: `data.sparql.query(query_string)`.

On a DuckDB connection it reads the table of the connection. It has no `table=` option: choose another table with
`set_triplets_table(...)`.

## Status & known limitations

- **`SELECT` returns text**, for numbers and dates too. Convert the columns yourself.
- **Give `rdf_map` to compare, sort or add numbers and dates.** Without it they are text inside the query: `"10"` sorts
  before `"9"`, and `FILTER(?length > 5)` gives no rows, or all rows with rdflib. With `rdf_map` a number or a dateTime can
  come back in another form: `007` as `7`, `9` as `9.0`, or `2020-06-01T00:00:00Z` as `2020-06-01T00:00:00+00:00` (rdflib).
- **Names that `rdf_map` does not have are in the CIM100 namespace.** Without `rdf_map` that is all names. For CGMES 2.4.15
  data, give `rdf_map` or `undefined_namespace="http://iec.ch/TC57/2013/CIM-schema-cim16#"`.
- A query can only read: `INSERT` and `DELETE` raise an error.
- Loaded data stays in memory: see [Loaded data](#loaded-data).
- The engines differ in some cases: see [Behavioral caveats](#behavioral-caveats). For how values are written to RDF and
  read back, see [Known limitations](parsers.md#known-limitations).

## Engines

| Engine | Install | Choose it for |
|--------|------|----------|
| `qlever` | build it from source: [building.md](building.md) | the fastest queries on large data. It is in no package |
| `oxigraph` | `pip install triplets[oxigraph]` | fast queries with `pip` alone |
| `rdflib` | `pip install triplets[sparql]` | small data, and queries that the other two reject. It is the slowest |

`engine="auto"` (the default) takes the first one in this table that is installed. `performance` is another name for
`qlever`, and `reference` for `rdflib`. An engine that is not installed raises `ImportError`.

A query that an engine rejects is not tried on another engine. qlever and oxigraph reject some queries that rdflib runs, for
example a `SELECT` variable that is not in `GROUP BY`.

`triplets.sparql.register_engine(name, module)` adds your own engine. The module needs a function `query` with the parameters
of `sparql.query`, without `engine`. It gets `terms` only when that is `True`.

### Loaded data

The first query loads the data into the engine. Later queries use it again when the rows, the `rdf_map` and the
`undefined_namespace` are the same. The order of the rows can differ. A file that you parse again has a new INSTANCE_ID, so it
is loaded again. The same rows in pandas and in polars are loaded twice.

oxigraph also loads the rows again for each `data_scope`, and for the first query with `GRAPH` or `FROM`. These queries need
the graph of each instance, which take about twice the time and memory. qlever and rdflib load the data once for all of them.

- **`data_unchanged=True`**: each query first reads all rows to see if they changed. For a small query this takes most of the
  time. The option skips it: you promise that `data` and the `rdf_map` dict are not changed after the last query. If they are,
  the result comes from the old data. A new DataFrame is read once. A polars LazyFrame and an `rdf_map` file are read every
  time.
- **Memory**: loaded data stays in memory until the process ends. `triplets.clear_caches()` removes all of it,
  and the compiled SHACL shapes. `with triplets.cache_scope():` removes what was loaded inside the block.
- **Disk**: qlever writes its index files to `triplets-qlever` in the temporary directory, or in `$TRIPLETS_QLEVER_DIR`. The
  next process uses them again. `clear_caches` does not remove them: delete the directory yourself. With
  `TRIPLETS_QLEVER_DIR=/dev/shm` they are in memory.
- **Threads**: queries in several threads run in parallel on qlever and oxigraph, not on rdflib.

## Result Structure

| Query | Returns | Content |
|------------|---------|-----------|
| `SELECT` | DataFrame | one column for each variable: `?name` gives the column `name`. IRIs are complete: `urn:uuid:…`, `http://iec.ch/TC57/CIM100#Breaker`. A space in an ID is `%20`. An unbound variable is null |
| `ASK` | `bool` | `True` or `False` |
| `CONSTRUCT`, `DESCRIBE` | triplets | a DataFrame `[ID, KEY, VALUE, INSTANCE_ID]`, in the same form as parsed data. `INSTANCE_ID` is empty |

In `CONSTRUCT` and `DESCRIBE` results, `ID` has no `urn:uuid:`, `KEY` is the local name, and `rdf:type` is `Type`. A `VALUE`
that is an `http` IRI with a `#` loses its namespace. It stays complete when it is also an `ID` in the same result.

The rows have no fixed order without `ORDER BY`.

With `terms=True` the values of a `SELECT` show what they are: `<iri>`, `"text"`, `"1.5"^^<datatype>`, `"text"@en`. An
unbound variable is still null, an empty text is `""`.

`return_type` chooses the DataFrame:

| `return_type` | Result |
|---------------|--------|
| `"auto"` (default) | polars for polars data, pandas for all other data |
| `"pandas"` | `pandas.DataFrame`. With qlever its columns are Arrow columns |
| `"polars"` | `polars.DataFrame` |
| `"arrow"` | `pyarrow.Table` |

## Usage

```python
import pandas
import triplets
from triplets.export_schema import schemas

data = pandas.read_RDF(["grid.zip"])

PREFIXES = """
PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
PREFIX cim: <http://iec.ch/TC57/CIM100#>
"""

# SELECT -> DataFrame, one column per variable
names = PREFIXES + "SELECT ?s ?name WHERE { ?s cim:IdentifiedObject.name ?name }"
lines = data.sparql.query(names)

# ASK -> bool
has_substation = data.sparql.query(PREFIXES + "ASK { ?s rdf:type cim:Substation }")

# CONSTRUCT -> triplets [ID, KEY, VALUE, INSTANCE_ID]
constructed = data.sparql.query(
    PREFIXES + "CONSTRUCT { ?s rdf:type cim:ACLineSegment } WHERE { ?s rdf:type cim:ACLineSegment }")

# rdf_map: the query compares and sorts numbers as numbers. The result is still text
longest_first = data.sparql.query(
    PREFIXES + "SELECT ?l WHERE { ?s cim:Conductor.length ?l } ORDER BY DESC(?l)",
    rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1)

# data_scope: query only these instances. Include the instances that they refer to
one_instance = data.loc[data["VALUE"] == "ACLineSegment", "INSTANCE_ID"].iloc[0]
scoped = data.sparql.query(PREFIXES + "SELECT ?s WHERE { ?s rdf:type cim:ACLineSegment }", data_scope=[one_instance])

# choose the engine; use the function on any data
data.sparql.query(names, engine="oxigraph")   # or "qlever" / "rdflib"
triplets.sparql.query(data, names)

# write N-Quads and read them back (also pandas.read_nquads and polars.read_nquads)
buffer = data.export_to_nquads(export_to_memory=True)
same = triplets.read_nquads(buffer)

# many queries on data that does not change
for class_name in ["Breaker", "Disconnector", "Substation"]:
    data.sparql.query(PREFIXES + f"SELECT ?s WHERE {{ ?s rdf:type cim:{class_name} }}", data_unchanged=True)
```

`examples/sparql_query.py` is a complete example. `examples/sparql_backend_benchmark.py` measures the engines on your
computer.

### Scopes

`data_scope` chooses the instances: `None` (default) is all of them, one `INSTANCE_ID` or several are only these, and `[]` is
none. An INSTANCE_ID that the data does not have gives no rows. A row that several of these instances have counts once: the
EQ and the SSH file both state the `Type` of a breaker, and a query finds it once.

Inside a query, an instance is the graph `urn:uuid:<INSTANCE_ID>`:

- `GRAPH ?g { … }` tells which instance a row comes from.
- `FROM <urn:uuid:…>` queries one instance. With `data_scope`, `FROM` is ignored.

## Behavioral caveats

| Case | qlever | oxigraph | rdflib |
|---|---|---|---|
| a wrong query | `ValueError` with the query text | `ValueError` with the query text | an exception of rdflib or pyparsing |
| an empty text in a `SELECT` result | `""` | null | null |
| the same row in several instances that `FROM` names | once | once for each instance. Use `data_scope` | once |
| `GRAPH` in a query with `data_scope` | no rows | the instances of `data_scope` | raises `Exception` |
| `FROM` with an instance that the data does not have | no rows | no rows. Data with one instance: `FROM` is ignored | raises `Exception` |
| a VALUE that does not fit its datatype in `rdf_map` (`abc` for a number) | every query raises `RuntimeError` with the KEY and the VALUE | returned as it is | returned as it is |
| the datatype of a number with `terms=True` | always `xsd:int` or `xsd:decimal` | from `rdf_map` | from `rdf_map` |

qlever calculates numbers less exactly: `0.2 + 0 + 0.8 != 1` is true. Compare with a tolerance, or use another engine.

## For contributors

### The qlever C++ boundary

qlever runs inside the Python process, without a server, through its class `qlever::Qlever`. Data goes in and
out as Arrow columns:

| Direction | Function | What it does |
|---|---|---|
| data in | `build_index_from_arrow` | `ArrowTripleParser` turns each row into a triple and gives it to the index builder of qlever, on several threads |
| rows out | `select_arrow`, `construct_arrow` | run the query and write the result into Arrow text columns. An unbound variable is null |
| text out | `query` | SPARQL JSON, for `ASK` and `terms=True` |

`ArrowTripleParser` has the same rules as the N-Quads export, with the maps of `triplets.iri` (`value_types`, `namespaces`,
`datatypes`, `languages`, `value_prefixes`). When you change a rule there, change it here too. Then raise the number in the
key in `_index_for`, so that old index files are not used. All functions release the GIL.

```
triplets/sparql/
|-- _qlever_wrapper.h/.cpp      # the C++ class: build_index_from_arrow, query, select_arrow, construct_arrow
|-- _qlever_arrow_parser.h/.cpp # ArrowTripleParser: Arrow rows -> triples
|-- _qlever.pyx                 # the Cython binding
'-- sparql_qlever.py            # the engine: loaded indexes, result types
```

[building.md](building.md) says how to build it.

### Shared loading (`_rdflib_loader.py`)

The rdflib engine and the pyshacl validation load data with the same function, so they see the same graph:

| Function | Returns |
|----------|----------|
| `load_dataset(data, rdf_map=None, data_unchanged=False, undefined_namespace=CIM_NS)` | an `rdflib.Dataset` with one named graph `urn:uuid:<INSTANCE_ID>` for each instance. A query sees all of them as one graph. Do not change it: other calls use it too |
| `scoped_graph(dataset, data_scope=None)` | the whole dataset, or a `Graph` with only the instances of `data_scope` |

The rdflib engine loads all rows, then calls `scoped_graph`. pyshacl loads only the rows in `data_scope`. The pandas, polars
and duckdb validation engines call `load_dataset` when a `sh:sparql` rule has to run on rdflib.

### Call sequence

```
data.sparql.query(q)
|
'-> sparql.query(data, q, engine="auto")
    |
    |-> get_engine("auto")                       # qlever, else oxigraph, else rdflib
    |
    |-> load, only when this data is not loaded yet
    |   |-> qlever:   export_to_arrow  -> index files
    |   |-> oxigraph: export_to_nquads -> pyoxigraph.Store
    |   '-> rdflib:   export_to_nquads -> rdflib.Dataset
    |
    |-> run the query, on the rows of data_scope
    |
    '-> result
        |-> ASK                -> bool
        |-> SELECT             -> DataFrame, one column per variable
        '-> CONSTRUCT/DESCRIBE -> triplets [ID, KEY, VALUE, INSTANCE_ID]
```

### File layout

```
triplets/
|-- _content_key.py          # recognises data that is loaded already; data_unchanged
|-- _caches.py               # clear_caches(), cache_scope()
|-- _rdflib_loader.py        # load_dataset(), scoped_graph(); shared with the validation
|-- parser/nquads.py         # read_nquads; the engines use it for CONSTRUCT results
'-- sparql/
    |-- __init__.py          # query(), engine registry
    |-- sparql_qlever.py     # qlever engine
    |-- sparql_oxigraph.py   # oxigraph engine
    '-- sparql_rdflib.py     # rdflib engine
```

How engine files are named: [Development Notes](development.md#engine-file-names).
