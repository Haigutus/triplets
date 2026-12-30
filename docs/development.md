# Development Notes

Rules for changing the code. What the functions do for a user is in the other guides. The words are in
[terminology.md](terminology.md), the tests in [testing.md](testing.md).

## Engine model

A registry has one of two policies:

| `policy` | Used for | `"auto"` takes |
|---|---|---|
| `"auto"` | parsed files, exported files, query results, findings: the result is the same for every input type | the first installed engine of the auto order |
| `"input"` | functions that take a table and return a table | the engine of the input: pandas for pandas, polars for polars. Never convert to run faster |

All engines are chosen by `triplets._registry.EngineRegistry`. Do not write another list of modules or `try: import`.

| Registry | Policy | Auto order | Needs (`requires`) |
|------|--------|-----------|----------------------------------|
| `parser_cimxml` | auto | `cython_pugixml_arrow`, `python_lxml_arrow`, `python_lxml_pandas` | pyarrow for the first two |
| `parser_turtle` | auto | `cython_serd_arrow`, `python_rdflib` (only for SHACL shapes) | the compiled extension and pyarrow; rdflib |
| `sparql` | auto | `qlever`, `oxigraph`, `rdflib` | the `_qlever` extension and pyarrow; pyoxigraph; rdflib |
| `validation` | auto | `polars`, `pandas`, `pyshacl`. `duckdb` only by name | polars; duckdb; pyshacl and rdflib |
| `exporter_nquads` | auto | `polars`, `pandas` | polars |
| `exporter_cimxml` | auto | `cython_pugixml`, `python_lxml` | the compiled extension and pyarrow |
| `exporter_csv` | input | | polars |
| `tools` | input | | polars; duckdb |

- A registry for one file format has a name that starts with `parser_` or `exporter_`.
- It looks for an engine with `find_spec`, which imports nothing. The module is imported on first use.
- `triplets.engines()` shows the engine and the alternatives. An `"input"` registry has `engine: None`.
- `triplets.set_engine(sparql="rdflib")` sets the engine for the whole process. It raises an error for an engine that is unknown
  or not installed, and for an `"input"` registry.
- `engine=` in a call wins over `set_engine`. Code that runs in parallel uses `engine=`.
- An N-Quads export of a `RecordBatchReader` works only with polars and raises `ValueError` without it.

`cgmes_tools` has no registry. pandas and polars tables run in their own engine. pyarrow and DuckDB data is converted with
`to_pandas(plain=True)`, because the pandas engine changes VALUE in place. The result is pyarrow for pyarrow, and pandas for
DuckDB.

### Add an engine

