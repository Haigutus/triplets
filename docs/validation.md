# Validation Architecture

## Three validations

Validation is generic: the caller decides which instances and which schema
profiles a run uses, and the core never reads instance headers — it works for
any RDF loaded as triplets, CIM or not. Every input has a scope named after it:

| Input | Scope | Values |
|-------|-------|--------|
| `data` | `data_scope` | INSTANCE_IDs — rows outside the scope are not loaded, so references into unscoped instances count as absent; None = every instance, `[]` = none |
| `rdf_map` | `rdf_map_scope` | the export schema's profiles: section keys (`"EQ"`) and/or the IRIs a profile declares (keyword / versionIRI / profileVersionIRI / conformsTo), mixed, in any sequence; `"*"` = every section; None = the rdf_map's root entries (an unsectioned, hand-made schema — a sectioned bundle has none). An unknown identifier, one several profiles share, and an empty scope raise `ValueError`: no entries at all for `shacl.validate`, no Class entries for the schema validations. `rdf_map_scope` without an `rdf_map` raises too |

| Function | Checks | Runs |
|----------|--------|------|
| `shacl.validate(data, shapes, rdf_map, data_scope, rdf_map_scope, lexical=True, inheritance=False, deactivated_shapes=None, abort_on_first=False)` | SHACL shapes; the scoped profiles give typed literals, the `sh:nodeKind` decision, the value space of `sh:lessThan` / `sh:lessThanOrEquals` operands and, with `inheritance=True`, class inheritance | once over the scoped data |
| `schema.validate(data, rdf_map, data_scope, rdf_map_scope, structure=True, associations=True, severity="Violation")` | `validate_structure` and `validate_associations` of the same instances and profiles, joined; associations need the referenced instances loaded too — for one profile on its own pass `associations=False` | as the two below |
| `schema.validate_structure(data, rdf_map, data_scope, rdf_map_scope, report_undefined_keys=False, severity="Violation")` | cardinality, datatypes and enumerations of the scoped profiles (merged); `report_undefined_keys` also reports keys no scoped profile defines for the object's class | per instance in `data_scope` — cardinality never counts another instance's rows |
| `schema.validate_associations(data, rdf_map, data_scope, rdf_map_scope, target_data_scope, target_rdf_map_scope=(), report_missing_targets=True, inheritance=True, severity="Violation", ignored_references=())` — `target_data_scope=None` = every instance | the reference type of each association of the source profiles (merged, or a union of several): valid classes from the source and target profiles, referenced objects from the source and target instances | per source instance; findings on source objects only |

The functions live in three submodules of `triplets.validation`: `shacl`
(`validate`, `compile`, `CompiledShapes`), `schema` (`validate`, `validate_structure`,
`validate_associations`, `compile`, `compile_associations`, `schema_name`) and `report`
(`enrich`, `locate`, `to_sarif`, `to_shacl_report`, `to_csv`, `to_excel`,
`concat_violations`, `has_violation` and the column lists). The `validation` accessor of
pandas and polars DataFrames and DuckDB connections mirrors the paths for every function
whose first argument is the object it is called on — the data for `shacl` and `schema`,
the violations frame for `report` (so a DuckDB connection has no `report`):
`data.validation.shacl.validate(shapes)` is
`triplets.validation.shacl.validate(data, shapes)`, and
`violations.validation.report.to_sarif(path=...)` is
`triplets.validation.report.to_sarif(violations, path=...)`.

Keywords a validation does not read itself go to the functions it calls:
`table` / `schema` / `table_name` (the relation of DuckDB data), the chosen
engine's own options (the named parameters of its `validate`: e.g.
`max_workers`, `components`; pyshacl `store`, `inference`, `advanced`) and, for
the schema validations, `lexical`. Each is checked against those signatures
before the run, so a keyword no receiver takes raises `TypeError` and one a
receiver adds is accepted with no other change (`triplets._keywords.forwards`).
`report.enrich`, `declared_profiles` and `validate_by_header` raise the same way.

The CIM header logic lives outside the core, in `triplets.cgmes_tools`:
`declared_profiles(data, rdf_map)` maps each instance to the profiles its
header declares, and `validate_by_header(data, rdf_map, structure=True, associations=True)`
validates each instance against them (see *CIM helpers* below).

### Merged schema (`schema_scope.scoped_rdf_map`)

The listed profiles merge into one schema for the run — a CGMES 3.0 EQ file is
`["EQ", "OP", "SC"]`; a CGMES 2.4.15 `EQ` section already holds Core,
Operation and ShortCircuit as published. Same-named entries combine:

- Class `parameters` and `inheritance` lists: union.
- Property cardinality: the lowest `xsd:minOccours`, the highest
  `xsd:maxOccours` (`n` = unbounded; a missing bound is no bound);
  `multiplicity` follows.
- Attribute `xsd:type`: when the profiles differ (a definition without a type
  counts) the intended type is unknown — the key is left untyped and logged as
  an error. `schema.validate_structure` does not check its datatype. Under
  `shacl.validate` its literals stay plain: pyshacl then reports an
  `sh:datatype` shape on such a key for every value, while the vectorized
  engines' lexical check judges the text. The types compare expanded by the
  merged prefixes: `xsd:float` and `http://www.w3.org/2001/XMLSchema#float` agree.
- Enumeration `values`: union.

An `xsd:type` outside the XSD namespace (`cim:ActivePower`) is checked by
`schema.validate_structure` as its base type: the `xsd:type` of the schema's own entry
for that datatype (named by the Attribute's `dataType`, else the IRI's local
name — the `CIMDatatype` entry a bundle carries). Without one it is listed in
`skipped_shapes` (`SvPowerFlow.p: datatype cim:ActivePower has no xsd base
type — not checked`). A plain-literal type or base (`xsd:string`,
`rdf:langString`) has nothing to check: no rule, no note. Neither has a
language-tagged key (`language`, see [export_schemas.md](export_schemas.md)); a
malformed tag, or a tag on a key with any other `xsd:type`, raises `ValueError`
as in the export.

Datatype conflicts and types without an xsd base (not checked) are listed in
the run's `skipped_shapes`; relaxed cardinalities and united enumerations (checked, more loosely) in its
`relaxed_constraints`, with one warning per run naming their count; each note
quotes every profile's own value (`cardinality relaxed to 0..2 (DL: 1..1, DY:
0..1, GL: 1..2)`). The merged `ProfileMetadata` keeps every profile's
identity: `sections` (the section keys, in scope order) and each field as a
list in the same order (`keyword: ["EQ", "OP", "SC"]`, `versionIRI: [...]`); the merged
`ProfileNamespaceMap` holds the root's and every scoped profile's prefixes, bound as
in the full schema (root first, then the profiles in schema order; first binding
wins), so a prefixed `xsd:type` expands as in the full schema. A merged run is never stricter than running the
listed profiles one by one: parameters only add, cardinality only relaxes.
The shipped bundles merged whole (`"*"`) differ in cardinality for 1–15 keys,
in datatype only for CGMES 2.4.15 FH `Model.version`, and in enumeration values
for 1–2 keys (NC).

### Class inheritance (`schema_scope.class_ancestors`)

`shacl.validate` matches the exact `rdf:type` by default (`inheritance=False`):
plain SHACL reads `rdfs:subClassOf` from the data graph, CIM files carry none,
and the ENTSO-E shapes list concrete classes. `inheritance=True` widens
`sh:targetClass` and `sh:class` through the schema; `schema.validate_associations`
has its own `inheritance=True` default for the range check. The map is one per
run, built from all profiles in `rdf_map_scope`:

`class_ancestors(rdf_map, rdf_map_scope)` → `{class: ancestor IRIs}`: the
same-named Class entries of the scoped profiles union their `inheritance`
lists, and the relation is closed only through ancestors that have a Class
entry of their own in the scope — another class's list is never read as the
parents of a class it mentions. Every engine gets this one map:

- the vectorized engines widen `sh:targetClass` / `sh:class` through one
  class-membership index built from its `(Type, ancestor)` pairs per run (the
  IR is not fanned out): `sh:targetClass Equipment` hits `Breaker`;
- pyshacl gets the same edges as `rdfs:subClassOf` in `ont_graph` (instance
  data is not mutated); the map is already closed, so pyshacl's own closure
  adds nothing. Parents are the IRIs the schema records
  (`https://cim.ucaiug.io/ns#IdentifiedObject` for NC); a bare name resolves
  like `rdf:type` in the data graph (schema namespace, else
  `undefined_namespace`).

So the engines agree by construction (with `inheritance=True`). Each profile is its own world: NC SSI's
`ACLineSegment` list stops at `Equipment`, and SSI has no IdentifiedObject
attributes — it reaches `IdentifiedObject` only when a scoped profile (ER) has
an `Equipment` entry of its own. `inheritance=False` (the default) matches the exact
`rdf:type` on every engine (pyshacl without `ont_graph`). Only `sh:targetClass`
(`target_by="Type"`) and `sh:class` widen; KEY / VALUE / ID targets pick exactly
what they name, a SPARQL target exactly what its query selects in the data
(the `rdfs:subClassOf` edges pyshacl gets in `ont_graph` are visible to a
query that walks them on pyshacl only — no CGMES target query does). Schema class rules
never widen: each Class entry already lists its inherited attributes.
Identical findings are reported once (a property shape on both a parent and a
child node shape, the same triple in two instance files).
Every solution of a `sh:sparql` constraint is a finding, with the constraint's
`sh:message` filled in from the solution: `{?name}` / `{$name}` becomes the
solution's value of that variable (an IRI whole, a literal's text; a variable the
solution does not bind stays as written, except `{?value}` on a node shape, which
is the focus node when the solution has no `?value` — pyshacl's forms, tested
against it). Solutions that differ only in a variable
other than `?value` stay apart when the message names that variable.

The objects the parsers add to every file — `Distribution` (the file name) and
`NamespaceMap` (the namespace prefixes), the classes `cim-diff` and
`cim-spreadsheet` leave out (`triplets.iri.METADATA_TYPES`) — are not model
content and are never validated. They are told from data by what the parsers
write: an object of one of the two classes that no row references and, for a
`Distribution`, that has a `label` and no KEY other than `label`, `fileName` and
`belongsToContainer`. A `dcat:Distribution` of the data (a manifest entry) has
other properties or is referenced, and is validated like any object. For the
parser's objects: on every engine they are no focus node, no value node and not in the
graph the `sh:sparql` constraints, the SPARQL targets and pyshacl read. The run
metadata and `enrich` still read the file names from them.

## Status & known limitations

Known engine gaps (those a run can detect land in its coverage metadata,
`skipped_shapes` / `skipped_components`):

- **Vectorized engines walk `sh:targetClass`, `sh:targetSubjectsOf`,
  `sh:targetObjectsOf`, `sh:targetNode` and SPARQL targets** (`sh:target`
  with `sh:select`; `$shapesGraph` / `$currentShape` are not bound). Shapes
  reached solely through a `sh:target` without `sh:select` (a
  `sh:SPARQLTargetType` instance, a JavaScript or other custom target) are
  invisible to polars/pandas/duckdb — `shacl.compile()` logs a warning naming them;
  use `engine="pyshacl"` for full spec coverage. `sh:rule` (SPARQLRule
  inference) is never applied by the vectorized engines; pyshacl applies it
  (`advanced=True`), so shapes with rules diverge by design — both land in
  `skipped_shapes`.
- **Property paths**: direct, `sh:inversePath`, and the two-step sequence
  `sh:path ( assoc rdf:type )` (the ENTSO-E "valueType" pattern — the
  constraint applies to the referenced object's type; a dangling reference
  yields no value node per SHACL path semantics). Longer sequences and the
  `*OrMorePath` forms are skipped with a compile warning; `engine="pyshacl"`
  covers them.
- **Lexical datatype checks**: datatype checks judge the raw *lexical form*
  of values; with `lexical=True` (the default) a valid but narrower form is a
  `triplets:lexicalForm` Warning — see the dedicated section below.
  `engine="reference"` always gives the pure pyshacl view.
