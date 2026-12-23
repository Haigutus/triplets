# Parser Architecture

> **Single source of truth:** edit this file only. The published docs include it
> from `docs/source/guides/parsers.md` via MyST `{include}`.

## Engines

Three parser engines with automatic fallback (fastest available):

| Engine | File | Requires | Speed | Peak Memory (RealGrid) |
|--------|------|----------|-------|------------------------|
| `python_lxml_pandas` | `parser/python_lxml_pandas.py` | lxml + pandas (core) | 1x baseline, **always works** | 314 MB |
| `python_lxml_arrow` | `parser/python_lxml_arrow.py` | + pyarrow (`pip install triplets[arrow]`) | ~1x parse, better interop | 145 MB |
| `cython_pugixml_arrow` | `parser/cython_pugixml_arrow.pyx` | + C++ build + pyarrow | ~11x | 145 MB |

Fallback order: `cython_pugixml_arrow` -> `python_lxml_arrow` -> `python_lxml_pandas`

Every engine exposes `load_rdf_to_dataframe(path_or_fileobject, …)`: the python
engines add `local_resources` / `default_base`, the cython engine adds `string_type` (see below)
and supports the local form only. It hands a file whose DTD declares entities to `python_lxml_arrow`,
which expands them. White space alone between two comments, CDATA sections or processing
instructions inside a value is kept by the python engines only.

Engine aliases: `performance` / `pugixml` -> `cython_pugixml_arrow`, `native` -> `python_lxml_pandas`

## Streaming — `parse_batches()`

`parse_batches(paths, engine="auto", ...)` returns a `pyarrow.RecordBatchReader`
producing one batch per XML file as the reader is consumed — the dataset is
never materialized in Python. Fixed all-utf8 schema (no dictionary encoding, no
`string_type` — per-file dictionaries would differ and database consumers
re-encode internally); requires an arrow engine (no pandas fallback).
`max_workers` parses up to that many files ahead — a bounded, in-order
prefetch, so memory stays bounded by max_workers+1 batches. This is the ingest path
behind the DuckDB `con.read_rdf(...)` / `append=True`. File discovery goes
through the lazy `iter_all_xml()` generator (zip members are read one at a
time and handles are closed); `find_all_xml()` is its eager list form.

## Metadata rows

Every parsed file gets two metadata objects under its `INSTANCE_ID`, next to the
file's own content:

| Type | KEY | VALUE |
|---|---|---|
| `Distribution` | `label` | the file: the path as given, or the file object's `.name` (a zip member: its name in the zip) |
| `Distribution` | `fileName` | the file name with its extension: `label` after its last `/` or `\` (any platform), e.g. `/data/models/x.xml` and `sub/dir/x.xml` → `x.xml`. No `fileName` row for a source without a name |
| `Distribution` | `belongsToContainer` | the file name of the zip the file was read from, same rule as `fileName`: of the zip path, of the zip file object's `.name`, or of a nested zip's member name, e.g. `/data/x/model.zip` → `model.zip`, `nested/inner.zip` → `inner.zip`. No `belongsToContainer` row for a file not read from a zip |
| `NamespaceMap` | prefix | the namespace IRI of each prefix the root declares (`""`: the default namespace), and `xml_base` when the root declares an absolute `xml:base` |

`fileName` and `belongsToContainer` are Nepomuk File Ontology terms (NFO namespace
`http://www.semanticdesktop.org/ontologies/2007/03/22/nfo#`): `nfo:fileName`, "name
of the file, together with the extension", and `nfo:belongsToContainer`, the
file sits in this container (zip). In NFO the range of `belongsToContainer` is
the container resource; here the VALUE is the zip's name directly. `fileName`
and `belongsToContainer` record the names as parsed: they are not updated when
`label` is later rewritten (e.g. by `update_filename_from_FullModel`).

Their IDs are new UUIDs on every parse. They are not schema classes: the CIM XML
export writes them only with `export_undefined=True` or without an `rdf_map`, `cim-diff` and
`cim-spreadsheet` leave them out unless `--keep-metadata`, and `content_hash`
ignores them. The N-Quads export and the SPARQL stores keep them as triples
under `undefined_namespace` (`http://triplets#` by default for `export_to_nquads`,
CIM100 for the SPARQL engines), e.g. `http://triplets#belongsToContainer`.

