# Export Architecture

> **Single source of truth:** edit this file only. The published docs include it
> from `docs/source/guides/exports.md` via MyST `{include}`.

## Formats and Engines

Each format has its own `{format}_{engine}.py` file. The dispatcher in
`export/__init__.py` picks the engine automatically.

| Format | Function | Engines | Selection |
|--------|----------|---------|-----------|
| CIM XML | `export_to_cimxml` | `cython_pugixml`, `python_lxml` | `engine` parameter, auto = fastest available |
| N-Quads | `export_to_nquads` | polars (lazy plan, ~4x), pandas | `engine` parameter, auto = polars when installed |
| CSV | `export_to_csv` | polars, pandas | by input DataFrame type |
| Arrow | `export_to_arrow` | polars, pandas, DuckDB (→ `pyarrow.Table`; DuckDB native, no pandas hop) | by input flavor; columnar interchange feeding qlever's Arrow ingest |
| Excel | `export_to_excel` | pandas | polars input converted to pandas first |
| NetworkX | `export_to_networkx` | pandas | polars input converted to pandas first |

## CIM XML Engines

Two engines with automatic fallback, mirroring the parser engine setup:

| Engine | File | Requires | Speed (RealGrid 1.14M rows) |
|--------|------|----------|------------------------------|
| `python_lxml` | `export/cimxml_pandas.py` | lxml + pandas (core), **always works** | 4.9 s |
| `cython_pugixml` | `export/cimxml_pugixml.py` + `cimxml_cython_pugixml.pyx` | + C++ build + pyarrow | 0.5 s (10x) |

Fallback order: `cython_pugixml` -> `python_lxml`

Input flavor: the cython engine consumes polars input directly — per-instance
frames stay polars and reach the extension as Arrow `large_string` /
dictionary columns through the shared accessor (`triplets/_arrow/
string_column.h`), no pandas hop. The python_lxml engine is pandas-only, so
polars input converts first.

DuckDB notes: `con.read_rdf(paths)` streams one Arrow batch per XML file into
the table (`append=True` adds instead of replacing) — see
[parsers.md](parsers.md). In the other direction `con.export_to_nquads`
streams batch-by-batch through duckdb's record-batch reader (bounded memory —
works larger-than-RAM; needs the polars engine). The remaining formats fetch
the table through duckdb's native arrow result path (~4x cheaper than a
pandas materialization) but hold the whole table in memory during the export;
CIM XML export from a DuckDB connection is not streamed.

Both engines expose the same interface:
`generate_xml(instance_data, rdf_map, namespace_map, class_KEY, export_undefined, comment, datatypes, undefined_namespace)`
returning `{"filename": str, "file": bytes}` for one instance. The dispatcher loads the
schema once and passes its `iri.datatypes` / `iri.languages` maps to every instance through the
engines' private `_generate_xml`. They produce
data-identical XML (verified by an engine-equivalence test); only whitespace
formatting differs. A namespace that the namespace map leaves unbound (and an attribute of
the default namespace) is written under a generated prefix (`ns0`, `ns1`, …), which
`cython_pugixml` declares on the `rdf:RDF` root and `python_lxml` on the elements that use it.

Engine aliases: `performance` / `pugixml` -> `cython_pugixml`, `lxml` / `pandas` -> `python_lxml`

`export_to_cimxml(..., datatypes=True)` annotates literal elements with
`rdf:datatype` from the schema's `xsd:type` (like N-Quads; `xsd:string` stays
plain). Both engines write the same attributes.

**Characters.** Tab, line feed and carriage return read back unchanged from an ID and a VALUE (a
carriage return is written as `&#13;`; in the `comment` it becomes a line feed). XML 1.0 cannot
hold the other control characters, U+FFFE and U+FFFF: both engines raise `ValueError` for one in
an ID, a VALUE or the comment they write, and `cython_pugixml` names the ID and the KEY.

**IDs and references.** A class entry's `attrib` gives the ID attribute and its
`value_prefix` (`rdf:ID="_<ID>"`, `rdf:about="urn:uuid:<ID>"`), and a reference key's
`attrib` the same for the VALUE (`rdf:resource="#_<VALUE>"`). An ID or reference VALUE that
is an absolute IRI (`http://`, `https://`, `urn:`) is written as it is, without the prefix —
the ID always as `rdf:about` — as `export_to_nquads` writes it. A reference key with an
empty `value_prefix` is an enumeration: a VALUE that is not an absolute IRI is a schema name
and takes that entry's namespace. On an Association (a reference to a schema term, such as
the NC `PropertyReference` keys) a name the file's profiles do not define takes the
namespace of any profile's entry; an enumeration value stays scoped to the file's profiles. A `Type` VALUE naming a schema entry that is not a `Class`
but has a namespace (an enumeration value as `rdf:type`) is written in that namespace, and
an undefined class (`export_undefined=True`) under `undefined_namespace`, both with
`rdf:about="urn:uuid:<ID>"`.