- **`sh:in` compares text**: the value's lexical form (for an IRI, its local
  id) is compared with each member's text, so the datatype is ignored —
  `"1.0"^^xsd:float` matches the member `1.0` (`xsd:decimal`). pyshacl
  compares typed RDF terms and reports a violation. CGMES `sh:in` lists hold IRIs
  (enumeration values), where both agree.
- **`sh:datatype` on a reference path checks the text**: on a path whose
  values are IRIs (an Association or Enumeration, an inverse path,
  `( assoc rdf:type )`, a KEY the schema lacks), also below its `sh:node`,
  the vectorized engines check the reference's text against the datatype.
  SHACL (§4.1.2) fails every IRI value against any `sh:datatype`, and pyshacl
  reports it. CGMES and NC shapes put `sh:datatype` only on Attribute paths,
  where both agree.
- **A `sh:sparql` on value nodes reads them as the engine holds them**: two
  texts of one value on one ID (`1` and `1.0`) both fail (pyshacl on rdflib's
  normalised graph holds and reports one, `1.0`), as do two that differ only
  beyond float32 or microsecond precision; a value of a type compared
  by its text (`xsd:time`, `xsd:duration`, `xsd:gYear`, …) that the engine
  returns in another text (`PT60M` as `PT1H`, `Z` as `+00:00`) equals no stored
  value of its ID and fails every value of that ID on the path; a query reads
  the value and its language tag as the engine holds them (`LANG($this)` is
  `en-gb` on oxigraph and empty on qlever for `en-GB`; qlever holds
  `"1"^^xsd:boolean` unequal to `true`; rdflib holds a date without its zone).