`iter_all_xml()` / `find_all_xml()` yield a zip member as a `BytesIO` with `.name`
(the member name) and `.container` (the zip's file name, without directories);
the engines read both.

## Persistent instance IDs

`INSTANCE_ID` names one parsed file. It groups the file's rows, it is the graph
name in N-Quads and in the SPARQL stores, and schema findings name it as the
instance they were found in.

### Why a parse gives random IDs

Every parse gives each file a new `uuid4()`, so the same file read twice gets two
IDs. Each alternative fails in some common case:

- **Header ID** (`md:FullModel` / `dcat:Dataset` `rdf:about`): it must be unique
  by IEC 61970-552, but real data often reuses it, e.g. a network-code file and a
  grid-situation file with one header ID. Two files would become one instance.
- **Content hash**: unique, but it reads every row of every file on every parse.
  Most callers don't need that.
- **File name**: two folders or zips often hold the same name.

A random ID is unique and costs nothing. The file name stays in the
`Distribution` `label` row, and `enrich` and the SARIF export use it.

### Keep an ID you already have

- `export_to_nquads` writes `INSTANCE_ID` as the graph name, and `read_nquads`
  reads it back.
- `tableview_to_triplets` and `update_triplets_from_tableview` take `instance_id=`.

### Persistent IDs for a use case

After parsing, replace the `INSTANCE_ID` column. Nothing in triplets depends on
the parse-time ID. The short form maps each random ID to the file's header ID:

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

A file without a header gets no ID here; add `.fillna(data["INSTANCE_ID"])` to keep
its random one. Any other rule works the same way: a dict from the random ID to the
new one, then `.map`. Pick the rule that gives the same ID exactly when your use
case means "the same instance":

| Use case | Rule | Same ID when | Watch out |
|---|---|---|---|
| Graph per model in a store, so a reload replaces the graph | header ID | the header ID is the same | files that reuse a header ID collide |
| Graph per model version, robust to reused header IDs | hash of the header object | the header rows are the same (profile, version, scenario time, created) | any header value change gives a new ID |
| Baselines and run-to-run diffs of validation results | hash of the content (no header, no parser metadata) | the content is the same | any content change gives a new ID; two identical files collide |
| Track one file across edits | file label | the path as given is the same | a moved file gets a new ID |

Whatever the rule, check that no two instances get one ID: a shared ID merges two
files into one instance.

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

An instance the rule gives no ID (no header, no label) keeps its parse-time ID.
`content_hash()` is faster than `digest`, but its value changes with the engine
and the library version, so it doesn't suit IDs that must outlive one run.

## String layout — `parse(..., string_type=...)`

The Arrow layout of the ID and VALUE columns is selectable: `"utf8"` (32-bit
offsets, the stable default), `"large_utf8"` (64-bit) or `"string_view"`
(polars'/duckdb's native 16-byte view layout, adopted zero-copy by polars;
needs pyarrow >= 16). `"auto"` picks the layout the return_type adopts
zero-copy: `string_view` for polars, `utf8` otherwise. KEY and INSTANCE_ID
stay dictionary-encoded regardless — consumers use the indices.

The cython engine builds the requested layout natively (a layout-selecting
`StringColBuilder` — zero measured cost on the hot loop); `python_lxml_arrow`
gets a single cast on the combined table at finalize. Measured on RealGrid
(1.14M rows): parse to arrow is identical across layouts; parse to polars is
~2-4% faster with string_view (the polars import is dominated by the
dictionary→Categorical conversion of KEY/INSTANCE_ID, ~11 ms/column).

## Call Sequence

```
pandas.read_RDF([paths])
|
'-> parser.parse(paths, engine="auto")
    |
    |-> get_engine("auto")
    |   try cython_pugixml_arrow    -> ImportError (not compiled)
    |   try python_lxml_arrow       -> ImportError (no pyarrow)
    |   fall back python_lxml_pandas -> always works
    |
    |-> find_all_xml(paths)
    |   |-> open .xml/.rdf/.owl files (the suffix of the file name, any case;
    |   |   .owl as RDF/XML only: a .owl zip member that is not XML with a namespaced
    |   |   root element — an ontology in Turtle — is skipped with a warning; a .owl
    |   |   path given as such is parsed, and raises when it is not RDF/XML)
    |   |-> extract from .zip (nested zips supported)
    |   '-> returns [file_obj, file_obj, ...]
    |
    |-> for each xml:
    |   '-> engine.load_rdf_to_dataframe(xml)
    |       |
    |       |  python_lxml_pandas          python_lxml_arrow          cython_pugixml_arrow
    |       |  -----------------           -----------------          --------------------
    |       |  etree.parse(xml)            etree.parse(xml)           mmap(xml) or read bytes
    |       |  read_cimrdf_xml() rows      read_cimrdf_xml() rows     pugixml C++ parse
    |       |  build Python list           Arrow StringBuilders       Arrow C++ builders
    |       |  pd.DataFrame(tuples)        pa.RecordBatch             pa.RecordBatch
    |       |        |                           |                          |
    |       |        v                           v                          v
    |       |   pd.DataFrame              pa.RecordBatch              pa.RecordBatch
    |       |
    |       '-> returns result
    |
    |-> combine:
    |   |-> pandas engine:  pd.concat(dataframes)
    |   '-> arrow engines:  pa.Table.from_batches(batches)
    |
    |-> categorical encoding:
    |   |-> pandas engine:  df[col].astype("category")
    |   '-> arrow engines:  pa.compute.dictionary_encode(col)
    |
    '-> convert to return_type:
        |-> "pandas"  -> df or table.to_pandas()
        |-> "arrow"   -> pa.Table
        '-> "polars"  -> pl.from_arrow(table)
```

## File Layout

```
triplets/parser/
|-- __init__.py              # parse() / parse_batches() dispatchers, get_engine(), read_rdf
|-- utils.py                 # iter_all_xml / find_all_xml, read_cimrdf_xml (lxml: one file -> its rows) and iter_rdf_rows (the python row loop), RDF constants (ID/VALUE shortening: triplets.iri)
|-- nquads.py                # read_nquads (N-Quads / N-Triples -> triplets)
|-- python_lxml_pandas.py    # lxml -> list of tuples -> pd.DataFrame (default)
|-- python_lxml_arrow.py     # lxml -> Arrow StringBuilders -> pa.RecordBatch
'-- cython_pugixml_arrow.pyx # pugixml C++ -> Arrow C++ builders -> pa.RecordBatch
```

## Usage

```python
import pandas
import polars
import triplets

# auto (best available engine)
data = pandas.read_RDF(["grid_EQ.xml", "data.zip"])

# explicit engine selection
data = pandas.read_RDF(path, engine="python_lxml_pandas")
data = pandas.read_RDF(path, engine="python_lxml_arrow")
data = pandas.read_RDF(path, engine="cython_pugixml_arrow")

# polars (return_type defaults to "polars")
data = polars.read_rdf(["grid_EQ.xml"])

# return Arrow or Polars directly
table = triplets.parser.parse(path, return_type="arrow")
data = triplets.parser.parse(path, return_type="polars")
```

## The ID / KEY / VALUE contract

Every engine produces the same *short* form; `triplets.iri` is the one
definition of the rules (scalar functions, `iri_pandas` / `iri_polars`
flavors, the cython engine mirrors them in C++ — all held to the case table
in `tests/test_iri.py`).

| column | shape | rule (`triplets.iri`) |
|---|---|---|
| `ID` | bare UUID / bare name | `local_id`: strip exactly **one** of `urn:uuid:`, `#_`, `#`, `_` (longest first; `rdf:resource="#x"` references `rdf:ID="x"`) |
| `KEY` | `Class.attr` or `Type` | element tag local name (N-Quads / SPARQL: `local_key`, the `split_iri` local name — `dcterms:issued` → `issued`) |
| `VALUE` (Type) | `Breaker` | tag local name (N-Quads / SPARQL: `local_value(…, "class")`) |
| `VALUE` (reference) | bare UUID or `EnumKind.value` | `local_value`: ID rule, then an `http(s)` IRI with `#` → its `split_iri` local name (`…#c/d` → `d`); without `#`, or a namespace IRI ending in `#` / `/`, it stays whole |
| `VALUE` (literal) | text verbatim | — |
| `INSTANCE_ID` | bare UUID | fresh `uuid4()` per parsed file ([Persistent instance IDs](#persistent-instance-ids)) |

The absolute form (N-Quads, SPARQL stores, SHACL reports) is the inverse,
driven by the export schema: `absolute_id`, `absolute_key`, `absolute_value` with the
flat maps (`namespaces`, `value_types`, `datatypes`) built from `rdf_map`; a name the
schema does not declare takes the exporter's `undefined_namespace` (`http://triplets#`;
CIM100 on the SPARQL / validation side). `local_resources=False` is the absolute
form of IDs and resource values: resolved against `xml:base` at parse time.

The schema entry type decides the RDF form: an Attribute (`xsd:anyURI` included)
is a literal written verbatim, checked by `sh:datatype`; an Association or
Enumeration is a real IRI, with IRI-unsafe text percent-encoded
(`a b` → `urn:uuid:a%20b`, `iri.encode_iri`). The N-Quads / SPARQL readers
reverse those escapes (`iri.decode_iri`) and shorten a VALUE IRI that is also a
subject of the same data like its `ID`, so the reference still joins.

### Types: `Type` vs `rdf:type`

RDF/XML can state a type two ways. Only one of them can be written back as the
element name, so the triplet form keeps them apart:

```xml
<cim:Breaker rdf:about="urn:uuid:b1">                         <!-- typed-node shorthand -->
  <rdf:type rdf:resource="http://iec.ch/TC57/CIM100#Switch"/>  <!-- explicit statement -->
</cim:Breaker>
<rdf:Description rdf:about="urn:uuid:d1">                     <!-- no shorthand type -->
  <rdf:type rdf:resource="http://www.w3.org/2002/07/owl#Ontology"/>
</rdf:Description>
```

| KEY | meaning | CIM XML export | N-Quads / SPARQL |
|---|---|---|---|
| `Type` (`iri.TYPE_KEY`) | the element name: the one type written as the typed-node shorthand. CIM data has exactly one per object and every CIM tool assumes it (`type_key="Type"`) | the object element (`<cim:Breaker …>`) | `rdf:type <class IRI>` |
| `Type` = `Description` (`iri.DESCRIPTION_TYPE`) | an `rdf:Description` element: no shorthand, not a class | `<rdf:Description …>` | no `rdf:type` |
| `type` | an explicit `rdf:type` child — the local name, like any other property | see *Known limitations* | see *Known limitations* |

- **Reading RDF back** (`read_nquads(type_key=…)`, CONSTRUCT). N-Quads has no
  shorthand: every type is an `rdf:type` triple, so the reader cannot tell the
  element type from an extra one. `type_key` picks the KEY: `"Type"` (default,
  CIM data, one type per object) or e.g. `"type"` (every type as an ordinary
  statement). The tools that select by type take the same `type_key`
  (`type_tableview`, `filter_triplets_by_type`, `filter_triplets_by_value`;
  `export_to_cimxml` calls it `class_KEY`).
- **The local form is for people working on imported data.** A local name drops
  its namespace, so two predicates with one local name become one KEY. Exact,
  collision-free handling is the absolute form (`local_resources=False` on the
  XML side).

### Known limitations

Deviations between the importers and exporters that are known and not planned:

- **Local names can collide: `type` is both `rdf:type` and `dcterms:type`.** An
  explicit `rdf:type` child parses to the KEY `type` (its local name), and every
  shipped schema declares `type` as `dcterms:type` (header). On export such a row is
  written as `dcterms:type` with a schema, or as `<http://triplets#type>` without one
  — not as `rdf:type` — and the CIM XML exporters write no `<rdf:type>` children.
  Only the export is affected; the absolute form is the exact one.

- **CIM XML does not percent-encode.** Both CIM XML engines write `rdf:about` /
  `rdf:resource` text as is (`rdf:resource="urn:uuid:a b"`), while N-Quads and the
  SPARQL stores write `<urn:uuid:a%20b>`. CIM IDs and references are not expected
  to hold spaces or ``<>"{}|^`\``.
- **The CIM XML parsers do not decode `%XX`** (every XML engine):
  `rdf:resource="#_a%20b"` reads as `a%20b`; `read_nquads` returns `a b`.
- **`http(s)` IRIs as CIM XML IDs do not join.** `rdf:about="http://x#L1"` keeps the
  whole IRI as `ID`, `rdf:resource="http://x#L1"` shortens to `L1` (the parser sees
  one file at a time, not every subject). `read_nquads` and CONSTRUCT keep such a
  reference whole only when its subject is in the same data; otherwise it reads as
  the name `L1` and exports as `urn:uuid:L1`. Read the files as one source to keep
  them joined. CIM IDs are `urn:uuid:` / `#_` / `#` / `_` forms.
- **The parsers read without a schema.** A `http(s)` IRI with `#` reads as a name
  (`http://iec.ch/TC57/CIM100#RotatingMachine.p` → `RotatingMachine.p`); the export
  restores the namespace from the schema (`value_prefix: ""` on an Association looks
  the name up). If the same N-Quads data also holds that IRI as a subject, the
  reference stays whole.
- **Blank nodes are not supported.** `_:b0` reads as the ID `b0` and exports again
  as `<urn:uuid:b0>`, a named node. With `local_resources=False`, `rdf:nodeID`
  labels stay as written.
- **`%XX` in reference text reads back decoded.** A reference whose own text holds
  `%20` exports unchanged and reads back with a space. The exported file
  round-trips byte for byte; only the frame value changes.
- **`read_nquads` drops datatypes and language tags** — values keep their lexical
  form (everything in a triplet frame is a string). The exports write them from the
  schema (`xsd:type`, `language`), so a round trip keeps the value and the schema
  restores the tag.
- **The undefined namespace depends on the direction.** `export_to_nquads` writes
  undeclared names under `http://triplets#`; `sparql.query` / `shacl.validate` load the
  same frame under CIM100. Pass `undefined_namespace=` to align them. See
  [sparql.md](sparql.md) for what SELECT returns.

## Options

`parse()` / `read_RDF` accept (full signature: `parse()` in `triplets/parser/__init__.py`;
`string_type` is covered above):

- `local_resources` (default `True`) — resource values in local form
  (`iri.local_value`: ID prefix stripped, http(s) IRIs with `#` cut to their local name,
  the CIM instance-data convention). Enumerations are stored as
  `ControlAreaTypeKind.Interchange`; a filter on the full CIM URI will not match.
  `False` is the absolute form: IDs and references are resolved at parse time with
  `iri.resolve_iri` against the document's declared absolute `xml:base`, so
  `rdf:about="#ACLineSegment"` becomes `http://iec.ch/TC57/CIM100#ACLineSegment` and
  nothing downstream needs the base again (e.g. RDFS schema parsing). Without one,
  against `default_base` (`http://triplets#` unless passed) — never the file location,
  which is no identity and differs per machine. The NamespaceMap `xml_base` row holds
  a declared absolute base only (it is absent otherwise, on every engine); **not supported
  by the `cython_pugixml_arrow` engine — it raises `ValueError`**, use a python engine.
- `categorical_columns` (default `("INSTANCE_ID", "KEY")`) — columns to
  dictionary-encode (Arrow) / categorize (pandas) for memory savings; `None`
  disables.

  **groupby footgun**: on an ArrowDtype dictionary column, pandas
  `groupby("INSTANCE_ID")` yields a group for EVERY dictionary value — on a
  *filtered* frame that includes empty phantom groups for the filtered-out
  instances, and `observed=True` does not help (it only applies to pandas
  Categorical, not ArrowDtype dictionary). If your pipeline iterates groups,
  either skip empty ones (`if len(frame)`), cast first
  (`df["INSTANCE_ID"].astype(str)`), or parse with
  `categorical_columns=("KEY",)`. triplets' own exports skip empty groups.
- `max_workers` (default `None`) — when set and more than one XML file is
  found, files are parsed concurrently on a `ThreadPoolExecutor`.

## Debug Output

Debug output (file discovery, per-file parse timings, engine selection) follows the
Python logging level; no function has a `debug` parameter:

```python
import logging
logging.basicConfig(level=logging.DEBUG)

data = pandas.read_RDF(["grid_EQ.xml"])  # debug output because logger is at DEBUG
```

An explicit `engine=` is logged as `DEBUG triplets._registry: parser_cimxml engine: python_lxml_pandas`;
per-file timings come from the engine module (`triplets.parser.utils` for the lxml engines):

```
DEBUG triplets.parser.cython_pugixml_arrow: [grid_EQ.xml] XML parse: 0.052 s
```

## Building the Cython Engine

```shell
git submodule update --init vendor/pugixml   # setup_cython_parser.py needs the vendored sources
uv sync --all-extras
pixi run build-cython-pugixml-arrow
```

Or manually:

```shell
python setup_cython_parser.py build_ext --inplace
```

## Naming Convention

Engine files follow `{runtime}_{lib}_{output}`:

- **runtime**: `python` (pure Python) or `cython` (compiled)
- **lib**: XML library used (`lxml`, `pugixml`)
- **output**: what it produces (`pandas` DataFrame or `arrow` RecordBatch)