`export_to_nquads` and the SPARQL / pyshacl graphs give a VALUE the IRI CIM XML writes when
the `value_prefix` names it: an absolute namespace (`"value_prefix": "http://…#"`, e.g. on an
enumeration whose values the schema does not list) prefixes every VALUE, and `""` on a
reference key makes its VALUE a schema name, as on an enumeration.

**ID prefix.** An absolute `value_prefix` on a class entry
(`"attrib": {"attribute": "{…rdf…}about", "value_prefix": "http://example.org/"}`) is the
class's ID prefix ([terminology.md](terminology.md#prefixes)). CIM XML writes ID prefix + ID
as `rdf:about`, and its parsers keep that IRI whole as the ID. `export_to_nquads` writes the
same IRI: a table runs `triplets.iri.absolute_ids(data, rdf_map)` first, where

- a bare ID whose `Type` rows name a class with an ID prefix becomes ID prefix + ID in all its
  rows (of several such classes, the smallest prefix in text order, whatever the row order);
- a bare reference VALUE under a KEY with an absolute `value_prefix` becomes
  `value_prefix` + VALUE.

A bare table and the same table after `absolute_ids` export the same N-Quads, and a bare table
exported to CIM XML and parsed back equals `absolute_ids` of it (each ID typed in its own
instance, by at most one class with an ID prefix: CIM XML writes `rdf:about` per element).
`shacl.validate` (every engine, before `data_scope`) and `sparql.query` (rdflib, oxigraph,
qlever) run the same step, so their results hold the full IRIs, not the bare IDs; `enrich`
(and `to_sarif` with `data=`) runs it to match `shacl.validate` findings when given `rdf_map`,
with the profiles the run merged (its `rdf_map_scope`, else the run's own). To compare them with a table built by hand, run
`absolute_ids` on that table. No bundled schema has such a prefix: there the step returns the
table unread.

Limits:

- A reference under a KEY without that `value_prefix` stays `urn:uuid:<VALUE>`, as CIM XML
  writes it: for pyshacl and SPARQL it is another node than the prefixed ID it names.
- An ID whose `Type` row is not in the table passed stays bare (`urn:uuid:<ID>`): run the
  step, or pass the table, before any instance filter.
- A plain `pyarrow.RecordBatchReader` is written as given: an ID's `Type` row may sit in
  another batch. The DuckDB connection export runs the step in its query.

The ID forms (`urn:uuid:`, `#_`, `_`) belong to CIM XML only: N-Quads writes every other ID and
reference as `urn:uuid:<ID>` in either 552 edition.

A schema `language` ([export_schemas.md](export_schemas.md#fixed-language-tag-language))
writes `xml:lang="<tag>"` on the literal element in both engines, with or without
`datatypes=` — the tag is part of the value; that element carries no `rdf:datatype`.
`export_to_nquads` writes the same KEY as `"text"@<tag>`.

## Excel and CSV File Names

Per instance (`single_file=False`), `export_to_excel` writes `<label>.xlsx` and `export_to_csv`
`<label>_<Class>.csv` per class, where `<label>` is the `label` of the instance's first
`Distribution` object without its extension — the source file name CIM XML names its file by;
an instance without one gets a new UUID, as in CIM XML (`<uuid>.xlsx`, `<uuid>_<Class>.csv`).
A directory in the label is kept, under `path`, and missing directories are created, as
`export_to_cimxml` does.

## Instances with the Same File Name

Two instances can have the same file name: `TP.xml` in two ZIP archives, or `TP.xml` and
`TP.rdf`, which are both `TP.xlsx` in Excel. On disk the last one overwrites the others, and in
one ZIP archive a reader finds only the last entry of a name. Every per-instance export logs one
warning that names the files and the INSTANCE_IDs; it does not raise and does not rename. To keep
all of them, give the `Distribution` objects different `label` values before the export, or take the files with
`export_to_memory=True`, where each keeps its own content.

## Debug Output

The CIM XML export follows the Python logging level. At DEBUG it logs the time of each step, and
`python_lxml` logs each class and KEY it leaves out because the schema has no definition:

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
    |-> get_cimxml_engine("auto")
    |   try cython_pugixml -> ImportError (not compiled)
    |   fall back python_lxml -> always works
    |
    |-> split_instances(data)         # one XML document per instance,
    |                                 # in the input's own flavor (polars partition_by / pandas groupby)
    |
    |-> for each instance:
    |   '-> engine._generate_xml(instance, rdf_map, key maps, ...)
    |       |
    |       |-> cimxml_utils.resolve_instance_config()
    |       |   |-> file_name from the Distribution object's 'label' (source filename) or new UUID
    |       |   |-> every declared profile section, merged (header: Model.messageType /
    |       |   |   keyword / Model.profile / conformsTo)
    |       |   '-> namespace map: given > instance NamespaceMap > schema
    |       |
    |       |  python_lxml                     cython_pugixml
    |       |  -----------                     --------------
    |       |  lxml elements                    Arrow string arrays (utf8/large_utf8/string_view/dict)
    |       |  per-row Python loop             C++ loop over Arrow buffers
    |       |  etree.tostring()                pugixml DOM -> serialize
    |       |        |                                |
    |       |        v                                v
    |       '-> {"filename": ..., "file": xml bytes}
    |
    '-> package per export_type:
        |-> XML_PER_INSTANCE             -> one BytesIO per XML
        |-> XML_PER_INSTANCE_ZIP_PER_ALL -> all XMLs in one ZIP
        '-> XML_PER_INSTANCE_ZIP_PER_XML -> each XML in its own ZIP (default)
```

## File Layout

```
triplets/export/
|-- __init__.py                # dispatchers: export_to_cimxml() + engine registry,
|                              # export_to_csv(), export_to_nquads(), export_to_arrow(), ExportType
|-- files.py                   # shared file writing: in memory, ZIP archives, disk
|-- cimxml_utils.py            # shared per-instance config resolution (both cimxml engines)
|-- cimxml_pandas.py           # generate_xml() via lxml (default)
|-- cimxml_pugixml.py          # generate_xml() via compiled extension
|-- cimxml_cython_pugixml.pyx  # Arrow -> pugixml C++ -> XML bytes
|-- csv_pandas.py              # CSV via pandas
|-- csv_polars.py              # CSV via polars
|-- nquads_utils.py            # shared N-Quads formatting helpers
|-- nquads_pandas.py           # N-Quads via pandas
|-- nquads_polars.py           # N-Quads via polars
|-- excel_pandas.py            # Excel via openpyxl
'-- networkx_pandas.py         # NetworkX graph
```

## Usage

```python
import pandas
import triplets
from triplets.export_schema import schemas

data = pandas.read_RDF(["grid.zip"])

# CIM XML — auto picks the fastest available engine
files = data.export_to_cimxml(
    rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1,
    export_type="xml_per_instance",
    export_to_memory=True,
)

# explicit engine selection
files = data.export_to_cimxml(rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1, engine="python_lxml")
files = data.export_to_cimxml(rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1, engine="cython_pugixml")

# N-Quads (fast input for SPARQL engines like qlever); the schema gives every
# class / enum / key its own namespace (triplets.iri.namespaces). Names the schema
# does not declare — every name without one — are kept (export_undefined=True)
# under undefined_namespace, http://triplets# by default; both are parameters,
# the same pair export_to_cimxml has (where export_undefined defaults to False,
# and is treated as True when no rdf_map is given, with a warning).
# N-Quads output is serialization-edition-independent — IDs and references
# are emitted as absolute urn:uuid: IRIs, so ED1 and ED2 produce identical, valid
# input for any SPARQL engine (the ED1 "#uuid" fragment-reference pitfall is a
# CIM XML / RDF-XML concern, not N-Quads). ED2 shown for consistency.
data.export_to_nquads("grid.nq", rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED2)

# CIM XML with rdf:datatype annotations
files = data.export_to_cimxml(rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1, datatypes=True)

# Arrow — columnar interchange (ID, KEY, VALUE, INSTANCE_ID) for qlever's Arrow ingest
table = data.export_to_arrow()  # pyarrow.Table, zero-copy where the backing store allows

# other formats
data.export_to_csv(export_to_memory=True)
data.export_to_excel(export_to_memory=True)
graph = data.export_to_networkx()

# accessor namespace (pandas / polars)
data.triplets.export_to_cimxml(rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1)

import duckdb
con = duckdb.connect()
con.read_rdf(["grid.zip"])
con.export_to_nquads("grid.nq")
con.triplets.export_to_csv(export_to_memory=True)
```

## Building the Cython Engine

The same build produces both compiled extensions (parser and CIM XML export).
First fetch the pugixml source (`setup_cython_parser.py` hard-errors without it):

```shell
git submodule update --init vendor/pugixml
```

Then build:

```shell
uv sync --all-extras
pixi run build-cython-pugixml-arrow
```

Or manually:

```shell
python setup_cython_parser.py build_ext --inplace
```

## Naming Convention

Engine files follow `{format}_{engine}.py`:

- **format**: what is produced (`cimxml`, `csv`, `nquads`, `excel`, `networkx`)
- **engine**: what does the work (`pandas`, `polars`, `pugixml`)

Shared format helpers live in `{format}_utils.py`.