- **Range comparisons in the bound's value space**: a `sh:minInclusive` …
  `sh:maxExclusive` bound fixes the value space the values are compared in
  (`triplets.validation.value_space`): a number bound (any numeric xsd type)
  compares numbers, an `xsd:date` bound calendar dates, an `xsd:dateTime` /
  `xsd:dateTimeStamp` bound instants. A value that does not parse in that space
  violates — `"abc"`, `""`, `NaN`, a day the calendar lacks (`2020-02-30`), a
  dateTime under a date bound and the reverse, a date or dateTime with leading
  or trailing whitespace (a number is stripped). A date's zone suffix is ignored,
  on the value and on the bound (as pyshacl does). Zoned dateTimes compare as
  instants (`2020-06-01T14:00:00+02:00` equals `2020-06-01T12:00:00Z`, fractions
  of a second count down to microseconds); an unzoned value compares only with
  an unzoned bound, as local times, and a zoned value only with a zoned bound.
  A date or dateTime compares only in the form Python's `datetime` reads (as
  rdflib does for pyshacl): a four-digit year 0001–9999, hours 00–23, seconds
  00–59, a zone within ±23:59 — `24:00:00`, a leap second, `10000-01-01` violate
  on every Python (from Python 3.14 on, rdflib and so pyshacl read hour 24 as
  the next day's midnight).
  A bound is checked on its text as the parsed shapes graph holds it. Under
  rdflib's default literal normalisation an ill-typed bound rdflib can still
  read arrives rewritten to its value and is compared, as pyshacl reads it:
  `"2020-06-01T12:00:00Z"^^xsd:date` is the date `2020-06-01`,
  `"2020-06-01"^^xsd:dateTime` is `2020-06-01T00:00:00`; rdflib also writes
  `Z` as `+00:00` and drops a date's zone. The message and `EXPECTED` name that
  text. Of the number, date and dateTime bounds only one rdflib cannot read is
  skipped (below), so the outcome depends on the Python version too: a
  `24:00:00` bound is the next day's midnight from Python 3.14 on, before that
  its constraint is skipped. An `xsd:dateTimeStamp` bound, which rdflib does
  not read, is taken as written and must be in its XSD form.
  pyshacl types each value from the schema instead of the bound: an
  `xsd:string` value never compares with a date there, a value under an
  `xsd:date` key written as a dateTime compares as its date, and an
  `xsd:dateTimeStamp` bound makes every value violate (rdflib reads no
  `xsd:dateTimeStamp` value). rdflib reads more value texts than the XSD form,
  such as `2020-06-01 12:00:00Z` or `2020-06-01+02`: the engines report those
  as violations, pyshacl compares them. Under rdflib's default normalisation
  pyshacl reports a value in its normalised text (`2020-06-01T12:00:00.5Z` as
  `2020-06-01T12:00:00.500000+00:00`), the engines report the text as written.
- **Pair comparisons in the operands' value space**: `sh:lessThan` and
  `sh:lessThanOrEquals` compare every path value with every value of the other
  KEY in one value space per constraint, decided before any row is read. Each
  operand's space comes from the first source that answers: the shape (a
  `sh:datatype` on the same property shape types the path side), the schema
  (the KEY's `xsd:type` in the scoped `rdf_map`; a non-XSD type by its XSD base
  type, as `schema.validate_structure` checks it; a type that does not resolve, such as an
  unbound prefix, counts as no type), the other operand. Two operands without a
  type compare as numbers: without an `rdf_map` that is every pair whose
  property shape has no `sh:datatype`. Operands typed in no value space, such
  as `xsd:string`, `xsd:boolean`, `xsd:time`, `xsd:duration` or `xsd:anyURI`,
  compare as numbers too, so a value that is not a number violates. An
  `xsd:dateTimeStamp` operand is in the dateTime space. Operands in different
  spaces (a date and a dateTime, a number and a date, a string and a number)
  never compare: every pair violates. The values follow the range rules above:
  a value that does not parse violates, a date's zone is ignored, zoned
  dateTimes compare as instants and unzoned ones as local times; a zoned
  dateTime does not compare with an unzoned one, either way round. A missing
  other value is no check. pyshacl differs
  ([#216](https://github.com/Haigutus/triplets/issues/216)): it reports nothing
  for an unzoned dateTime before a zoned one, for a date against a dateTime and
  for most ill-typed values (a day the calendar lacks, a junk other value, a
  non-number under a numeric key); it reads a value the schema does not type as
  `xsd:string`, which never compares with a date; it compares operands typed in
  no value space in their own type, strings as text (`"9" < "10"` fails); it
  reads no `xsd:dateTimeStamp` value, so against an `xsd:dateTime` operand
  every pair violates when the path operand is the dateTimeStamp and none
  when the other operand is; and its `sh:lessThanOrEquals` raises on an
  ill-typed value.
- **Range bounds in no value space are not evaluated**: a `sh:minInclusive` …
  `sh:maxExclusive` bound that is a literal in no value space — a string, an
  `xsd:time`, an `xsd:duration`, a number, date or dateTime rdflib cannot read
  (`"2020-02-30"^^xsd:date`), an `xsd:dateTimeStamp` outside its XSD form — is
  valid SHACL the vectorized engines do not
  compare: that one constraint is not evaluated and is named in
  `skipped_shapes` (`<shape>: sh:minInclusive "12:00:00"^^xsd:time not
  evaluated`), the shape's other constraints run; `engine="pyshacl"`
  evaluates it.
- **`sh:closed` always allows `Type`**: every triplets object carries
  `rdf:type` by construction, so the vectorized engines never report it on a
  closed shape; pyshacl reports it unless the shape lists `rdf:type` in
  `sh:ignoredProperties`. A deliberate divergence.
- `sh:nodeKind` BlankNode(+combo) cases are intentionally not implemented in
  the vectorized engines (triplets data has no blank nodes); each is named in
  `skipped_shapes` (`<shape>: sh:nodeKind sh:BlankNode not evaluated`).
- `sh:nodeKind` follows the export schema: an Association / Enumeration path is
  IRI and an Attribute path Literal, whatever the text. The types under `rdf:type`
  and on `( assoc rdf:type )`, and the subjects on an inverse path, are IRIs. For a KEY the schema does
  not declare (or without `rdf_map`) the vectorized engines guess from the text
  (`iri.REFERENCE_LIKE`: any-case UUID, `scheme://…`, `urn:…`, `Name.attr`, or an
  ID in the data), while the exported graph pyshacl sees uses the stricter export
  rule (absolute IRI or lowercase UUID → IRI) — the two can disagree on such keys.
  The file's own form is not kept: an `Attribute` whose datatype is a URI is a
  literal even when the file writes it as `rdf:resource`, so `sh:nodeKind sh:IRI`
  reports it on every engine, pyshacl included, and the exports write it as text.
  The NC 2.5 header properties are such entries in the bundled schema
  (`dcterms:accessRights`, `dcterms:conformsTo`, `dcterms:license`, …: `Attribute`,
  from the `URI` primitive the upstream RDFS gives them).
- `sh:pattern`, `sh:minLength` and `sh:maxLength` read a value node as the text of
  the term the N-Quads export writes, as pyshacl does: an object or reference as its
  IRI (`urn:uuid:` + ID, or the schema's ID prefix or value prefix), a class or
  enumeration value as its namespace IRI, a literal as it is. For a KEY the schema
  does not declare, an absolute IRI or a lowercase UUID is an IRI, any other text a
  literal. The parsers keep only the ID, so `rdf:ID="_x"` and
  `rdf:about="urn:uuid:x"` both read as `urn:uuid:x`: a pattern that tells the two
  forms apart cannot fail on either. The finding's VALUE is the stored text.
- **Only the local name of an `rdf:resource` / `rdf:type` IRI is kept** by the
  CIM XML parser ([#240](https://github.com/Haigutus/triplets/issues/240)). A
  reference into another namespace
  (`rdf:resource="http://iec.ch/TC57/CIM100#ACDCConverter.targetPpcc"`) parses to
  the VALUE `ACDCConverter.targetPpcc` and is `urn:uuid:ACDCConverter.targetPpcc`
  in the exports and in the graph the `sh:sparql` constraints and pyshacl read. A
  class is its local name too, so on polars / pandas / duckdb every class
  constraint matches a class by its local name, whatever its namespace:
  `sh:targetClass`, `sh:class`, and a `sh:in` /
  `sh:hasValue` member on `rdf:type` or `( association rdf:type )`.
  `cim16:ACLineSegment` matches every `ACLineSegment`, also where the scoped schema
  declares that name in another namespace (the NC `sh:in` lists name `cim16:` /
  `cim17:` classes, the data and the NC schema `https://cim.ucaiug.io/ns#`). pyshacl
  compares the IRIs: it sees the class in the namespace the schema gives the name
  (`undefined_namespace` for a name the schema lacks) and reports a member in
  another namespace. A deliberate divergence. Enumeration values and nodes in
  `sh:in` / `sh:hasValue` are compared as full IRIs on every engine.
- The duckdb engine streams/spills by design, but a true larger-than-RAM
  validation has not been exercised yet.

## Engines

Registry dispatch (mirroring the parser), so compiled engines plug in without
touching the public API:

| Engine | File | Requires | Role |
|--------|------|----------|------|
| `pyshacl` | `validation/shacl_pyshacl.py` | pyshacl + rdflib (`pip install triplets[validation]`) | **reference** — spec-complete, rdflib-based. `store="oxigraph"` loads the data graph through the oxigraph SPARQL engine's cached store (identical results; opt in only when the store is already loaded for SPARQL) |
| `pandas` | `validation/shacl_pandas.py` | core (+`sparql` extra for sh:sparql rules) | compiled-IR executor for debugging; **complete registry** — `sh:sparql` delegated to `triplets.sparql` (`max_workers` parallelizes those queries), `sh:node` expanded at compile time and run against the referenced value nodes (the focus node on a node shape), `sh:nodeKind` decided by the rdf_map schema (value form when schema is silent). Explicit `engine="pandas"` |
| `polars` | `validation/shacl_polars.py` | polars | compiled-IR executor for performance: one LazyFrame plan per constraint, single `polars.collect_all` (parallel, common subplans eliminated). Same semantics as pandas; nested/query components delegate to the pandas implementations. The fast in-memory default |
| `duckdb` | `validation/shacl_duckdb.py` | duckdb | compiled-IR executor for **larger-than-memory** data: one SQL query per constraint against the connection's triplets table (streams/spills via DuckDB's executor; SPARQL targets and the delegated components materialize the scoped table). Defaults come from the connection (`duckdb.connect(table=..., schema=...)`); call keywords `table`/`schema`/`table_name` override. Accepts a connection or registers any frame. Constraints batch 100-per-`UNION ALL` statement — explicit choice (`engine="duckdb"`, not in auto) when the data does not fit in memory |

Auto order: `polars → pandas → pyshacl` (first importable).
`engine="reference"` always gives the pure pyshacl view. Custom
engines via `triplets.validation.register_engine(name, module)`; an engine's own
options are the named parameters of its `validate`.

## Compile Once (`shacl_ir.py`)

Shapes are parsed by rdflib **exactly once** into `CompiledShapes`, cached by
content hash of the shape sources and their file names:

```
shapes.ttl ──rdflib──► CompiledShapes
                        ├── graph  (rdflib shapes graph — what pyshacl consumes)
                        ├── ir     (flat constraint table — what the vectorized engines consume)
                        ├── hash   (content hash of the shape sources)
                        ├── sources  (shape file names — the run's `references`)
                        ├── plans  {engine name → compiled artifact, filled lazily}
                        ├── deactivated  (shape ids switched off: the graph's sh:deactivated true)
                        └── active(deactivated_shapes) ──► CompiledShapes  (the run's rule set, cached per set)
```

The IR is a pandas DataFrame, one row per shape × target × constraint component.
`compiled.ir` is inspectable (see `examples/shacl_validation.py`); the engine
registries that consume it are internal.

| field | type | meaning |
|-------|------|---------|
| `shape_id` | str | full shape IRI (blank-node id for anonymous property shapes) — becomes `SOURCE_SHAPE` in reports and the join key for `enrich` |
| `shapes` | tuple[str] | lineage: the shape ids whose switch-off removes the row, outermost first — NodeShape → property shape → `sh:node` target / logical member → the defining shape, then a `sh:sparql` row's constraint node (nested row dicts carry it too) |
| `target_on` | str | what the shape applies to, read by `target_by`: a Type name, a KEY, an ID or a SPARQL target's query |
| `target_by` | `"Type"` / `"KEY"` / `"VALUE"` / `"ID"` / `"SPARQL"` | how the rows are picked: `Type` = objects of that Type (`sh:targetClass`; subclasses with `inheritance`); `KEY` = the IDs having that KEY (`sh:targetSubjectsOf`); `VALUE` = the VALUEs under that KEY (`sh:targetObjectsOf` — referenced objects, described in the data or not; literal values too; under `Type` or an enumeration KEY the IRI each VALUE stands for, `…CIM100#Bay`, which is the `ID` of its findings); `ID` = that one ID (`sh:targetNode`; `urn:uuid:` stripped, any other IRI verbatim — it need not occur in the data, the ENTSO-E shapes use a class IRI as the focus of a dataset-wide `sh:sparql`; under `sh:inversePath rdf:type` a class IRI — from any target — has its instances as values, and under the inverse of an enumeration KEY an enumeration value IRI the objects holding it; the IRI is the one the local `VALUE` stands for: the name's schema namespace, else `undefined_namespace`); `SPARQL` = the IDs the target's `sh:select` projects as `?this` (`target_on` = the `PREFIX` header from `sh:prefixes` → `sh:declare` + the select text), resolved per run on `triplets.sparql` |
| `path` | str \| None | the property as one triplet KEY (local name); None for node-level constraints (`sh:closed`, node-level `sh:sparql`, a value constraint — `sh:in`, `sh:class`, `sh:datatype`, … — and `sh:node` / `sh:or` / `sh:and` / `sh:xone` / `sh:not` on the NodeShape, which judge the focus) |
| `inverse` | bool | `sh:inversePath` — engines swap the FOCUS/VALUE direction |
| `via_type` | bool | the `( assoc rdf:type )` sequence path: the value nodes are the referenced objects' *types* |
| `component` | str | the dispatch key (`"sh:minCount"`, …) — see the matrix below |
| `params` | object | component parameter, shape varies (next table) |
| `severity` | str | local name of `sh:severity`, default `"Violation"` applied at compile time |
| `message` | str \| None | `sh:message` (several: sorted, newline-joined); engines substitute their own default text when None; a `sh:sparql` message keeps its `{?name}` placeholders here, filled per solution at run time |
| `name`, `description` | str \| None | `sh:name`/`sh:description` with parent-NodeShape inheritance — read only by `context.enrich`, never by engines |

A nested row dict without a `path` below a property shape's `sh:node` or logical operator
also has `focus_path`:
the `(path, inverse, via_type)` of that property shape, whose value nodes are its focus
nodes. The engines read those value nodes as that path reads them.

`params` per component:

| components | `params` shape |
|------------|----------------|
| `sh:minCount` `sh:maxCount` `sh:minLength` `sh:maxLength` | int |
| `sh:minInclusive` `sh:maxInclusive` `sh:minExclusive` `sh:maxExclusive` | float (the value of a numeric literal); `(space, lexical form)` for a date or dateTime bound (`("date", "2020-01-01")`, `("dateTime", "2020-01-01T00:00:00+00:00")`); a bound in no value space compiles to no row and is named in `skipped_shapes` |
| `sh:datatype` (`"xsd:float"`), `sh:class`, `sh:nodeKind`, `sh:pattern` (`sh:flags` folded in: `q` quotes the pattern, `i` `m` `s` an inline `(?ims)` prefix; any other flag skips the shape), `sh:equals` `sh:disjoint` `sh:lessThan` `sh:lessThanOrEquals` (the other path's KEY) | str; `(KEY, space)` for `sh:lessThan` / `sh:lessThanOrEquals` on a property shape with an XSD `sh:datatype` (`("Switch.retiredDate", "date")`, `""` for a type in no value space) |
| `sh:in` (list), `sh:hasValue` (one) | the members' rdflib terms (`URIRef` / `Literal`: the text with its term kind); the engines read them as the VALUEs they stand for on the path (`shacl_ir.member_values`). A schema enumeration's `sh:in` lists its value names |
| `sh:closed` | list[str] — the **fully resolved** allowed KEY list: every `sh:ignoredProperties` list + every direct non-inverse `sh:property` path of the shape, resolved at compile time (paths reached through `sh:node` are not included); the vectorized engines always allow `Type` (rdf:type) on top |
| `sh:or` / `sh:and` / `sh:xone` | list[list[dict]] — one inner list of nested IR row dicts per alternative |
| `sh:not` | list[dict] — nested IR row dicts |
| `sh:node` | `{"shape": local name, "rows": [nested IR row dicts]}` — the referenced shape expanded at compile time, run against the value nodes (the focus node on a node shape); one finding per non-conforming value node |
| `sh:property` | `{"shape": local name, "rows": [nested IR row dicts]}` — a property shape's own property shapes (and its `sh:closed`), run against its value nodes; their findings are reported as they are, with the value node as `ID` |
| `sh:sparql` | `{"select": SELECT text with `$this`/`$PATH` placeholders, "prefixes": resolved `PREFIX` header, "path": full IRI of the owning `sh:path` or None}` |

Each value of a parameter is a constraint of its own (SHACL §4.1): two
`sh:node` shapes, two `sh:or` lists or two `sh:pattern` values compile to two
rows. One malformed shape does not stop the validation of the others. The
compile runs these load checks, each one pyshacl refuses the whole shapes graph
for (`ConstraintLoadError` / `ShapeLoadError`) or fails its run on: a parameter taken once
(`sh:path`, `sh:minCount`, `sh:maxCount`, `sh:datatype`, `sh:nodeKind`,
`sh:in`, `sh:minLength`, `sh:maxLength`, `sh:closed`, `sh:deactivated`,
`sh:uniqueLang`, `sh:languageIn`, `sh:qualifiedMinCount`,
`sh:qualifiedMaxCount`) given twice, an empty `sh:or` / `sh:and` / `sh:xone`
list, a non-literal `sh:deactivated` or range bound (`sh:minInclusive` …
`sh:maxExclusive`), a `sh:minCount` / `sh:maxCount` / `sh:minLength` /
`sh:maxLength` value that is not a non-negative `xsd:integer`,
`sh:ignoredProperties` without `sh:closed`, a declared `sh:PropertyShape`
without `sh:path`. A shape that
fails one is skipped and named in `skipped_shapes` with the reason (`two
sh:path values`, `two sh:in lists`, `empty sh:or list`, `sh:PropertyShape
without sh:path`); the rest compiles and validates. The skip is the malformed
shape itself: a property shape alone, a node shape with its property shapes; a
logical operator over it is dropped as over any skipped part, and so is a
`sh:node` row whose target has nothing left (see below) — both decided at
compile time. A malformed shape no targeted shape reaches is listed the same
way. pyshacl validates a copy of the shapes graph without them: the malformed
shapes' triples, the references to them, the logical operators the compile
drops over them and the `sh:node` rows whose target has only malformed parts
left are removed, and `skipped_shapes` lists the same entries for them as the
vectorized engines. pyshacl still refuses the graph for a malformed shape
reached through `sh:qualifiedValueShape` (its owner keeps
`sh:qualifiedMinCount` / `sh:qualifiedMaxCount` without the shape). A range
bound that is a literal in no value space is not malformed: pyshacl evaluates
it (see Known engine gaps).

The logical operators report one row per non-conforming focus node on a node
shape (no `KEY`) and one per non-conforming value node in a property shape
(`VALUE` = the value node), with the operator's shape, severity and message.
In a property shape, each value node is a focus node of the members, as below
`sh:node`: a member without its own `sh:path` judges the value node itself
(`sh:hasValue`: the value node is the value), a member with its own `sh:path`
judges the value node's own values. A member without its own `sh:path` that holds a
component only a property shape has (`sh:equals`, `sh:disjoint`, `sh:lessThan`,
`sh:lessThanOrEquals`, the counts) is not evaluated, as on a node shape: the operator
is named in `skipped_shapes`. `sh:and` holds when
every member does, `sh:xone` when exactly one alternative does; an empty
(switched-off) alternative holds for every node.

Compile-time behaviors worth knowing: a NodeShape with several `sh:targetClass`
(the ENTSO-E profiles do this) emits every row once per target class; shape
reference cycles through `sh:node` / `sh:or` / `sh:and` / `sh:not` are detected,
warned about, and dropped; supported `sh:path` forms are a direct IRI,
`sh:inversePath`, the `( assoc rdf:type )` sequence, and `sh:alternativePath`
only when every member resolves to the same one of these forms — one property
in several namespaces, as the ENTSO-E profiles write it (any other path form
warns and skips the property shape — pyshacl covers it). One walker compiles every shape
— the targeted NodeShape, its property shapes, a shape referenced through
`sh:node`, a member of `sh:or` / `sh:and` / `sh:xone` / `sh:not`: `sh:closed`,
`sh:sparql`, the value constraints, `sh:node` and the logical operators on the NodeShape itself judge
its focus nodes; a
member or referenced shape with its own `sh:property` judges the same focus at
node level. A property shape with its own `sh:property` runs those property
shapes on its value nodes: below a `sh:node` target or a logical member (a
shape judged for conformance) as a `sh:node` row — one finding per
non-conforming value node, on the referring focus (SHACL §4.7.1); reached from
the targeted NodeShape through `sh:property` only, as a `sh:property` row whose
property shapes report their own findings on the value nodes (§4.7.2).

Terms no engine implements (`sh:qualifiedValueShape`, `sh:qualifiedMinCount`,
`sh:qualifiedMaxCount`, `sh:uniqueLang`, `sh:languageIn`) compile to rows with
`params` None: the engines skip them and the run metadata names them in
`skipped_components`. A logical operator whose member the IR cannot express —
such a term anywhere in it, a bare IRI with no shape triples, a part of it
already skipped (a dropped operator, an inexpressible `sh:path`) — is not
evaluated at all (judging the expressible part would fire on every focus
node): the row is dropped and named in `skipped_shapes`, the shape's other
constraints still run. A value constraint declared on a node shape itself
(`sh:in`, `sh:hasValue`, `sh:class`, `sh:datatype`, `sh:nodeKind`, `sh:pattern`,
the lengths and ranges) judges the focus node as its value node (SHACL §2.3.2),
in the form the target gives it: an ID, the IRI a class or enumeration name
stands for, or a literal VALUE of a `sh:targetObjectsOf` attribute. Its finding
has no KEY and no VALUE (the focus is the ID). An IRI focus fails every
`sh:datatype`; `sh:pattern` and the lengths read the IRI the export writes
for it, as on a reference path. Below a property shape's `sh:node` or logical
operator, the focus nodes are that path's values, read as that path reads them; a
value constraint judges each of them, so `sh:hasValue` requires each value to be
the given value. A value constraint is not evaluated, and is named in
`skipped_shapes`, where the rows cannot tell the focus node's term kind: on a
literal `sh:targetNode` and on a SPARQL target. So are the counts and
property pairs (`sh:equals`, `sh:disjoint`, `sh:lessThan*`) on a node shape. A `sh:node` row whose target has nothing left but skipped parts would conform on
every node: it is dropped and named the same way (`<shape>: sh:node target
<target> not evaluated`).

Every shape compiles, `sh:deactivated` or not. `compiled.deactivated` lists the
shapes the graph declares `sh:deactivated`; `compiled.active(deactivated_shapes)`
is the run's rule set with exactly that argument switched off — None: the
declared set, `[]`: nothing (every shape runs, the declared ones included), a
shape IRI or any list: it replaces the declared set. Rows whose lineage meets a
switched-off shape are dropped; a switched-off `sh:or` / `sh:and` / `sh:xone`
member or `sh:node` target empties and conforms, a switched-off `sh:not` shape empties and
flags every node it judges (as pyshacl); under `sh:closed` a switched-off
property shape's path stays declared. The filtered compile is cached per set on
the one compile: the compile's `hash`, its own `plans`; with nothing declared
and nothing chosen `active()` is the compile itself. Truthiness follows pyshacl
(`bool(literal.value)`): `true`, a non-empty plain literal — so a plain
`"false"` deactivates — or a non-zero number; `"false"^^xsd:boolean` and an
ill-typed literal (no value) do not; a non-literal or a second value makes the
shape malformed: it is skipped (see above). A malformed shape switched off is
not evaluated and not listed; switched on, every engine skips it with the reason. An id that names no shape in
the graph is logged as a warning. pyshacl validates a copy of the shapes graph
carrying exactly the chosen set as `sh:deactivated true` when it differs from
the declared one; the shapes embedded in the SHACL report carry the same flags.
Rows that differ only in lineage (one property shape under two node shapes with
a common target) run once. Each `skipped_shapes` entry carries its lineage too,
so a switched-off shape takes its entries along; the operator drop rule is
decided at compile time.

`CompiledShapes.plans` is where each engine caches its own compiled artifact
(the polars/duckdb `split_rules` partition) — re-validating new data against
the same shapes never recompiles anything.

### Component coverage per engine

The shared contract lives in `shacl_ir`: `KNOWN_COMPONENTS` (all 28 keys) and
`FALLBACK_COMPONENTS` (`sh:or/and/xone/not/node/property/sparql` — the nested/query components
every vectorized engine delegates to the pandas implementations via
`split_rules`). A test (`test_shacl_ir.py::test_component_registries_agree`)
pins the registries together:

| engine | registry | coverage |
|--------|----------|----------|
| pandas | `CONSTRAINT_VALIDATORS` | all 28 (the fallback target) |
| polars | `PLAN_BUILDERS` (+ `BATCH_BUILDERS` fast path) | 21 vectorized + 7 delegated |
| duckdb | `SQL_BUILDERS` | 21 vectorized + 7 delegated |
| pyshacl | consumes `compiled.graph`, not the IR | full spec; report vocabulary mapped back via `shacl_report._COMPONENT_MAP` |

The compile cache participates in the shared engine-state lifecycle:
`triplets.clear_caches()` drops cached `CompiledShapes` (with their plans)
together with the SPARQL engines' loaded state, and
`with triplets.cache_scope():` bounds the state created inside the block —
see [sparql.md](sparql.md).

```python
compiled = triplets.validation.shacl.compile(["equipment.ttl", "topology.ttl"])
triplets.validation.shacl.validate(data_a, compiled)
triplets.validation.shacl.validate(data_b, compiled)   # shapes parsed once, plans reused
triplets.validation.shacl.validate(data_b, compiled, deactivated_shapes=["http://example.org/OptionalShape"])
```

## Engine Contract

Every engine module implements:

```
validate(data, compiled: CompiledShapes, rdf_map=None, data_scope=None, ancestors=None, **kwargs) → violations DataFrame
```

`rdf_map` is the scoped, merged schema (`scoped_rdf_map`), `ancestors` the
`class_ancestors` map (None = exact `rdf:type`). `shacl.validate` hands the
engines `compiled.active(...)`, the rule set with the switched-off shapes
already removed; an engine called directly with the full compile validates
them too.

- **pyshacl** consumes `compiled.graph` without its malformed shapes (data goes through `_rdflib_loader`);
  `ancestors` becomes its `ont_graph`. Its report keeps the top-level results and
  drops the nested `sh:detail` explanations, one row per finding like the vectorized engines.
  A blank-node `sh:resultPath` (inverse, sequence or alternative path) reads as the KEY it resolves to.
- **pandas/polars/duckdb** consume `compiled.ir` — they never touch rdflib and
  read the raw string `VALUE`s directly (`rdf_map` decides `sh:nodeKind` and
  types the graph of their sh:sparql and SPARQL target delegation); `ancestors`
  becomes the class-membership index.
- **sh:sparql IR rows**: pyshacl evaluates them natively (`advanced=True`).
  The vectorized engines delegate them to `triplets.sparql` (auto order:
  qlever when built, else oxigraph when installed, else rdflib): the data is
  loaded into one dataset, each constraint runs as a single SELECT with the
  focus nodes bound via `VALUES ?this {...}` opening the WHERE group (the
  authored pattern starts from the focus nodes) and `$PATH` substituted from
  the IR. Value focus nodes (below a property shape's `sh:node`, `sh:property`
  or logical operator, or of a `sh:targetObjectsOf` KEY) are bound that way only
  when they are object IDs: a schema Association's values without a value
  prefix, an inverse path's subjects. Every other value — a literal, a class or
  enumeration name, a value of a KEY the schema lacks or without a schema, of an
  Association with a value prefix — is never written into the query: the IDs
  holding the values are bound, the engine reads the values from its store, and
  each solution names the ID and the value. That value fails each stored value of
  the ID the N-Quads export writes as the same term or that it equals in the KEY's
  schema datatype (`value_space.value_reader`: a text in the datatype's lexical
  space, numbers as numbers, a float as float32, a date as its day and zone, a
  dateTime as its instant, a zoned one never equal to an unzoned one, `1` as
  `true`), so a value the
  engine returns in its own text (`-1.50` as `-1.5`, `Z` as `+00:00`, qlever's
  `xsd:decimal`) fails the value stored.
  `max_workers=N` runs the constraint queries in parallel:
  forked processes on rdflib (copy-on-write sharing of the dataset; threads
  don't help rdflib — it is GIL-bound pure Python), threads on oxigraph and
  qlever (they release the GIL while evaluating over one shared store).
  Queries a strict engine rejects fall back to rdflib and do not run in
  parallel: a shapes file with many rejected queries can be slower with
  `max_workers` (GIL-bound fallbacks).
  For sh:sparql-heavy profiles build the qlever extension or
  `pip install triplets[oxigraph]`; the rdflib fallback runs in minutes.
  **No query fixing**: constraint queries run exactly as authored. A
  constraint query a strict engine rejects is reported as a
  `triplets:invalidSparql` Warning row naming the shape and is still
  evaluated on the lenient rdflib engine. A query rdflib cannot parse either
  (an undeclared prefix, a syntax error) runs on no engine: its constraint or
  SPARQL target gets a `triplets:invalidSparql` Violation and the other shapes
  run — `engine="pyshacl"` checks the queries before pyshacl starts and leaves
  those out. Under a logical operator, `sh:node` or `sh:property` such a query
  gets the same row and judges no node: the member left without it is
  satisfied. Past that check, `engine="pyshacl"` stops at the
  first query pyshacl itself does not accept (its `ValidationFailure`, e.g. a
  nested SELECT that does not project `$this`) and names no shape: the run
  returns one `triplets:validationFailure` Violation row with pyshacl's reason,
  without a focus node or `SOURCE_SHAPE`, and no other pyshacl finding; the
  reason is also a `skipped_shapes` entry of the run metadata (a SARIF
  configuration notification), so the run says it is partial. pyshacl reports
  other causes than a query the same way, hence a type of its own.
- **SPARQL targets** (`target_by="SPARQL"`) run the same way: each distinct
  target query once per run over the (scoped) data, its `?this` column the
  focus nodes. A target query a strict engine rejects gets the same Warning
  row and is evaluated on rdflib; one no engine can run gives a
  `triplets:invalidSparql` Violation naming the NodeShape, which then has no
  focus; so does a query that projects no `?this`. Every NodeShape sharing
  the query gets its own row. Prefixes come only from the `sh:declare` entries
  of the target's `sh:prefixes` node (pyshacl also takes those of every
  `owl:Ontology` when that node declares none). A query matching a typed
  literal (`md:Model.profile "…"^^xsd:anyURI` in the Header shapes,
  `cim:TransformerEnd.endNumber 3`) matches only when the `rdf_map` scope
  types that KEY — pyshacl sees the same graph.

## The Lexical-Form Datatype Deviation

A deliberate divergence from pyshacl. rdflib compares a literal's
*declared* datatype, so `"1"^^xsd:float` is simply valid — the vectorized
engines see the raw lexical form and can judge it. Two levels:

| Finding | Example (declared `xsd:float`) | `VIOLATION_TYPE` | `SEVERITY` |
|---------|-------------------------------|------------------|------------|
| outside the lexical space | `"abc"` | `sh:datatype` | shape's declared severity |
| valid but narrower/non-canonical form | `"1"` (integer form) | `triplets:lexicalForm` | `Warning` |

A nested datatype check (a member of `sh:and` / `sh:or` / `sh:xone` / `sh:not`,
a shape referenced through `sh:node`) decides conformance on the lexical space
only: `"1"` satisfies `xsd:float` there, as in pyshacl, and no Warning is
reported for it. The `sh:datatype` of a property shape, also one reached through
`sh:property`, reports the Warning.

The vectorized engines check both levels inline. pyshacl gets the pandas
datatype check as a supplement (duplicates dropped on
`[ID, KEY, VALUE, VIOLATION_TYPE, SOURCE_SHAPE, SEVERITY]`).
`shacl.validate(..., lexical=False)` skips the `triplets:lexicalForm` level on
every engine and pyshacl's supplement; values
outside the lexical space stay `sh:datatype` violations on the vectorized engines.
Parity tests treat `triplets:lexicalForm` rows as documented extras: engines
must never *lose* a violation pyshacl reports.

`xsd:anyURI` values are literals (the schema entry type decides, not the
datatype), so they get the same lexical check: an IRI reference (RFC 3987,
relative and non-ASCII allowed) — no controls, space, DEL or ``<>"{}|^`\``, and
`%` only as a `%XX` escape. `"has space"^^xsd:anyURI` is an `sh:datatype`
violation on every engine; `xsd:string` stays unchecked.

`rdf_map` + `rdf_map_scope` matter for the pyshacl path: without them every
literal `VALUE` is an untyped string (references that look like a UUID or
absolute IRI stay IRIs), so `sh:datatype xsd:float` trips on everything;
with them the N-Quads export attaches the scoped profiles' `xsd` types and only
genuinely broken values fail.

## Result Structure

Every validation returns the canonical violations DataFrame — **empty =
conforms** — identical across all engines:

| Column | Meaning |
|--------|---------|
| `ID` | focus node (instance UUID, `urn:uuid:` stripped — `triplets.iri.local_id`) |
| `KEY` | property path (CIM short name, e.g. `IdentifiedObject.name`) |
| `VALUE` | offending value |
| `VIOLATION_TYPE` | constraint component (`sh:minCount`, `sh:datatype`, `triplets:lexicalForm`, `triplets:invalidSparql`, `triplets:validationFailure`, ...) |
| `MESSAGE` | message from the shape |
| `SEVERITY` | `Violation` / `Warning` / `Info` |
| `SOURCE_SHAPE` | shape URI that produced the result |

plus `EXPECTED` (what the constraint requires, worded from the rule) and
`MESSAGE_SOURCE` (authored `sh:message` or engine text), both from the rules
alone, `INSTANCE_ID` (the instance to fix: one that states the finding's triple; empty for a
SHACL finding of no stated triple in a run of several instances, see [What the reports count](#what-the-reports-count)), and,
for the schema validations, `PROFILE` (the list of scoped section
keys, `["EQ", "OP", "SC"]`; the reports format it for display). What a finding
found in the data (`TARGET`) is added by `enrich`.

Two term-kind columns appear where no schema entry gives the kind; their values
are `triplets.iri.TERM_KINDS` (`class`, `enum`, `reference`, `literal`), and the
SHACL report writes `sh:value` / `sh:focusNode` by them:

- `VALUE_KIND` on a frame with `sh:sparql` findings: the kind of the `?value`
  binding (empty on other rows).
- `ID_KIND` on a frame with a literal focus node, per row: a focus a
  `sh:targetObjectsOf` KEY gives has the term kind the export writes for that
  value — `literal` for an Attribute, or for a KEY the schema lacks when the text
  is no IRI or UUID; when the shape's other targets give the same text as a node,
  a subject in the data is the node. `reference` on the other rows.

### What the reports count

One row of the frame is one finding: one thing to fix in one file. Every total in every export is
the number of rows, so the frame, SARIF, the SHACL report, CSV and Excel give the same number. Each
quantity answers one question of the reader:

| Quantity | Counted by | Question it answers | Where |
|---|---|---|---|
| Issue | rule: `SOURCE_SHAPE` + `VIOLATION_TYPE` | What kind of problem is this? One alert, one thing to understand | a grouped SARIF result |
| Finding | row | How much is there to fix? The total to compare between runs | rows of the frame, CSV and Excel; `sh:result`; SARIF `occurrenceCount`, `properties.count`, the `(N×)` of the rule title and `[context_count]` |
| Object | distinct `ID` | Is it one object or many? | the second number of `[context_count]` |
| Sample | row, first 3 + last 3 | What exactly is wrong? | `[context_examples]`, `sampleIDs`, `sampleValues` |
| Place | `SOURCE_URI` + `SOURCE_LINE` of a sample | Where do I fix it? | SARIF `locations` |

- **Samples are findings, not objects.** One object can have several bad values under one rule,
  and one `ID` can be in two files: each is a separate fix. The `ID` is not always the bad
  object: a `sh:sparql` rule can have a constant as its focus node and give the bad object
  as `VALUE`.
- **Identical findings are one row within a run**: the same `ID`, `KEY`, `VALUE`, constraint, shape and
  severity (for `sh:sparql` also the message), in the same instance.
- **The same error in two files is two findings**, so one run names every file to fix, as a run
  per file does. The schema validations run per instance. `shacl.validate` judges the merged graph, then gives a finding whose triple (`ID`,
  `KEY`, `VALUE`) several instances of the `data_scope` state a row for each, with its
  `INSTANCE_ID`. A SHACL processor gives one result there, so its count can be lower. A finding
  of no stated triple stays one row: an absent property, a count, a value found over an inverse
  or sequence path. It has an `INSTANCE_ID` only in a run of one instance (`data_scope=[one]`),
  where every finding is that instance's. The triple is matched by its text: where `pyshacl` returns a typed literal
  normalised (`1.50` as `1.5`), its finding also stays one row.
- **`concat_violations` keeps every row.** Runs that share data can repeat a finding, and two
  runs can give equal rows that are separate facts ("this model has two GeographicalRegions", true of each
  model). Only the caller knows which, so a caller that splits one validation into
  overlapping runs removes the repeats.

Violations DataFrames export like any other DataFrame (`export_to_csv`, Excel, ...),
as a standard `sh:ValidationReport` (`violations.validation.report.to_shacl_report(...)` — the
exact inverse of the pyshacl report mapping in `shacl_report.py`) or as SARIF 2.1.0
(`violations.validation.report.to_sarif(...)`, see below). Source positions come from one shared
pass — `violations.validation.report.locate(sources=...)` stamps `LOCATION_COLUMNS` onto the frame;
both exports run it automatically when given `sources=` and stamp only what the frame
lacks: the three `SOURCE_*` columns, when all are on the frame, are kept as they are. The
SARIF export also locates the `TARGET_*` columns whenever the frame has a `TARGET_ID` and
no located referenced object. The SHACL report writes no referenced-object location: it
reads the sources only when the `SOURCE_*` columns are missing.

**Enrich before locate.** A finding names its instance (`INSTANCE_ID`); `enrich`, given
the data the run read, turns it into the instance's file name (`INSTANCE_LABEL`), and
`locate` puts the finding in that file. A frame located before `enrich` has no file to go by: each finding lands at the
first definition of its `ID` in read order, which for an `ID` two files share (a reused
header ID) is the first file's. An export given `data=` and `sources=` enriches first.
Name the sources as they were parsed: `INSTANCE_LABEL` is the parsed file name (the path as
given to the parser, a zip member as `<zip file name>/<member name>`) and must equal a
source's name exactly — `grid.xml` and `./grid.xml`, or a relative and an absolute path,
are different names, and a finding whose label names no source falls back to the first
definition. The columns:

| Columns | Content |
|---------|---------|
| `SOURCE_URI`, `SOURCE_LINE`, `SOURCE_SNIPPET` | the finding: file, line and line text of the violated property element, in whichever file holds it for the object (an SSH property of an object an EQ file defines), else of the object definition (`ID`). A row whose `INSTANCE_LABEL` (from `enrich`) names one of the sources is located in that file first — two files sharing an `ID` each get their own findings; a finding of an absent property (`sh:minCount`, `xsd:minOccurs`) is located at the definition. A finding whose `ID` is no object of the data but whose `VALUE` is one — a check over the whole data reported on a constant `sh:targetNode` — is located at the definition of the object it names (`TARGET_ID`, from `enrich`). The file is the source name as given; a file in a zip is `<zip file name>/<member name>` (`grid.zip/models/grid.xml`, the zip's name without directories) — the name `INSTANCE_LABEL` and the run's `source` have for it |
| `TARGET_URI`, `TARGET_LINE`, `TARGET_SNIPPET` | the referenced object found in the data (`TARGET_ID`, from `enrich`): its definition, from the same pass; null without a `TARGET_ID` |

The name of a file in a zip holds the zip's file name only: two zips with the same
file name in different directories and the same member give one name, and a zip in a
zip gives the inner zip's name.

An object's definition is the first `rdf:ID` or `rdf:about` element with its id, in the
order the sources are read (the plain files as given, then the members of the zips): for
an object written in several files (an `rdf:about` element in the SSH, the `rdf:ID`
element in the EQ) the file read first gives the position. The pass stops once every object and every searched property element is found.

The SHACL report serializes via rdflib: `format=None` (default) derives the format
from the path suffix (`.ttl` → turtle, `.xml`/`.rdf` → RDF/XML, …); an explicit
`format=` always wins.

**Validation-run metadata** is stamped once, by the validation function, onto
the returned frame as `violations.attrs["validation"]`. Every report exporter
reads it, so all formats tell the same story; `concat_violations(frames)`
joins the frames of several runs of one constraint language and merges their
metadata (earliest start, latest end, counts once per rule set, lists
united, differing values kept as the list of distinct values, None is no
value). A joined frame joins again — the frame of `validate_by_header` is
one — and the result is the same however the runs are grouped:

| key | meaning |
|-----|---------|
| `started_at` / `generated_at` / `duration_seconds` | validation start/end (UTC, Zulu form) and wall-clock duration of the run — `shacl.validate` excludes the shapes compilation (cache-independent); the schema validations include `schema.compile` / `schema.compile_associations` |
| `engine` | the engine that produced the report |
| `creator` | tool + version |
| `source` | data file names (from the data's Distribution `label` meta rows; a file read from a zip is `<zip file name>/<label>`) |
| `references` | the shape file names given to the run, sorted, each name once (`[]` for a Graph; a compile is cached per content and names); the schema validations: the `rdf_map` file name, `"rdf_map"` for a dict (`triplets.validation.schema.schema_name(rdf_map)`) |
| `compiled_hash` | the shape files' content hash (`CompiledShapes.hash`, the same with any `deactivated_shapes`); a schema compile: the schema content, profiles and options — the same under any file name |
| `deactivated_shapes` | the shape ids the run switched off, sorted (`[]` = every shape ran); the run's rule set is `compiled_hash` + `deactivated_shapes` — `concat_violations` counts shapes and constraints once per rule set |
| `node_shapes` / `constraints` | count of NodeShapes not switched off / distinct constraints of the run's rule set (IR rows that differ only in lineage count once) |
| `profiles` | the section keys the run used, a list (None = root entries, or no rdf_map) |
| `inheritance` | whether class inheritance was applied — `shacl.validate`: an rdf_map scope with classes and `inheritance=True`; `schema.validate_associations`: the `inheritance` flag |
| `ignored_references` | `schema.validate_associations` only: the KEYs and classes whose references the run did not check, sorted (`[]` = none) |
| `skipped_shapes` | what THIS run did not evaluate as written: keys whose datatype differs between the merged profiles (every engine); shapes reached only through a `sh:target` without `sh:select`, `sh:rule` shapes (not applied), inexpressible `sh:path` forms (a listed property shape's sibling constraints on the same NodeShape may still have run), range constraints whose bound is in no value space, the blank-node `sh:nodeKind` kinds, node-level value constraints on a focus of unknown term kind (a literal `sh:targetNode`, a SPARQL target), logical operators over a member the IR cannot express and `sh:node` rows whose target has nothing left but skipped parts; malformed shapes (the compile's load checks), each with the reason — for `engine="pyshacl"` (spec-complete) only the malformed shapes' entries and the operator / `sh:node` rows dropped over them; a shape switched off takes its entries along; association ranges no given profile defines (`schema.validate_associations`) |
| `aborted` | True when `abort_on_first` met a Violation; the report may then be partial |
| `relaxed_constraints` | checks the profile merge loosened: cardinality relaxed, enumeration values united (every engine) |
| `skipped_components` | constraint components the engine neither vectorizes nor delegates, and the terms the IR keeps as unimplemented rows (`sh:qualifiedValueShape`, …) |
| `rule_sets` | joined frames only: one `{compiled_hash, deactivated_shapes, node_shapes, constraints}` entry per rule set of the joined runs, which `node_shapes` / `constraints` sum. Not exported (SARIF properties, csv / excel sidecars) |
| `anonymous_shapes` | `{blank-node label: stable name}` of the violated shapes without an IRI — the shape part of their SARIF ruleIds. Not exported |
| `source_shapes` | `{shape id: N-Triples text}` — the defining triples (CBD) of each violated shape, blank-node labels as in `SOURCE_SHAPE`; `{}` for a schema run. Read by the SHACL report only (`shacl_report.shape_triples(text)` gives the graph) |

Every value is a plain Python value (str, number, bool, None, list, dict):
pandas copies `attrs` at every frame operation, and the copy stays cheap.

The coverage keys turn the compile/engine warnings into data: a report that
says "0 violations" also says whether every shape actually ran. Empty coverage
is stated, not implied — SARIF keeps the `[]`, the csv/excel metadata rows keep
a blank-valued row.

| exporter | carries the metadata as |
|----------|-------------------------|
| `to_shacl_report` | `prov:generatedAtTime`, `dcterms:creator` (tool + version + engine, e.g. `"triplets <version> (engine: polars)"`) / `source` / `references` on the report node (standard vocabulary only — counts/coverage stay in the tabular/SARIF forms) |
| `to_sarif` | `tool.driver.name` from `language` (`triplets-shacl` / `triplets-rdfs`), `invocations[].startTimeUtc`/`endTimeUtc`, one `invocations[].toolConfigurationNotifications` entry per `skipped_shapes` / `skipped_components` item, and the full run `properties` bag (engine, duration, counts, coverage) |
| `to_csv` | a `<name>_meta.<ext>` sidecar file with KEY,VALUE rows |
| `to_excel` | a second `metadata` sheet |

Every report export takes `export_to_memory=True` and returns BytesIO
object(s) with `.name` instead of touching the filesystem — the same
convention as `export_to_cimxml`/`export_to_csv` (`to_csv` returns a list:
data file + sidecar).

Every message states its origin with a prefix, and the constraint text is
never rewritten — raw `sh:message` / engine wording stays verbatim behind its
tag. Exactly one of `[shacl_message]`/`[engine_message]` appears per result —
the constraint text has one author:

| tag | carries |
|-----|---------|
| `[shacl_message]` | the shape's own `sh:message`, verbatim |
| `[engine_message]` | engine-worded constraint text (default messages, `triplets:*` tool findings) |
| `[shacl_profile]` / `[rdfs_profile]` | the scoped profiles the finding was checked against — the `PROFILE` column (schema validations) |
| `[shacl_expected]` | what the constraint requires, worded from the IR parameter (`one of: Bay, VoltageLevel`) — the `EXPECTED` column, stamped by the validation, no extra input needed |
| `[context_value]` | the offending value itself (the bad literal, or the reference) — self-contained errors, no need to open the instance data |
| `[context_message]` | what was actually found — reference targets (id, Type, name / dangling), duplicate values on maxCount — the `TARGET` column (context.enrich with `data=`); in SARIF the id of a located referenced object is an embedded link to its related location |
| `[context_object]` | the validated object (`Breaker BRK-1` — context.enrich) |
| `[shacl_description]` | the shape's `sh:description` (context.enrich) |
| `[schema_property]` | the rdf_map property (attribute/association) definition + multiplicity (context.enrich with `rdf_map=`) |
| `[schema_class]` | the rdf_map description of the object's class (context.enrich with `rdf_map=`) |
| `[context_location]` / `[context_snippet]` | source file + line, and the located line's text (locate pass) |
| `[shacl_path]` / `[context_count]` / `[context_examples]` | SARIF text only: the shape's declared path; for a grouped result the number of findings and of objects (`2428 finding(s), 1214 object(s)`), and sample findings (see [What the reports count](#what-the-reports-count)) |

Report size is controlled by existing dials, no dedicated flags: SARIF groups
by default (`group=True` — repeated entries like `[schema_class]` appear once
per rule, not per violation; `group=False` opts into the verbose per-violation
form). The SHACL report cannot group (one `sh:result` per violating value is spec
semantics), but every message entry is column-driven — drop a column
(`violations.drop(columns=["CLASS_DESCRIPTION"])`) and its entry disappears;
enrichment itself is opt-in.

The SHACL report additionally **embeds the violated shapes' defining triples**
(CBD, stamped by `shacl.validate()` into the run metadata as `source_shapes`), so `sh:sourceShape` is
never an empty blank node — the `sh:in` list and every other constraint
parameter are machine-recoverable from the report alone. SARIF carries the
located line as the native `region.snippet.text`. All of this happens in the
post-validate/context/locate passes — the engine hot path is untouched.

The validation stamps the message/engine distinction as a `MESSAGE_SOURCE`
column (authored messages are known from the compiled IR); bare frames fall
back to the violation-type namespace. The SHACL report carries the tagged
entries as separate `sh:resultMessage`s (results stay one per
violation — merging them would break sh:ValidationReport semantics); SARIF
carries them as newline-separated blocks in one `message.text`, adds
`[context_count]` / `[context_examples]` blocks for grouped results, and puts the occurrence
count in the rule title (`SHACL Line completeness (8×)` — the ruleId stays stable,
so GitHub alert matching is unaffected).

The ruleId of a SHACL finding is
`<shape local name>-<8 hex digits of the SHA-1 of the shape IRI>/<constraint>`
(`ACLineSegment.r-cardinality-3b1f0c9a/sh:minCount`). It is a function of the shape
IRI alone: the same in every run, parse and engine, in any row order, with or without
findings of other shapes, for a single run, a joined frame and a frame without run
metadata. Shapes of one local name in several namespaces (`AllowedClasses-property`
of each profile) are separate rules.

A shape without an IRI (`sh:property [ … ]`) has a blank-node label that is new at
every parse, so its ruleId is made of the nearest named shape above it, its path and
eight hex digits of the SHA-1 of that shape's IRI and its own canonical definition
(`BreakerShape.IdentifiedObject.name-5c1d07aa/sh:minCount`; `BreakerShape-5c1d07aa/sh:or`
without a path, `shape-9e41b2c3/sh:closed` with no named shape above). Two anonymous
shapes of one parent, path and constraint are two rules. The same Turtle gives the
same ruleIds in every parse and on every engine; the names come from the run metadata
(`anonymous_shapes`), so a frame without it has the label in the ruleId.

`enrich` and `locate` preserve the attrs. On `to_shacl_report`, explicit
`report_source=` / `report_references=` override the stamped values (plain
labels — distinct from the `sources=` locate pass and the shapes object
`to_sarif(shapes=)` takes). Frames without the attrs (bare frames,
`report_to_violations` output) carry no run metadata in SARIF/csv/excel, and
their constraint language is read from the rows (`rdfs` when every
`SOURCE_SHAPE` is a schema shape, else `shacl`); the
SHACL report node still gets `prov:generatedAtTime` (export time) and
`dcterms:creator` — a standard report always says when and by what it was
written.

## Schema validation (`schema.validate` / `validate_structure` / `validate_associations`)

Validate data directly against the export schema (rdf_map) — no SHACL shapes
needed, no rdflib on this path:

```python
rdf_map = schemas.ENTSOE_CGMES_3_0_0_552_ED2
violations = triplets.validation.schema.validate_structure(data, rdf_map, rdf_map_scope=["EQ", "OP", "SC"])
violations = data.validation.schema.validate_structure(rdf_map, data_scope=[eq_id], rdf_map_scope="EQ",
                                                       engine="duckdb", report_undefined_keys=True)
violations = triplets.validation.schema.validate(       # both checks: the SSH with its EQ loaded
    data, rdf_map, [ssh_id], ["SSH"], target_data_scope=[eq_id], target_rdf_map_scope=["EQ"])
references = triplets.validation.schema.validate_associations(
    data, rdf_map, [ssh_id], ["SSH"], target_data_scope=[eq_id], target_rdf_map_scope=["EQ"])
references = triplets.validation.schema.validate_associations(   # every loaded instance, source and target
    data, rdf_map, rdf_map_scope=["SSH"], target_rdf_map_scope=["EQ"])
violations = cgmes_tools.validate_by_header(            # no check of the dataset names in isVersionOf
    data, schemas.ENTSOE_NC_2_5_0_552_ED1, ignored_references=["isVersionOf"])
compiled = triplets.validation.schema.compile(rdf_map, ["EQ", "OP", "SC"])     # cached
compiled = triplets.validation.schema.compile_associations(rdf_map, ["SSH"], ["EQ"])
```

**`schema.validate`** runs `validate_structure` and `validate_associations` with
the same `data_scope` and `rdf_map_scope` and joins them with `concat_violations`;
`structure=False` / `associations=False` skips one, and each keyword goes to the
validator that takes it. Structure needs only the instance itself; associations
are meaningful only when the referenced instances are loaded too (the EQ of an
SSH), so a single profile on its own gets `associations=False` or
`validate_structure`.

**`schema.validate_structure`: per instance, against the merged scoped profiles.**
Every instance in `data_scope` is validated on its own (None = every
instance). This is why the run is per instance: every CGMES 3.0 profile
serializes `IdentifiedObject.mRID` 1..1 — a union frame carries duplicate mRID
rows per re-declared object (false maxOccurs), while SSH's own mRID
requirement must be met by SSH's own rows, not EQ's. The checks are:
cardinality from the resolved `xsd:minOccours`/`xsd:maxOccours` (incl. mRID —
the schemas are profile-accurate: CGMES 2.4 declares it 0..1/not serialized,
CGMES 3.0/NCP 1..1), datatype lexical checks from `xsd:type`, enumeration
membership from `values`, and with `report_undefined_keys=True` keys an object
carries that no scoped profile defines for its class (`schema:domainIncludes`).
Class rules never widen to subclasses. Files that complete each other's objects
and are counted as one (a model split over a network and a state variable file
of one profile) go in as one instance: one `INSTANCE_ID` with its own
`Distribution` label, and `report.enrich` gets that same data.

**`schema.validate_associations`: reference types against target instances and
profiles.** Each source instance's associations (the source profiles, merged)
are checked with the referenced objects looked up in that instance and the
`target_data_scope` instances. A reference conforms when ANY type of its
object (RDF types are cumulative) is the range class or, with
`inheritance`, a subclass by `class_ancestors` over the source and target
profiles. A class none of those profiles defines cannot be decided: as the
range class, the association is listed in `skipped_shapes`; as the only types
of a referenced object, that reference is not judged (NC data checked with
only the NC profiles loaded refers into Grid objects whose classes no NC
profile defines). With `report_missing_targets=True`
(default) a reference to an object in neither the source nor the target
instances is a `triplets:missing` finding. Only associations stored in the
source instance are reported — EQ and SSH share object IDs, so a target file
re-declaring an object does not bring its rows into the source's report.

**`ignored_references=`** (`validate_associations`, and through `schema.validate` and
`validate_by_header`) names references not to check, neither for a missing object nor for
its type: an association KEY (`"isVersionOf"`, a dataset name no file holds as an object) or
the class that holds them (`"Dataset"`: every reference of a `Dataset` object, not the
references to one). The run compiles no rule for them and lists the names in its metadata
(`ignored_references`). A name the schema does not have is logged as a warning.

**`severity=`** (both schema validations) sets the `SEVERITY` of every
finding: `"Violation"` (default), `"Warning"` or `"Info"` — SARIF
`error` / `warning` / `note`, `sh:resultSeverity` in the SHACL report;
`has_violation` is False for a `"Warning"` or `"Info"` run. Any other value
raises `ValueError`. `triplets:lexicalForm` findings are always `Warning`.
`validate_by_header` forwards it to both runs.

Every schema finding carries the `INSTANCE_ID` it was found in (both schema
validations and `validate_by_header` run per instance), so two files sharing an
object ID — a header ID reused across files — report on their own instance.

The applied profiles land in `attrs["validation"]["profiles"]`, each
violation carries them as a list in the `PROFILE` column, reports carry
`[rdfs_profile] EQ, OP, SC` entries, and SARIF alert titles read
`RDFS <profiles> <Class> <attr> (N×)`. Schema shape ids carry the scope in
their namespace (`urn:triplets:schema:EQ:OP:SC#Breaker.IdentifiedObject.name`),
so findings of different scopes never share a rule; the SARIF ruleId is the scope, the
shape's local name and the constraint
(`EQ:OP:SC:Breaker.IdentifiedObject.name/xsd:minOccurs`; `Breaker.IdentifiedObject.name/xsd:minOccurs`
without a scope), with the profile names sorted: `rdf_map_scope=["OP", "EQ"]` and
`["EQ", "OP"]` are one rule (the shape id keeps the given order). `:` and `#` separate
the parts of a schema shape id; a section name is percent-encoded in it.
The same vectorized engines run everything (plans cached per compiled
schema); the pyshacl engine refuses schema-compiled IR. **Results do not
masquerade as SHACL**: constraint language `"rdfs"`, violation types
`xsd:minOccurs`/`xsd:maxOccurs`/`xsd:type`/`rdfs:range`/`schema:domainIncludes`/
`triplets:missing` — real vocabulary IRIs in `sh:sourceConstraintComponent`,
message tags `[rdfs_expected]`, `[rdfs_path]`, `[rdfs_profile]`, …

## CIM helpers (`triplets.cgmes_tools`)

The only code that reads instance headers, built on the generic calls:

```python
from triplets import cgmes_tools

cgmes_tools.declared_profiles(data, rdf_map)        # {INSTANCE_ID: ["EQ"], ...}
violations = cgmes_tools.validate_by_header(data, rdf_map)                      # a full model
violations = cgmes_tools.validate_by_header(data, rdf_map, associations=False)  # one profile
```

`declared_profiles` matches the header's profile-identity fields
(`Model.messageType`, `keyword`, `Model.profile`, `conformsTo`) against the
schema profiles' declared identity, with the legacy CGMES 2.4.15 profile-URL
substrings as fallback; an identifier several profiles share matches none.
`validate_by_header` runs `schema.validate` for each group of instances
declaring the same profiles (merged) — structure and, against every loaded
instance and its declared profiles, associations (`structure=` / `associations=`
switch each off) — and joins the runs with `concat_violations`. `data_scope=` selects
the validated instances; references still resolve in every loaded instance.
An instance whose header matches no profile is skipped and named in
`skipped_shapes`; `rdf_map_scope=` overrides the declared profiles for
header-less data.

## Shared Loading (`_rdflib_loader.py`)

SHACL and SPARQL reach rdflib through the same `load_dataset`, so a validation and
a query over the same data see an identical graph. SPARQL scopes after loading
(`scoped_graph`); the pyshacl engine filters the rows to `data_scope` before
loading, so data outside the scope is never exported or parsed:

| Function | Produces |
|----------|----------|
| `load_dataset(data, rdf_map=None, data_unchanged=False, store="memory", undefined_namespace=CIM_NS)` | `rdflib.Dataset` seeing the deduplicated union, one named graph per `INSTANCE_ID` (`urn:uuid:{INSTANCE_ID}`). `store="oxigraph"` backs it with the oxigraph SPARQL engine's cached store via oxrdflib (`"auto"`: oxigraph when installed) |
| `scoped_graph(dataset, data_scope=None)` | full union when `data_scope is None`; otherwise a concrete `Graph` holding just the scoped instances' named graphs (`sparql.query`'s `data_scope`, rdflib engine) |

## Call Sequence

```
data.validation.shacl.validate(shapes, rdf_map=..., rdf_map_scope=["EQ"])
|
'-> validation.shacl.validate(data, shapes, engine="auto", lexical=True)
    |
    |-> shacl.compile(shapes)                  # cached by content hash + file names
    |   '-> _load_shapes -> parse_ir           # rdflib parses ONCE
    |
    |-> scoped_rdf_map(rdf_map, rdf_map_scope) # the merged schema of the run
    |-> class_ancestors(rdf_map, rdf_map_scope)
    |
    |-> get_engine("auto")                     # polars (first importable)
    |   '-> shacl_polars.validate(data, compiled, scoped, data_scope, ancestors)
    |       # reads raw VALUEs; lexical findings emitted inline (lexical=False: no lexicalForm)
    |       # (pyshacl path instead: _scoped(data_scope) -> load_dataset ->
    |       #  pyshacl.validate(compiled.graph, ont_graph=ancestors as
    |       #  rdfs:subClassOf) -> report_to_violations)
    |
    |-> + shacl_pandas datatype/lexical supplement   # ONLY for engine="pyshacl", lexical=True
    '-> EXPECTED / MESSAGE_SOURCE, run metadata

validation.schema.validate_structure(data, rdf_map, data_scope, rdf_map_scope)
|-> schema.compile(rdf_map, rdf_map_scope)     # merged, cached
'-> one engine pass per instance (data_scope=[instance]), PROFILE = the scoped section keys

report.enrich(violations, data=, shapes=, rdf_map=, rdf_map_scope=, data_scope=)  # TARGET + context columns, a separate call
```

## File Layout

```
triplets/
|-- _rdflib_loader.py        # shared with sparql: load_dataset()
'-- validation/
    |-- __init__.py          # register_engine / get_engine, the shacl / schema / report submodules
    |-- shacl.py             # validate, compile, CompiledShapes
    |-- schema.py            # validate, validate_associations, compile, compile_associations
    |-- report.py            # enrich, locate, to_sarif / to_shacl_report / to_csv / to_excel, concat_violations
    |-- _core.py             # engine registry, engine pass, presentation and run metadata
    |-- schema_scope.py      # rdf_map_scope: profile resolution, merged schema, class_ancestors
    |-- schema_ir.py         # export schema -> CompiledShapes (compile, compile_associations)
    |-- shacl_ir.py          # shapes -> CompiledShapes (IR compiler, content-hash cache)
    |-- shacl_pyshacl.py     # reference engine: data + compiled.graph -> report
    |-- shacl_pandas.py      # compiled-IR executor (full registry; eager, debugging)
    |-- shacl_polars.py      # compiled-IR executor (lazy plans + collect_all, performance)
    |-- shacl_duckdb.py      # compiled-IR executor (SQL per constraint, larger-than-memory)
    |-- shacl_report.py      # ValidationReport <-> violations; multi-format export
    |-- context.py           # enrich (TARGET, instance/object/shape/schema context), concat_violations
    |-- locations.py         # violations -> source line/column (the sources= grep pass)
    '-- sarif.py             # violations -> SARIF 2.1.0 (grouped by default)
```

## Usage

```python
import pandas
import triplets
from triplets.export_schema import schemas

data = pandas.read_RDF(["grid.zip"])

# validate against a shapes file (format auto-detected by extension) — empty = conforms;
# the scoped profiles type the literals (and, with inheritance=True, give the class inheritance)
rdf_map = schemas.ENTSOE_CGMES_3_0_0_552_ED1
violations = data.validation.shacl.validate("shapes.ttl", rdf_map=rdf_map, rdf_map_scope=["EQ"])

# compile once, validate many
compiled = triplets.validation.shacl.compile(["equipment.ttl", "topology.ttl"])
violations = data.validation.shacl.validate(compiled)

# one compiled base, shapes switched off per run (the NC validation aggregates):
# each set is filtered from the same compile and cached on it
base = triplets.validation.shacl.compile(base_shape_files)
violations = data.validation.shacl.validate(base, deactivated_shapes=aggregate_off)

# data_scope filters to the named graphs (validated instances) — out-of-scope
# data is not loaded; include dependency instances for cross-instance references
one_instance = str(data["INSTANCE_ID"].astype(str).iloc[0])
violations = data.validation.shacl.validate("shapes.ttl", data_scope=[one_instance])

# rules per file: each file against its own rules, references (sh:class) over the whole data —
# the finding of a missing property then names the file that lacks it. The caller maps the
# files to their rules, from a header, a file name or a profile description
rules = {first_instance: "first.ttl", second_instance: "second.ttl"}
own = [data.validation.shacl.validate(shapes, data_scope=[instance]) for instance, shapes in rules.items()]
own = [found[found["VIOLATION_TYPE"] != "sh:class"] for found in own]        # the target can be in another file
references = data.validation.shacl.validate(list(rules.values()), components=("sh:class",))   # not on pyshacl
violations = triplets.validation.report.concat_violations([*own, references])

# engines: auto is polars -> pandas -> pyshacl; works on any input flavor
data.validation.shacl.validate("shapes.ttl", engine="pyshacl")      # or "polars" / "pandas" / "duckdb"
triplets.validation.shacl.validate(con, "shapes.ttl")          # DuckDB connection
violations = data.validation.shacl.validate("shapes.ttl", lexical=False)   # no triplets:lexicalForm Warnings (pyshacl: the pure report)

# pyshacl on the oxigraph engine's cached store (identical results; opt in
# when the store is already loaded for SPARQL — Memory is faster otherwise)
data.validation.shacl.validate("shapes.ttl", engine="pyshacl", store="oxigraph")

# the context pass, a separate call — TARGET (what was found), instance/file,
# object type/name, shape sh:name/sh:description and schema definition columns
violations = violations.validation.report.enrich(data=data, shapes=compiled, rdf_map=rdf_map, rdf_map_scope=["EQ"])

# SARIF 2.1.0 for GitHub / SonarQube / any SARIF viewer
violations.validation.report.to_sarif(path="report.sarif")
# located lines; absolute file names under the repository directory are
# written relative to it: artifactLocation.uri "models/grid.xml"
repository = "/srv/checkout/grid-models"
violations.validation.report.to_sarif(path="report.sarif", sources=[f"{repository}/models/grid.xml"],
                                      source_root=repository)

# standard sh:ValidationReport for SHACL tooling (format from path suffix,
# or format=); sources= adds an "[context_location] file line N" message per
# result (SHACL has no location vocabulary — plain-text messages travel
# everywhere); the dcterms metadata (timestamp, creator, data/shape file
# names) comes from violations.attrs — stamped by the validation, overridable
# with report_source=/report_references=
violations.validation.report.to_shacl_report(path="report.ttl", sources=["grid.zip"])
violations.validation.report.to_shacl_report(path="report.xml")  # RDF/XML via .xml
# sh:resultPath is the violated shape's own sh:path (a sequence, inverse or
# alternative path as its blank node, embedded with the shape); without it
# rdf_map= expands the KEY to its profile namespace
# (undefined_namespace for KEYs it lacks). rdf_map= writes sh:value of a reference
# or an enumeration KEY as an IRI (a plain literal without it), the terms
# export_to_nquads writes; report_to_violations(graph, rdf_map=rdf_map) reads
# them back as the VALUEs they were (without rdf_map it guesses: an http IRI
# with a "#" loses its namespace). With an ID prefix in the schema
# (terminology.md#prefixes) the findings hold the IDs as full IRIs, as validate
# read them after triplets.iri.absolute_ids, and round-trip as such
violations.validation.report.to_shacl_report(path="report.ttl", rdf_map=rdf_map)

# tabular exports with the same metadata: CSV writes a report_meta.csv
# sidecar, Excel a second "metadata" sheet
violations.validation.report.to_csv(path="report.csv")
violations.validation.report.to_excel(path="report.xlsx")

# the location pass standalone — LOCATION_COLUMNS (SOURCE_* for the finding, TARGET_*
# for the referenced object of an enriched reference finding), reused by both report
# exports; SOURCE_URI / TARGET_URI are the source names as given (a file in a zip:
# <zip file name>/<member name>)
violations = violations.validation.report.locate(sources=["grid.zip"])
```

pyshacl pass-through options (`inference`, `advanced`, `store`) are forwarded
as keyword arguments. Names the schema does not declare (every name without an
`rdf_map`) are written under `undefined_namespace=` (default CIM100, so
schema-less `cim:` shapes keep working; the same parameter on
`to_shacl_report`); every
row is loaded. `abort_on_first=True` stops every engine at the first
Violation (Warnings, `triplets:invalidSparql` and `triplets:validationFailure` never stop it), for a yes/no
gate rather than a full report. Runnable end-to-end demos live in
`examples/shacl_validation.py` (engine behavior walkthrough) and
`examples/shacl_reports.py` (uv-runnable: performance engines + both report
exports with source locations — `uv run examples/shacl_reports.py`).

## Context enrichment (`validation/context.py`)

`report.enrich(violations, data=, shapes=, rdf_map=, rdf_map_scope=, data_scope=)` —
a separate call after any validation — appends `ENRICHMENT_COLUMNS` to the
report. Every source is optional; absent sources leave their columns null, so
the output schema is stable. A cell the frame already fills is kept and only
empty ones are filled: enriching twice equals enriching once. `data_scope` reads only those instances of
`data` — pass the validation's own scope so TARGET finds exactly what the run
saw:

| Columns | Source | Content |
|---------|--------|---------|
| `TARGET` | data (+ shapes, rdf_map) | what the finding found: the referenced object's id, Type and name — or that it is not in the data — for `sh:class` / reference-range / `triplets:missing` findings; the found type of a valueType row (needs *shapes*); the duplicate values of a maximum-count finding (of the row's own `INSTANCE_ID` when it has one, else of every instance); the object the `VALUE` names when the `ID` is no object of the data (a check reported on a constant `sh:targetNode`). A presented `rdfs:range` counts as a reference when its rule or the schema says the KEY is an Association |
| `TARGET_ID` | data (+ shapes, rdf_map) | the id (the `VALUE`) of a reference finding's referenced object when it is in the data, and of the object a finding names when its `ID` is no object of the data; null for a dangling reference and every other row |
| `TARGET_TYPE` | data (+ shapes, rdf_map) | the Type of that referenced object; null where `TARGET_ID` is |
| `INSTANCE_ID`, `INSTANCE_LABEL` | data | instance — the row's own (schema findings, SHACL findings of a stated triple), else the first instance holding its triple (`ID`, `KEY`, `VALUE`) — the file stating the violating value — for a finding of an absent property (`sh:minCount`, `sh:qualifiedMinCount`) the first holding the `ID` but not the `KEY` in either direction (on an inverse path, no reference to the `ID` by the `KEY`), else the first holding the `ID` — and its parsed file name (the `Distribution`/`label` meta rows; a file read from a zip is `<zip file name>/<label>`, from its `belongsToContainer` row). A row whose `INSTANCE_ID` the data lacks gets no `INSTANCE_LABEL` (logged as a warning) |
| `OBJECT_TYPE`, `OBJECT_NAME` | data | the focus object's `Type` and `IdentifiedObject.name` in the row's instance (else the first instance stating them) |
| `SHAPE_NAME`, `SHAPE_DESCRIPTION` | shapes | `sh:name` / `sh:description` (a property shape inherits the parent NodeShape's) |
| `SCHEMA_DESCRIPTION`, `SCHEMA_MULTIPLICITY` | rdf_map | the violated attribute's schema definition in the profiles the violation was checked against — the `PROFILE` column, else `rdf_map_scope` (one scope, or `{INSTANCE_ID: scope}`), else the run's `attrs["validation"]["profiles"]` — merged like the run (the multiplicity that was checked). Rows without profiles read the root entries; a name the profiles lack stays empty |
| `CLASS_DESCRIPTION` | rdf_map | the object's class description |

`enrich` reads no instance headers. Pass the *same* shapes object the
validation ran with — anonymous property shapes get fresh blank-node ids per
parse, so a re-parsed graph cannot be matched.

## SARIF 2.1.0 export (`validation/sarif.py`)

`triplets.validation.report.to_sarif(violations, ...)` /
`violations.validation.report.to_sarif(...)` — a spec-valid SARIF 2.1.0 log for GitHub,
SonarQube or any SARIF viewer. Passing `data=`/`shapes=`/`rdf_map=` runs the
enrichment pass first (an enriched frame keeps its filled cells and gets the
empty ones filled).

- **Grouped by default** (`group=True`): a model can carry 100k identical
  findings that are really *one* issue — each rule becomes one result with
  `occurrenceCount` and the first-3 + last-3 sample findings (all listed
  when ≤ 6). `group=False` emits one result per violation row.
- The tool is named per constraint language: `tool.driver.name` is
  `triplets-shacl` for SHACL runs, `triplets-rdfs` for schema
  runs (a frame holds one language: `concat_violations` raises on a mix).
  GitHub code scanning filters alerts by tool. A frame without run metadata
  (`pandas.concat` drops the attrs) is `rdfs` when every `SOURCE_SHAPE` is a
  schema shape (`urn:triplets:schema…`), else `shacl` — so is a frame that
  mixes both, which is exported as one SHACL run.
- **A schema run and a SHACL run in one file**: pass the frames as a list,
  `triplets.validation.report.to_sarif([schema_violations, shacl_violations], ...)`
  (also `build_sarif`). The log has one run per frame, in order, each with its
  own tool name, rules and run metadata; the other arguments apply to every
  frame. Runs of one language would share a tool name, which GitHub code
  scanning does not take in one file: two frames of one language raise
  `ValueError` — join those with `concat_violations` first. An empty frame without
  run metadata in the list (a clean run whose `attrs` a `pandas.concat` dropped)
  is left out: it has no run.
- Every rule carries `properties.tags`: the language (`shacl` / `rdfs`), the
  constraint (`sh:minCount`, `triplets:range`, …) and each profile of the
  rule's findings (the `PROFILE` column — a list of section keys, or the
  text a csv / Excel export writes, `EQ, OP`: the keys between commas), distinct, first seen, at most 10
  (GitHub keeps 10). A rule whose findings name more than 8 profiles has no
  tag for the later ones, so a filter on one of those does not show it.
  GitHub code scanning filters alerts by tag. SARIF
  recommends taxonomies, not tags, for a classification (§3.8.2.1); tags are
  used because GitHub code scanning filters by tag.
- Severity maps `Violation/Warning/Info` → `error/warning/note`; rules carry
  the shape's `sh:description`, and the rule title names the constraint
  language: `SHACL <sh:name>`, `SHACL <attr> <violation type>` for unnamed
  shapes, `RDFS <profiles> <Class> <attr>` for schema runs, `(N×)` appended
  when grouped; `MESSAGE` falls back to a generated text (message is
  mandatory in SARIF).
- Every rule carries `help` (text + markdown, the panel GitHub shows under
  an alert), built from the group's first finding and the run metadata:
  *What this checks* — the shape's own `sh:message`, the path and the
  `EXPECTED` statement (verbatim, long value lists included); *Schema
  context* when enriched with the `rdf_map` — the property description with
  its multiplicity and the class description; *Source* — the shape IRI
  (`http…` shapes; also `helpUri`), the profiles of a schema run, the shapes
  file when the run used exactly one, and a link to the constraint's
  definition (the SHACL spec section for `sh:*`, this page for
  `triplets:*`, the term IRI for `xsd:`/`rdfs:`/`schema:`). Lines without
  data are left out.
- RDF objects carry no text coordinates through the triplets frame:
  results always point at the model via `logicalLocations` (`Type/ID` +
  object name). Passing `sources=` (the original CIM/XML files — paths,
  zips or file-likes; an open file handle is read from its start by every
  pass, a stream that cannot be rewound serves one pass and the next one
  logs a warning for it) runs the shared `report.locate` pass
  (`validation/locations.py`) and adds a fully bounded
  whole-line `physicalLocation.region` (`startLine` == `endLine`)
  on the violated property element's line (or the object
  definition, the first `rdf:ID` / `rdf:about` element with its id in read
  order) — what GitHub code scanning needs to annotate lines. One
  grep-style pass per file; the parse/validate hot paths are untouched.
  The pass stamps only what the frame lacks: the three `SOURCE_*` columns
  already on the frame (from `violations.validation.report.locate(sources=...)`) are
  kept, and so are the `TARGET_*` columns once a referenced object is
  located. The sources are read when the `SOURCE_*` columns are missing, or
  when the frame has a `TARGET_ID` and no located referenced object.
  Without either,
  `artifactLocation.uri` falls back to the enrichment-traced file label,
  region-less. Positions are whole lines (1-based): RDF serializations put
  one statement per line, and a start-only region cannot be displayed by
  GitHub, so regions always carry `startLine` and `endLine`.
- `source_root=` (a directory) on `to_sarif` and `to_shacl_report`: a file
  name that is an absolute path under the directory is written relative to
  it, with forward slashes. Every other name is written as given: a relative
  path, a path outside the directory, a file in a zip
  (`grid.zip/models/grid.xml`, not the path of a file in the directory). No
  name is joined
  with the working directory. The rule covers every file name of the export:
  - `SOURCE_URI` — SARIF `artifactLocation.uri` (GitHub reads a relative uri
    against the repository root), the SHACL report's `[context_location]`
    message — and `TARGET_URI`, the `artifactLocation.uri` of a SARIF related
    location. It makes no difference whether `sources=` locates the frame in
    the export or `violations.validation.report.locate(sources=...)` did before;
  - the `INSTANCE_LABEL` fallback location (SARIF);
  - the run metadata's `source` — SARIF run `properties` and whole-file
    fallback locations, SHACL `dcterms:source`;
  - the run metadata's `references` — SARIF run `properties`, the rule
    help's file and the whole-file location of a tool finding, SHACL
    `dcterms:references`. A validation run records the shapes and schema
    files as file names without directories, so these stay as they are. An
    absolute `report_references=` under the directory is written relative.

  Parse the files by absolute path to get root-relative names: the names in
  the frame are the paths given to the parser. Symlinks are resolved in
  `source_root` and in the names before they compare, so a root given
  through a symlink matches files given by their real path, and the other
  way round; the relative name is the one below the resolved directory, and
  a symlink in the directory to a file outside it is a name outside. The
  export logs one warning naming the absolute names outside
  the directory. A `source_root` that is not a directory raises `ValueError`.
  Default `None`: the names as given.
- The referenced object of a reference finding found in the data
  (`TARGET_ID`, enriched with `data=`) and located (`TARGET_URI` —
  `sources=` on the export, or `locate` after `enrich`) becomes a `relatedLocations` entry: `id`, the `TARGET` text
  as its `message` (Type and name), a `logicalLocations` entry `Type/id`
  (`TARGET_TYPE`; the id alone on a frame without it; kind `object`) and a `physicalLocation` on its definition line — the first
  `rdf:ID` / `rdf:about` element with its id in read order (`source_root=`
  applies). A referenced object that is not located — no
  locate pass, or the object in none of the sources — has none: GitHub code scanning rejects an upload with a related
  location that has no `physicalLocation`. The `[context_message]` line links
  it with SARIF's embedded-link form (§3.11.6), the leading id of the `TARGET`
  text: `referenced object [<id>](1) found — Substation "Main Sub"`; GitHub
  links a related location only when the message embeds it. An id holding
  `[`, `]` or `\` stays unlinked (GitHub does not read escaped link text). A
  per-row result carries at most one (id 1); a grouped result one per
  referenced object its `[context_message]` line shows (the first three
  distinct `TARGET` texts of its samples), ids 1..n, each text linked to its
  own, so every related location is linked. A dangling reference has none. A
  `triplets:missing` finding gets one when the enrichment reads more data
  than the run did; `data_scope=` on `to_sarif` (the run's own scope, as for
  `enrich`) keeps the enrichment to what the run saw. The `TARGET` column, the csv / Excel exports
  and the SHACL report keep the plain text.
- What the run did not evaluate becomes
  `invocations[0].toolConfigurationNotifications` (the shapes graph or schema
  is the tool's rule configuration, SARIF 2.1.0 §3.20.22): one `warning`
  notification per `skipped_shapes` entry (`descriptor.id`
  `triplets/skippedShape`) and per `skipped_components` entry
  (`triplets/skippedComponent`), the reason or component name as
  `message.text`; `tool.driver.notifications` declares each kind the run has
  (`id`, `shortDescription`: "Shape not evaluated" / "Constraint component not
  evaluated"); the run `properties` bag keeps both lists. GitHub code
  scanning does not display invocation notifications; SARIF viewers do
  (§3.20.22: viewers MAY present them). `relaxed_constraints` were evaluated, more
  loosely, and stay in the property bag only.
- Everything domain-specific (triplet coordinates, schema descriptions,
  sample IDs) rides in the `properties` bags.

## Naming Convention

Engine files follow `{purpose}_{engine}.py`, mirroring the parser and export
modules. Shared loading lives in `_rdflib_loader.py`; the IR compiler in
`shacl_ir.py`; the report normalizer in `shacl_report.py`.