1. Write a module with the same functions and parameters as the modules of the other engines. For the validation see the
   [engine contract](validation.md#engine-contract). Its import must raise `ImportError` when a library is missing: `"auto"` then
   takes the next engine.
2. Add it to `modules` of the `EngineRegistry`, and set `auto` (the order), `requires` (what to look for) and `hints` (how to
   install it).
3. Add it to the parity tests (`tests/test_parity_*.py`), which compare the engines.

`register_engine(name, module)` of `triplets.parser`, `triplets.sparql` and `triplets.validation` adds an engine from outside
the package. Choose it with `engine=name`.

### Engine file names

| Files of | Name | Example |
|---|---|---|
| the parser | `{runtime}_{lib}_{output}`: `python` or `cython` (compiled), the XML library, `pandas` (DataFrame) or `arrow` (RecordBatch) | `python_lxml_arrow.py` |
| the exports | `{format}_{engine}.py`. `{format}_utils.py` has what the engines of one format share | `cimxml_pugixml.py`, `cimxml_utils.py` |
| SPARQL, the validation | `{purpose}_{engine}.py` | `sparql_oxigraph.py`, `shacl_polars.py` |

## IRI contract (`triplets.iri`)

`triplets/iri/` has the only rules for the change between local names and absolute IRIs. Never split on `#`, remove `urn:uuid:`
or add `CIM100#` in other code. Take the function for the column:

| column / context | local | absolute |
|---|---|---|
| `ID`, `INSTANCE_ID`, focus node, graph | `local_id` | `absolute_id` |
| `KEY` | `local_key(iri, type_key="Type")`: *type_key* for `rdf:type`, else the local name | `absolute_key` |
| `VALUE` | `local_value(iri, kind)`: the name for `class` and `enum`, `local_id` for `reference`, a guess for `None` | `absolute_value`, gives `(kind, payload)` |
| namespace and local name of any IRI | `split_iri` | |

- `split_iri` cuts after the last `#` or `/`, or after the last `:` of a `urn:`.
- A KEY, class or enumeration value loses its namespace. The schema puts it back in the export.
- An ID or reference loses only one of `urn:uuid:`, `#_`, `#`, `_`. Other IRIs stay whole.
- The guess takes an `http(s)` IRI with a `#` as a name, and everything else as an ID or a link.
- A name in a SHACL shape follows the column it is compared with: `local_key` for a path, `local_value(…, "class")` for
  `sh:class` and targets, `local_value` for `sh:in` and `sh:hasValue`.

**Maps from the schema.** Each function makes one flat dict from `rdf_map`. The first entry of a name wins: top level, then the
sections in their order.

| Function | Gives |
|---|---|
| `namespaces` | name → namespace |
| `key_types` | name → `type`, `stereotype`, `rdf:type` |
| `value_types` | KEY → `literal`, `reference` or `enum` |
| `value_prefixes` | KEY → absolute `value_prefix`, or `""` for an Association. The ID forms of CIM XML are left out |
| `class_id_prefixes` | class → ID prefix, for `absolute_ids` |
| `datatypes` | Attribute KEY → datatype IRI. `None` for `xsd:string` and `rdf:langString` |
| `languages` | Attribute KEY → language tag |
| `prefixes` | prefix → namespace, from every `ProfileNamespaceMap` |

Nothing is cached. A public function calls `load_rdf_map` once and passes the dict on. The validation passes the merged schema
of its scope (`validation.schema_scope.scoped_rdf_map`). `xsd_base` gives the XSD type for a datatype such as `cim:ActivePower`.

**The entry type decides the form**, never `xsd:type` and never the text:

- An Attribute is a literal, also when the text is a UUID or starts with `https://`.
- An Association is `absolute_id(value)`, an Enumeration is the IRI of a name. A `value_prefix` in `value_prefixes` goes first.
- Only for a KEY that the schema does not have, the text decides: an absolute IRI or a UUID is a reference.

`shacl_ir.value_node_kind` gives the SHACL engines the same answer.

**Characters.** `encode_iri` encodes what an IRI cannot hold, and `decode_iri` in the readers decodes only that. Literals are
never encoded.

**Names that the schema does not have** get `undefined_namespace`: every name without an `rdf_map`, and CIM classes that no
profile lists, such as `ConductingEquipment`. `iri.defined` tests a row. The exports have `export_undefined`
([exports.md](exports.md#names-that-the-schema-does-not-have)). `sparql.query`, `shacl.validate` and `report.to_shacl_report`
always use these rows, with CIM100 as the default. So a table without a schema gives `triplets#Breaker` in N-Quads and
`CIM100#Breaker` in SPARQL.

**Flavors.** The same rules, with the same function names, for whole columns:

| Module | Takes and gives |
|---|---|
| `iri_pandas` | Series |
| `iri_polars` | expressions, no Python functions |
| `iri_duckdb` | SQL text. Only the functions that the DuckDB validation and `absolute_ids` need |
| `iri_arrow` | a table. Only `absolute_ids` |

- `triplets/iri/__init__.py` imports only the standard library.
- The compiled parser (`clean_id`, `clean_ref_value`) and the qlever ingest (`isUri`, `isUuid`, `namespaceFor`, `encodeIri`)
  have the rules in C++. Change them together with the Python functions.
- Take the patterns from the constants `ID_PREFIX_RE`, `URI_PREFIXES`, `URI_PREFIX_RE` and `UUID_RE`.
- `UUID_RE` (lower case only) is for the export. `REFERENCE_LIKE` accepts more and is only for `sh:nodeKind`.

**Types.** The constants are `iri.TYPE_KEY` (`Type`) and `iri.DESCRIPTION_TYPE` (`Description`, not a class):
[parsers.md](parsers.md#types-type-vs-rdftype).

**Importers:**

| importer | rules from |
|---|---|
| CIM XML: `python_lxml_pandas`, `python_lxml_arrow`, `rdf_parser.load_RDF_to_list` | `parser.utils.iter_rdf_rows` |
| CIM XML: `cython_pugixml_arrow` | the same rules in C++ |
| `read_nquads`, SPARQL `CONSTRUCT`, `sh:sparql` results, the pyshacl report | `iri.decode_iri`, then `local_id`, `local_key` or `local_value` |
| SPARQL `SELECT` | none: absolute IRIs stay as they are |

The CIM XML parsers find the RDF attributes by namespace and do not decode `%XX`
([Known limitations](parsers.md#known-limitations)).

**CIM XML export.** It does not use `absolute_id`, but the `value_prefix` of the entry:
[exports.md](exports.md#ids-and-references).

## Flavor conversion

Data is a pandas or polars DataFrame, a pyarrow Table or a DuckDB connection. Convert it where it enters a function, with
`triplets._engine_detect`. Do not write your own `if polars` / `if duckdb` blocks:

| Helper | Gives |
|--------|------|
| `flavor(data)` | `"pandas"`, `"polars"`, `"pyarrow"` or `"duckdb"` |
| `to_pandas(data, plain=False, …)` | pandas. `plain=True` for code that changes VALUE in place |
| `to_arrow(data, columns=…, …)` | pyarrow |
| `to_polars(data, …)` | polars |
| `as_frame(data)` | pandas and polars unchanged, others as pandas |
| `collected(data)` | a polars `LazyFrame` as `DataFrame`, others unchanged |
| `as_lazy_as(frame, data)` | the polars *frame*, lazy when *data* is lazy |
| `with_instance_id(data, …)` | data that has an `INSTANCE_ID` column |
| `match_flavor(result, template)` | the pandas *result* in the flavor of *template*. For DuckDB it stays pandas |
| `to_return_type(frame, return_type)` | a pandas frame as `"pandas"`, `"polars"` or `"arrow"` |

- `table`, `schema` and `table_name` choose the DuckDB table. The defaults are in `tools.duckdb_engine`.
- The functions of `tools`, `export`, `cgmes_tools`, `sparql` and `validation` accept a polars `LazyFrame`. Those in
  `tools._LAZY` (filters, setters, updates, diffs, tableviews to triplets) also return one. All others collect it first.
- The methods on a DataFrame call the engine directly and take only DataFrames. A `LazyFrame` does not have them.

## Polars Engine Guidance

Rules for the polars validation engine (`validation/shacl_polars.py`). Speed is more important than memory:

- Make lazy plans and run all of them with one `polars.collect_all`. Components with many rules (`BATCH_BUILDERS`) make one
  plan for all their rules, the others one plan per rule.
- Make the shared parts once per run: the IDs of each class, the set of all IDs.
- Use expressions and joins only. No `map_elements`, `map_rows` or `iter_rows`, and no `.collect()` or `.to_pandas()` between.
- Read a number or a date with `strict=False` and check for null.
- Do not use the streaming engine of polars. For data that does not fit in memory there is the DuckDB engine.
