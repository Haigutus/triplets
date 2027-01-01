# Validation

## Validation functions

You choose which instances and which profiles a run uses. The validation functions do not read file headers, so they work
for any RDF loaded as triplets. (`cgmes_tools.validate_by_header` reads the headers and chooses for you: see
[CIM helpers](#cim-helpers-tripletscgmes_tools).)

| Function | What it checks |
|----------|--------|
| `shacl.validate(data, shapes, …)` | SHACL shapes |
| `schema.validate_structure(data, rdf_map, …)` | the export schema: required and repeated KEYs, datatypes, enumeration values |
| `schema.validate_associations(data, rdf_map, …)` | the export schema: the class of each referenced object, and references to objects that are missing |
| `schema.validate(data, rdf_map, …)` | both schema checks, in one result |

`shacl.validate` runs once over all chosen instances together. The schema validations run once for each instance, so
the rows of one file never count for another file.

### Which data and which profiles

`data_scope` chooses the instances:

| `data_scope` | Instances |
|---|---|
| `None` (default) | all |
| one `INSTANCE_ID`, or several | these. An ID that the data does not have is logged |
| `[]` | none |

`shacl.validate` does not load rows outside `data_scope`, so an object there is a missing object. Put the instances that
your data refers to in the scope too. `validate_associations` looks for referenced objects in `target_data_scope`.

The schema validations treat all rows without an `INSTANCE_ID` as one instance.

`rdf_map_scope` chooses the profiles of the export schema (`rdf_map`):

| `rdf_map_scope` | Profiles |
|---|---|
| `"EQ"`, `["EQ", "OP", "SC"]` | these sections of the schema |
| the identifier that a header gives (keyword, `versionIRI`, `profileVersionIRI`, `conformsTo`) | the section that declares it |
| `"*"` | all |
| `None` (default) | the entries outside any section. A schema you write yourself can have them; the bundled schemas do not |

These raise `ValueError`: an unknown name, an identifier that several profiles share, `"*"` together with other names, a
scope without entries (for the schema validations: without classes), `rdf_map_scope` without `rdf_map`, and
`target_rdf_map_scope` without `rdf_map_scope`.

### Options

| Option | Functions | Default | Meaning |
|---|---|---|---|
| `engine` | all | `"auto"` | see [Engines](#engines) |
| `severity` | schema | `"Violation"` | severity of the findings: `"Violation"`, `"Warning"` or `"Info"` |
| `structure`, `associations` | `schema.validate` | `True` | `False` leaves that check out, but not both. Use `associations=False` when the referenced files are not loaded |
| `report_undefined_keys` | `validate_structure` | `False` | also report KEYs that the profiles do not define for the class |
| `target_data_scope` | `validate_associations` | `None` (all) | instances to look for the referenced objects in |
| `target_rdf_map_scope` | `validate_associations` | `()` | profiles that define the classes of the referenced objects |
| `report_missing_targets` | `validate_associations` | `True` | report a reference to an object that is not loaded |
| `ignored_references` | `validate_associations` | `()` | references not to check: a KEY, or a class whose references to leave out |
| `inheritance` | `shacl.validate` | `False` | a rule for a class also applies to its subclasses |
| `inheritance` | `validate_associations` | `True` | a reference to a subclass of the expected class is correct |
| `lexical` | all | `True` | report values with an unusual text form, see [Values with an unusual text form](#values-with-an-unusual-text-form) |
| `deactivated_shapes` | `shacl.validate` | `None` | shapes to switch off. `None`: those that the shapes file switches off |
| `undefined_namespace` | `shacl.validate` | CIM100 | namespace of names that the schema does not have, for SPARQL rules and pyshacl |
| `abort_on_first` | `shacl.validate` | `False` | stop when a `Violation` is found. Use it for a yes or no answer: the list of findings is not complete |

Other keywords go to the engine (`max_workers`, `components`; `inference` and `advanced` for pyshacl) and to the DuckDB
table (`table`, `schema`, `table_name`). A keyword that nothing takes raises `TypeError`.

### Modules and accessors

| Module | Functions |
|---|---|
| `triplets.validation.shacl` | `validate`, `compile`, `CompiledShapes` |
| `triplets.validation.schema` | `validate`, `validate_structure`, `validate_associations`, `compile`, `compile_associations`, `schema_name` |
| `triplets.validation.report` | `enrich`, `locate`, `to_sarif`, `to_shacl_report`, `to_csv`, `to_excel`, `concat_violations`, `has_violation` |

The `validate` functions are also on the data, and the report functions on the findings, with the same path:

```python
data.validation.shacl.validate(shapes)              # triplets.validation.shacl.validate(data, shapes)
violations.validation.report.to_sarif(path="r.sarif")   # triplets.validation.report.to_sarif(violations, path="r.sarif")
```

pandas and polars DataFrames have all three. A DuckDB connection has `shacl` and `schema`. `compile`, `compile_associations`,
`schema_name` and `concat_violations` are only in the modules.

### Merged schema (`schema_scope.scoped_rdf_map`)

Several profiles in `rdf_map_scope` become one schema for the run. A CGMES 3.0 EQ file needs `["EQ", "OP", "SC"]`. The
`EQ` section of CGMES 2.4.15 already has all three. When profiles define the same name differently, the looser definition
applies:

| Definition | Result |
|---|---|
| KEYs of a class, parents of a class | all of them |
| `xsd:minOccours`, `xsd:maxOccours` | the lowest minimum, the highest maximum. `n`, or no maximum, is no limit |
| enumeration values | all of them |
| `xsd:type` | not checked when the profiles differ, and logged as an error |

So a run over several profiles never reports more than one run per profile would.

An `xsd:type` that is not an XSD type (`cim:ActivePower`) is checked as the XSD type that the schema gives for it.
Without one it is not checked. `xsd:string` and `rdf:langString` accept every text.

The run metadata lists what was left out or made looser. A warning gives the number of entries:

| Entry | Holds |
|---|---|
| `skipped_shapes` | datatypes that were not checked |
| `relaxed_constraints` | counts and enumeration values that became looser: `cardinality relaxed to 0..2 (DL: 1..1, DY: 0..1, GL: 1..2)`, `enumeration values united (EQ + SSH)` |

### Class inheritance (`schema_scope.class_ancestors`)

With `inheritance=False`, a rule for `Equipment` applies only to objects whose `Type` is `Equipment`. With
`inheritance=True` it also applies to `Breaker` and all other subclasses. The parents of a class come from the profiles
in `rdf_map_scope`. All engines use the same parents.

- Only `sh:targetClass`, `sh:class` and the range check of `validate_associations` use inheritance.
- A profile can stop early: in NC SSI the parents of `ACLineSegment` end at `Equipment`. They reach
  `IdentifiedObject` only when a second profile in the scope, such as ER, defines `Equipment` too.
- `validate_structure` does not need it: every class in an export schema already lists its inherited KEYs.

### Findings and parser rows

A wrong VALUE that is in two files gives two findings, each with its `INSTANCE_ID`. A missing KEY or a wrong count belongs to
no file: its `INSTANCE_ID` is empty, unless `data_scope` is one instance. A property shape that several node shapes use gives
one finding. Two property shapes with the same rule give two.

A `sh:sparql` rule gives one finding for each row of its query result. `{?name}` or `{$name}` in its `sh:message` is replaced
by the value of that variable.

The parser adds two objects to every file: `Distribution` (the file name) and `NamespaceMap` (the namespaces). They are
never validated. A `Distribution` that is part of your data (a `dcat:Distribution` with other KEYs, or one that something
refers to) is validated as any other object.

## Status & known limitations

The pandas, polars and duckdb engines give the same findings. The tables below call them "the three engines". They leave
out some SHACL rules, and judge some rules differently from pyshacl. Run the same shapes with `engine="pyshacl"` for the
rules that they leave out.

### Paths

`sh:path` is a KEY or a way of several steps. The three engines read these forms, also combined:

| `sh:path` | The values | Path as text |
|---|---|---|
| a KEY | its VALUEs | `Terminal.ConductingEquipment` |
| `[ sh:inversePath KEY ]` | the IDs that refer to the object with this KEY | `^Terminal.ConductingEquipment` |
| `( KEY1 KEY2 )` | the VALUEs of KEY2 of the object that KEY1 refers to, and so on for more steps | `Terminal.ConductingEquipment/IdentifiedObject.name` |
| `( KEY rdf:type )` | the classes of the referenced object | `Terminal.ConductingEquipment/Type` |
| `[ sh:alternativePath ( KEY1 KEY2 ) ]` | the VALUEs of both KEYs together. One property in several namespaces is one KEY | `KEY1\|KEY2` |

- A value that is found in two ways counts once.
- On `sh:alternativePath` of different KEYs only `sh:minCount`, `sh:maxCount`, `sh:closed` and `sh:sparql` run: "one of these KEYs is
  required", "only one of them is allowed". For a rule on the VALUEs write a property shape for each KEY.
- The `KEY` of a finding is the first KEY of the path. With `sh:alternativePath` it is the first KEY that is not inverse:
  a missing value has the KEY that you can add to the object. The default message has the whole path as text.
- All rules with the same path read one result: a run follows each path once, for all objects. A path to an object and back,
  `( KEY [ sh:inversePath KEY ] )`, gives every pair of objects that share it. On a large model this needs much memory.

### Rules that are not evaluated

The run metadata lists what was left out, with the reason. A shape with two reasons is in `skipped_shapes` twice. The other
rules still run:

```python
violations = data.validation.shacl.validate("shapes.ttl")
violations.attrs["validation"]["skipped_shapes"]       # shapes and rules
violations.attrs["validation"]["skipped_components"]   # kinds of rules that the engine does not have
```

A `sh:or`, `sh:and`, `sh:xone` or `sh:not` with such a rule inside is left out as a whole, and listed.

| Left out by the three engines | Listed in | pyshacl |
|---|---|---|
| a property shape with `sh:zeroOrMorePath`, `sh:oneOrMorePath` or `sh:zeroOrOnePath` | `skipped_shapes` | evaluates it. `KEY` is a generated label |
| a path that goes on from an Attribute of the `rdf_map`, such as `( Location.mainAddress StreetAddress.streetDetail )`: the parsers do not read nested content. Without an `rdf_map` it runs, and can report such a value as missing | `skipped_shapes` | reports each such value as missing |
| a path that goes on from a class or an enumeration value, such as `( rdf:type [ sh:inversePath rdf:type ] )` | `skipped_shapes` | evaluates it |
| `[ sh:inversePath KEY ]` from an object, when KEY is an Attribute of the `rdf_map` | `skipped_shapes` | evaluates it, and finds no value |
| a rule on `sh:alternativePath` of different KEYs, other than `sh:minCount`, `sh:maxCount`, `sh:closed` and `sh:sparql` | `skipped_shapes` | evaluates it |
| `sh:target` without `sh:select` | `skipped_shapes` | evaluates a `sh:SPARQLTargetType`. Another target stops the run with an error |
| `sh:rule` | `skipped_shapes` | applies it before the checks |
| a range limit (`sh:minInclusive`, …) that is not a number, date or dateTime, or not valid (`"2020-02-30"^^xsd:date`) | `skipped_shapes` | evaluates it. A limit that is not valid reports every VALUE |
| `sh:nodeKind sh:BlankNode`: no VALUE is a blank node | `skipped_shapes` | evaluates it. Every VALUE is a finding |
| `sh:equals`, `sh:disjoint` without `sh:path` | `skipped_shapes` | evaluates them |
| `sh:minCount`, `sh:maxCount`, `sh:uniqueLang`, `sh:lessThan`, `sh:lessThanOrEquals` without `sh:path` | `skipped_shapes` | leaves it out too, and lists it |
| a `sh:property` that names a shape without `sh:path`. Use `sh:node` for a node shape | `skipped_shapes` | leaves it out too, and lists it |
| `sh:in`, `sh:datatype`, … without `sh:path`, when the target is a SPARQL query or a text in `sh:targetNode` | `skipped_shapes` | evaluates them |
| `sh:sparql` where `$this` is a text, a number, an enumeration value or a class: with `sh:targetObjectsOf`, with a SPARQL target, or in the `sh:node` of a KEY | `skipped_shapes` | evaluates it |
| a shape with `sh:flags` other than `i`, `m`, `s`, `q` | `skipped_shapes` | evaluates it |
| `sh:qualifiedValueShape` and its counts, `sh:uniqueLang`, `sh:languageIn` | `skipped_components` | evaluates them |
| a reference from a shape back to itself | `skipped_shapes` | leaves it out too inside `sh:or`, `sh:and`, `sh:xone` and `sh:not`, and lists it. Evaluates it in `sh:node` and `sh:property` |
| `sh:expression`, your own kinds of rules (`sh:ConstraintComponent`) | `skipped_shapes` | evaluates them |
| a query with `$currentShape` | `skipped_shapes` | evaluates it |
| a query with `$shapesGraph`, or with `$PATH` on a node shape | `skipped_shapes` | leaves it out too, and lists it |

For a KEY that the `rdf_map` does not have, and for a SPARQL target, the data decides. A VALUE that is no IRI, no UUID in
lower case and no ID in the data is a text, also when it is meant as a reference to an object that is missing. With one such
text the `sh:sparql` rule is left out for the whole KEY or target.

Instead of a `sh:sparql` rule on a text, number, enumeration value or class, use `sh:pattern`, `sh:in` or `sh:class`, or write
the query for the object that has it.

Every engine lists malformed shapes in `skipped_shapes` (see [Malformed shapes](#malformed-shapes)), and each `sh:pattern`
that it cannot read. pyshacl cannot read `\p{L}` and `sh:flags "q"`; the three engines can.

### Rules that are evaluated differently

A KEY has no datatype when the run has no `rdf_map`, when the schema does not have the KEY, or when the
[merged profiles](#merged-schema-schema_scopescoped_rdf_map) give it different ones (`skipped_shapes` then lists it).

| Rule | The three engines | pyshacl |
|---|---|---|
| `sh:datatype`, or a number or date limit, on a KEY without a datatype | the text of the VALUE is checked | every VALUE is a finding, except with `sh:datatype xsd:string` |
| the same on a KEY with another datatype, such as `xsd:string` with `sh:datatype xsd:integer` | the text of the VALUE is checked | every VALUE is a finding |
| `sh:datatype` | checks the form of the text: `2020-02-30` is an `xsd:date`, `999` an `xsd:byte`. Some types are not checked (`xsd:unsignedInt`, `rdf:langString`) | reports these too |
| `sh:datatype` on references | checks the text | reports every VALUE |
| `sh:equals`, `sh:disjoint`, `sh:minCount`, `sh:maxCount` with numbers | compare texts: `1` is not `01` and not `1.0` | compares numbers: `1` is `01`. `1` is `1.0` for `xsd:float` and `xsd:double`, not for `xsd:decimal` |
| `sh:in`, `sh:hasValue` with a number, on a KEY of a number type | compare floating-point numbers: `1`, `01` and `1.0` are the same, also on an `xsd:integer` KEY. The datatype of the member is ignored | compares numbers, as above. An `xsd:float` is never an `xsd:decimal` member |
| the same on another KEY, or on a KEY without a datatype | compare the VALUE with the text that rdflib writes for the member: `1.0` for `"1"^^xsd:float` | no VALUE is equal to a number |
| `VALUE` of a finding | the text in the data | can be rewritten (`5` to `5.0`). `INSTANCE_ID` is then empty, and the lexical check can add the VALUE as written |
| `sh:closed` | always allows `Type` | reports `Type`, unless `sh:ignoredProperties` has `rdf:type` |
| `sh:closed` on `sh:alternativePath` of an Attribute and an Association | a text that is equal to an ID is read as this object | a text is no object |
| a class in `sh:targetClass`, `sh:class`, `sh:in`, `sh:hasValue`, or a KEY in `sh:path` | matches by local name: `cim16:ACLineSegment` is every `ACLineSegment` | matches with the namespace. The data has the namespace from the schema, else `undefined_namespace` |
| `sh:nodeKind` on a KEY that the schema does not have | IRI: a UUID, `urn:…`, `scheme://…`, `Name.attr`, an ID in the data | IRI: `http://…`, `https://…`, `urn:…`, a UUID in lower case |
| `$` in a `sh:pattern`, without the `m` flag | the end of the text | also before a last line break |
| a class that is also a shape, without `a sh:NodeShape` and without `sh:property`: only rules such as `sh:class` | evaluated | not evaluated |

### Numbers, dates and times

A range limit decides how a VALUE is read: as a number, a date or a dateTime. `sh:lessThan` and `sh:lessThanOrEquals` read
both KEYs in one way. The type comes from the `sh:datatype` of the shape, else the schema, else the other KEY. Two
KEYs without a type, or both with one such as `xsd:string`, are compared as numbers. If the other KEY has no VALUE, nothing
is checked.

| VALUE | The three engines | pyshacl |
|---|---|---|
| not readable: `abc`, empty, `NaN`, `2020-02-30` | a finding | a finding for a limit. `sh:lessThan` can miss it, `sh:lessThanOrEquals` can raise `TypeError` |
| a dateTime with hour 24 (`2020-06-01T24:00:00`) | a finding | a finding up to Python 3.13, the next midnight from 3.14 |
| `2020-06-01 12:00:00Z`, without `T` | a finding | a dateTime |
| a date with a time zone | the zone is ignored | the same |
| two dateTimes with time zones | compared as moments, to the microsecond | the same |
| a dateTime with and one without a time zone | a finding | a finding for a limit. `sh:lessThan` can miss it |
| a date and a dateTime | a finding | a finding for a limit, except when the KEY has the type of the limit: then the text is converted. `sh:lessThan` misses it |
| KEYs of two other kinds in `sh:lessThan`: a number and a date, an `xsd:string` and a number | a finding | the same, but a date and then a number is no finding |
| texts in `sh:lessThan` | compared as numbers: `9` is less than `10`, `a` is a finding | compared as texts: `9` is not less than `10` |
| a limit with the type `xsd:dateTimeStamp` | read as a dateTime | every VALUE is a finding |
| an integer of more than 308 digits, as VALUE or limit | read as `INF`: two of them are equal, and equal to `INF` | compared with all digits |

A limit in the wrong form is read as rdflib reads it: `"2020-06-01T12:00:00Z"^^xsd:date` is `2020-06-01`. `MESSAGE` and
`EXPECTED` show the text that was used.

### All engines

- **References keep only the local name.** The CIM XML parser reads the reference
  `http://iec.ch/TC57/CIM100#ACDCConverter.targetPpcc` as the VALUE `ACDCConverter.targetPpcc`. Under an
  `Association` KEY, the exports, `sh:sparql` rules and pyshacl make `urn:uuid:ACDCConverter.targetPpcc` of it, unless the KEY
  has the `value_prefix` `""` in the schema.
- **`sh:pattern`, `sh:minLength` and `sh:maxLength` read the exported text.** A reference is `urn:uuid:` + ID (or another
  [prefix](terminology.md#prefixes) from the schema), a class or an enumeration value is namespace + name. The finding shows
  the VALUE of the data. `rdf:ID="_x"` and `rdf:about="urn:uuid:x"` are both `urn:uuid:x`: a pattern cannot tell them apart.
- **`sh:nodeKind` follows the schema.** The VALUE of an `Attribute` is a literal, also when the file writes it as
  `rdf:resource`, so `sh:nodeKind sh:IRI` reports it. Examples are `accessRights`, `conformsTo` and `license` in the NC 2.5
  headers.
- **The duckdb engine is not tested with data larger than memory.**

## Engines

| Engine | Needs | Use it for |
|--------|-------|------------|
| `polars` | polars | data in memory. The default when it is installed |
| `pandas` | nothing more | debugging: the same findings as polars, one rule at a time |
| `duckdb` | duckdb | data that does not fit in memory. `engine="auto"` never chooses it |
| `pyshacl` | pyshacl | all of SHACL. The schema validations raise `ValueError` with it |

`engine="auto"` uses the first installed engine of polars, pandas, pyshacl. It does so for a DuckDB connection too, and
then loads the table into memory. `triplets.set_engine(validation="pandas")` changes the choice for all calls.
`engine="reference"` is another name for `pyshacl`. With `lexical=False` you get the findings of pyshacl alone.

`shacl.validate` needs rdflib on every engine: `pip install triplets[validation]`.

- **duckdb** runs the rules as SQL on the table. `duckdb.connect(table=..., schema=...)` or the keywords `table` and `schema`
  name it. A DataFrame works too. These rules load the rows of the `data_scope` into memory: `sh:sparql`, SPARQL targets,
  `sh:or`, `sh:and`, `sh:xone`, `sh:not`, `sh:node`, `sh:property` inside a property shape, and a `sh:pattern` that DuckDB
  cannot read.
- The `sh:sparql` queries run on 4 threads with the SPARQL engine qlever or oxigraph, and one by one with rdflib.
  `max_workers=N` changes the number.
- **polars** loads the data into the SPARQL engine and runs the rules that DuckDB would load into memory (see above) while
  another thread runs the other rules. With `abort_on_first` they run only when the other rules find no `Violation`.
- `max_workers=1` runs everything one by one in your own thread. Use 1 in a thread that still validates when the main
  program ends: Python starts no new threads then.
- The queries see the instances of the `data_scope` as one graph. A query with `GRAPH` or `FROM` in it also gets a graph for
  each instance, `urn:uuid:<INSTANCE_ID>`. With oxigraph the data is loaded once more for such queries, see
  [Loaded data](sparql.md#loaded-data).
- `components="sh:minCount"` or `components=("sh:minCount", "sh:in")` runs only these kinds of rules. The schema validations
  use the same names. A name that the engines do not have raises `ValueError`.

pyshacl takes neither `max_workers` nor `components`. To add your own engine, see [Engine Contract](#engine-contract).

## Compile Once (`shacl_ir.py`)

`shacl.compile(shapes)` reads the shapes once and returns a `CompiledShapes`, which `shacl.validate` takes in place of the
shapes. The input is a path, a list of paths or an rdflib Graph. The file extension gives the format: `.ttl`, `.rdf`, `.xml`,
`.nt`, `.jsonld`; any other is read as Turtle. The result stays in memory: the same files under the same names are not
parsed again.

Turtle and N-Triples are read with serd when the compiled extension and pyarrow are there (`pip install triplets[arrow]`),
else with rdflib, which also reads the other formats. `triplets.set_engine(parser_turtle="python_rdflib")` chooses rdflib.
Both give the same rules for a file that both read. These files are different:

- serd stops at an IRI with a space, which rdflib accepts. Its error names the line and the column.
- serd also stops at a space next to `^^`, as in `"1"^^ xsd:integer`, and at a file that has blank nodes named as `_:b1` and
  as `_:B1`.
- A relative IRI with `./`, `../` or only a query (`<?a>`): serd resolves it as the standard says, rdflib keeps some of the
  dots.

```
shapes.ttl ──serd or rdflib──► CompiledShapes
                        ├── shapes       the shapes as a table and their prefixes
                        ├── graph        the shapes as rdflib Graph: what pyshacl reads. Made on first use
                        ├── ir           the rules as a table: what pandas, polars and duckdb read
                        ├── hash         hash of the file contents
                        ├── sources      the shape file names
                        ├── deactivated  IDs of the shapes that are switched off
                        ├── plans        what each engine prepared from the rules, kept for the next run
                        └── active(deactivated_shapes) ──► CompiledShapes without these shapes
```

### From shapes to rules

`triplets.parser.turtle` reads the shapes as a triplets table with one row for each triple: `ID`, `KEY`, `VALUE`,
`INSTANCE_ID` and `CONTEXT`. IRIs are written in full and blank nodes as `_:label`. `CONTEXT` holds what the text of a VALUE
does not tell: `rdf_value_kind` (`iri`, `blank`, `literal`), `rdf_datatype` and `rdf_language`. It is a dict or an Arrow
struct. pandas is enough for the compile, it does not need pyarrow or polars. `parse_ir` makes the rules in two steps:

1. Each shape by itself: why it is malformed, its path, severity and message, its rules, and which shapes it refers to.
2. The shapes as each target reaches them: the rules of a shape, then those of the shapes it refers to. The rules below
   `sh:node`, `sh:or`, `sh:and`, `sh:xone`, `sh:not`, and below a `sh:property` on the values of a path, become one rule, which
   holds them in its `params`.

The order of the rules depends only on the order of the rows, which is the same in every run. A KEY that takes one VALUE,
such as `sh:severity`, has the VALUE of its first row.

### The rule table (`compiled.ir`)

A pandas DataFrame with one row for each shape, target and rule. `examples/shacl_validation.py` prints one.

| Column | Type | Meaning |
|-------|------|---------|
| `shape_id` | str | IRI of the shape, or a generated label for a shape without one. It becomes `SOURCE_SHAPE` |
| `shapes` | tuple[str] | the shape and all shapes around it, outermost first. Switching off one of them removes the row |
| `target_by`, `target_on` | str | which objects the rule is for, see the next table |
| `path` | str \| None | the KEY of the findings: the first of the [path](#paths). None for a rule on the object itself |
| `steps` | tuple | empty when the path is this KEY. Else one tuple for each alternative, with its steps `(KEY, inverse)`: `( KEY rdf:type )` is `((("KEY", False), ("Type", False)),)`, `sh:inversePath` is `((("KEY", True),),)` |
| `component` | str | the kind of rule, such as `"sh:minCount"` |
| `params` | object | the parameter of the rule, see below |
| `severity` | str | from `sh:severity`, else `"Violation"` |
| `message` | str \| None | from `sh:message`; several are sorted and joined with line breaks. None: the engine writes the text |
| `name`, `description` | str \| None | `sh:name`, `sh:description`, else those of the node shape. Only `enrich` reads them |

| `target_by` | `target_on` | The rule is for |
|---|---|---|
| `"Type"` (`sh:targetClass`, or a shape that is a class itself) | a class | the objects of the class, with `inheritance` also of its subclasses |
| `"KEY"` (`sh:targetSubjectsOf`) | a KEY | the IDs that have the KEY |
| `"VALUE"` (`sh:targetObjectsOf`) | a KEY | the VALUEs of the KEY. A class or an enumeration value becomes its IRI, `…CIM100#Bay`, also in the `ID` of the finding |
| `"ID"` (`sh:targetNode`) | an ID or IRI | this ID, also when the data does not have it. `urn:uuid:` is removed |
| `"SPARQL"` (`sh:target` with `sh:select`) | the query | the IDs that the query returns as `?this` |

A shape with several `sh:targetClass` gives its rows once for each class.

| `component` | `params` |
|------------|----------------|
| `sh:minCount`, `sh:maxCount`, `sh:minLength`, `sh:maxLength` | int |
| `sh:minInclusive`, `sh:maxInclusive`, `sh:minExclusive`, `sh:maxExclusive` | float, or a pair for a date or dateTime: `("date", "2020-01-01")` |
| `sh:datatype`, `sh:class`, `sh:nodeKind` | str: `"xsd:float"`, `"Bay"`, `"IRI"` |
| `sh:pattern` | str, with `sh:flags` included: `(?i)^b` |
| `sh:equals`, `sh:disjoint` | str: the other KEY |
| `sh:lessThan`, `sh:lessThanOrEquals` | str: the other KEY. With an XSD `sh:datatype` on the shape a pair: `("Switch.retiredDate", "date")` |
| `sh:in` (a list), `sh:hasValue` (one) | rdflib terms. `shacl_ir.member_values` gives the VALUEs they stand for, `shacl_ir.number_members` the numbers to compare on a KEY of a number type |
| `sh:closed` | list[str]: the allowed KEYs, from `sh:ignoredProperties` and the `sh:property` shapes whose `sh:path` is one IRI. The engines add `Type` |
| `sh:or`, `sh:and`, `sh:xone` | a list of rows (dicts) for each alternative |
| `sh:not` | a list of rows |
| `sh:node`, `sh:property` | `{"shape": local name, "rows": [rows]}` |
| `sh:sparql` | `{"select": the query with $PATH filled in, "prefixes": its PREFIX lines}` |
| `sh:qualifiedValueShape` and its counts, `sh:uniqueLang`, `sh:languageIn` | None: the engines skip the row |

Each value of a parameter is a rule of its own: two `sh:pattern` give two rows.

A nested row without a `path`, inside a rule that has one, also has `focus_path`: the `(path, steps)` of that
rule. It judges each VALUE of that path.

### What a finding points to

| Rule | One finding for each | `KEY` and `VALUE` |
|---|---|---|
| `sh:or`, `sh:and`, `sh:xone`, `sh:not`, `sh:node` on a node shape | object that fails | empty |
| the same on a property shape | VALUE that fails | the KEY and the VALUE |
| `sh:in`, `sh:class`, `sh:pattern`, … on a node shape: they judge the object itself | object that fails | empty |
| `sh:closed` | KEY that is not allowed | that KEY and its VALUE. On a property shape they are of the referenced object, and `ID` is the object with the reference. A text (the VALUE of an Attribute) has no properties, so it gives no finding |
| `sh:property` inside a property shape | finding of the inner shape | those of the inner shape. `ID` is the referenced object |

On a node shape, `sh:pattern` and the lengths read the IRI of the object, and `sh:datatype` reports every object.

### Malformed shapes

A malformed shape does not stop the run. Every engine skips it and lists it in `skipped_shapes` with the reason. A property
shape is skipped alone, a node shape together with its property shapes. The other shapes run.

| Mistake | Reason in `skipped_shapes` |
|---|---|
| two values where one is allowed: `sh:path`, `sh:minCount`, `sh:maxCount`, `sh:datatype`, `sh:nodeKind`, `sh:in`, `sh:minLength`, `sh:maxLength`, `sh:closed`, `sh:deactivated`, `sh:uniqueLang`, `sh:languageIn`, `sh:qualifiedMinCount`, `sh:qualifiedMaxCount` | `two sh:path values`, `two sh:in lists` |
| an empty `sh:or`, `sh:and` or `sh:xone` | `empty sh:or list` |
| a list that never ends, its `rdf:rest` leads back into it | `endless list in sh:in` |
| `sh:deactivated`, `sh:pattern` or a range limit that is an IRI or a blank node | `the sh:pattern value … is not a literal` |
| a count or length that is not a whole number of 0 or more | `the sh:minCount value … is not a non-negative xsd:integer` |
| `sh:ignoredProperties` without `sh:closed` | `sh:ignoredProperties without sh:closed` |
| a `sh:PropertyShape` without `sh:path` | `sh:PropertyShape without sh:path` |
| a `sh:NodeShape` with `sh:path` | `sh:NodeShape with sh:path` |

A `sh:or`, `sh:and`, `sh:xone` or `sh:not` with a malformed shape inside is skipped and listed too, and a `sh:node` whose shape
has nothing left to check, and a `sh:qualifiedValueShape` with a malformed shape or without a count.

### Switched-off shapes

A shapes file switches a shape off with `sh:deactivated true`. The `deactivated_shapes` argument of `shacl.validate`
replaces that set for one run:

| `deactivated_shapes` | Switched off |
|---|---|
| `None` (default) | the shapes that the file switches off: `compiled.deactivated` |
| `[]` | none. The shapes that the file switches off run too |
| an IRI or a list of IRIs | exactly these. An IRI that is not in the shapes is logged |

- A switched-off shape inside `sh:or`, `sh:and`, `sh:xone` or `sh:node` counts as fulfilled. So `sh:not` over one reports
  every object.
- `sh:closed` still allows the KEY of a switched-off property shape.
- `sh:deactivated "false"` without a datatype switches the shape off. Write `false`.
- A switched-off shape is not listed in `skipped_shapes`, also when it is malformed.

### Component coverage per engine

`shacl_ir.py` holds the shared lists: `KNOWN_COMPONENTS` (all 28) and `FALLBACK_COMPONENTS` (7: `sh:or`, `sh:and`,
`sh:xone`, `sh:not`, `sh:node`, `sh:property`, `sh:sparql`). `split_rules` divides the rows of `compiled.ir` by them.

| Engine | Rules in | Coverage |
|--------|----------|----------|
| pandas | `CONSTRAINT_VALIDATORS` | all 28 |
| polars | `BATCH_BUILDERS` (one query for all rules of a kind), `PLAN_BUILDERS` (one for each rule) | 21, the other 7 run on pandas |
| duckdb | `_TABLE_COMPONENTS` (one query for all rules of a kind), `SQL_BUILDERS` (one for each rule) | 21, the other 7 run on pandas |
| pyshacl | reads `compiled.graph` | all of SHACL. `_COMPONENT_MAP` in `shacl_report.py` gives the names of the findings |

A `sh:pattern` that polars or DuckDB cannot read, and every pattern inside a nested rule, runs on pandas.

### Use compiled shapes again

```python
compiled = triplets.validation.shacl.compile(["equipment.ttl", "topology.ttl"])
triplets.validation.shacl.validate(data_a, compiled)
triplets.validation.shacl.validate(data_b, compiled)   # the files are not read again
triplets.validation.shacl.validate(data_b, compiled, deactivated_shapes=["http://example.org/OptionalShape"])
```

`triplets.clear_caches()` removes compiled shapes from memory, and `with triplets.cache_scope():` those that were compiled
inside the block (see [Loaded data](sparql.md#loaded-data)).

### Free memory between runs

Shapes with SPARQL load the data into the SPARQL engine, and it stays in memory until the process ends. Each `data_scope`
and each `rdf_map_scope` loads its own copy. With oxigraph a copy takes about 0.35 GB for one million triplets. When you
validate many files or scopes in one process, free the copy after each run:

```python
compiled = triplets.validation.shacl.compile("equipment.ttl")
for instance in instances:
    with triplets.cache_scope():   # frees the data that was loaded inside the block
        violations = triplets.validation.shacl.validate(data, compiled, rdf_map=rdf_map, rdf_map_scope=["EQ"],
                                                        data_scope=[instance])
```

A later run on the same data loads it again: about 2.5 seconds for one million triplets with oxigraph. The result is the same.

## Engine Contract

An engine is a module with this function. `triplets.validation.register_engine(name, module)` adds it, and
`engine=name` uses it:

```
validate(data, compiled: CompiledShapes, rdf_map=None, data_scope=None, ancestors=None, **kwargs) → violations DataFrame
```

| Argument | Holds |
|---|---|
| `compiled` | the shapes, without the switched-off ones |
| `rdf_map` | the merged schema of `rdf_map_scope` (`scoped_rdf_map`). `{}` without a schema, `None` for the schema validations |
| `data_scope` | the list of `INSTANCE_ID`s, `None` for all. `validate_structure` calls the engine once for each instance |
| `ancestors` | the parents of each class (`class_ancestors`). `None`: match the exact `Type` |
| `**kwargs` | `lexical`, `undefined_namespace` and `abort_on_first` on every call, and the options of the engine |

- The named parameters of `validate` are the options of the engine. A keyword that it does not name raises `TypeError`.
- The result has the columns `ID`, `KEY`, `VALUE`, `VIOLATION_TYPE`, `MESSAGE`, `SEVERITY`, `SOURCE_SHAPE`.
- A module can also have `pattern_error(regex, nested, flags)`: why it cannot run a `sh:pattern`, or `None`. These rules
  are then left out and listed in `skipped_shapes`.
- After an engine that you add, as after pyshacl, the pandas engine runs the `sh:datatype` rules, unless `lexical=False`.
- pyshacl gives one finding for each result of its report, without the nested `sh:detail` results.

### Rules written in SPARQL

pyshacl runs the `sh:sparql` rules and SPARQL targets itself. The other engines use `triplets.sparql`: qlever, else oxigraph,
else rdflib. rdflib is the slowest: for shapes with many `sh:sparql` rules install `triplets[oxigraph]`. Each rule is one
query. `VALUES ?this {...}` with the IDs is added at the start of its `WHERE`, and `$PATH` becomes the `sh:path` of the shape:

| `sh:path` | `$PATH` |
|---|---|
| a KEY | `<IRI of the KEY>` |
| `sh:inversePath` | `(^<IRI of the KEY>)` |
| `( KEY1 KEY2 )` | `(<IRI of KEY1>/<IRI of KEY2>)` |
| `[ sh:alternativePath ( KEY1 KEY2 ) ]` | `(<IRI of KEY1>\|<IRI of KEY2>)` |

Use `$PATH` only as the property of a triple, after a space or a bracket. pyshacl does not fill it in after another character,
as in `^$PATH`.

Queries run as they are written. A mistake gives a finding without an `ID`:

| Query | Finding | Result |
|---|---|---|
| qlever or oxigraph rejects it, rdflib runs it | `triplets:invalidSparql`, `Warning` | evaluated with rdflib, where threads do not help |
| any query, when qlever cannot load the data: a VALUE does not fit its datatype in the `rdf_map` (`abc` for a number) | one `triplets:invalidSparql` `Warning` for the run, with the KEY and the VALUE | all queries are evaluated with rdflib |
| rdflib cannot read it either: a missing prefix, a syntax error | `triplets:invalidSparql`, `Violation` | not evaluated, on every engine. The other rules run. Inside `sh:or`, `sh:node`, … it counts as fulfilled, so `sh:not` over it reports every object |
| its result has no `?this`, as for an `ASK` query | `triplets:invalidSparql`, `Violation` | not evaluated, on every engine. For a target query: the whole shape |
| only pyshacl cannot run it: `^$PATH`, a variable of your own that starts with `PATH` (`?PATHS`), `$shapesGraph` in a comment | `triplets:invalidSparql`, `Violation` on pyshacl | the other engines evaluate it |
| pyshacl refuses it, such as a nested `SELECT` without `$this` | `triplets:validationFailure`, `Violation` | pyshacl stops: no other findings. `skipped_shapes` has the reason |

- The prefixes come from `sh:declare` of the node that `sh:prefixes` names. When it has none, pyshacl takes those of every
  `owl:Ontology`.
- A number or another typed value in a query (`cim:TransformerEnd.endNumber 3`) matches only when `rdf_map_scope` has the
  datatype of the KEY.

## Values with an unusual text form

A `sh:datatype` rule also reports a value that is valid but has an unusual text form. pyshacl alone accepts it.

| VALUE | Example for `xsd:float` | `VIOLATION_TYPE` | `SEVERITY` |
|---------|-------------------------------|------------------|------------|
| not valid | `"abc"` | `sh:datatype` | that of the shape |
| valid, unusual form | `"1"` | `triplets:lexicalForm` | `Warning` |

The unusual forms are a whole number for `xsd:float`, `xsd:double` and `xsd:decimal`, and `1` or `0` for `xsd:boolean`.

- `lexical=False` leaves the `triplets:lexicalForm` warnings out, on every engine.
- With `engine="pyshacl"` the warnings come from the pandas engine, which runs after it for the `sh:datatype` rules.
- There is no warning for a `sh:datatype` inside `sh:and`, `sh:or`, `sh:xone`, `sh:not` or `sh:node`: `"1"` is a correct
  `xsd:float` there.
- An `xsd:anyURI` must be a valid IRI, absolute or relative: no spaces, control characters or ``<>"{}|^`\``, and `%` only as in
  `%20`. Another text is a `sh:datatype` finding.

With `engine="pyshacl"`, pass `rdf_map` and `rdf_map_scope`: it needs the datatype of each KEY (see
[Rules that are evaluated differently](#rules-that-are-evaluated-differently)).

## Result Structure

Every validation returns a DataFrame with one row for each finding. An empty frame means that the data conforms.
Warnings are findings too: `triplets.validation.report.has_violation(violations)` tells whether the data has a `Violation`.

All engines give the same columns:

| Column | Meaning |
|--------|---------|
| `ID` | the object. An ID with an [ID prefix](terminology.md#prefixes) is a full IRI |
| `KEY` | the property, such as `IdentifiedObject.name`. Empty when the rule is about the object itself |
| `VALUE` | the wrong value. Empty for a missing or repeated KEY |
| `VIOLATION_TYPE` | the rule type: `sh:minCount`, `sh:datatype`, …, or a [schema check](#what-is-checked). `triplets:lexicalForm`, `triplets:invalidSparql` and `triplets:validationFailure` ([queries that cannot run](#rules-written-in-sparql)) come from triplets, not from the shapes |
| `MESSAGE` | the `sh:message` of the shape, or a text from the engine |
| `SEVERITY` | `Violation`, `Warning` or `Info` |
| `SOURCE_SHAPE` | the IRI of the shape or schema rule. A shape without an IRI has a label: the same at each reading of an unchanged file with serd, a new one with rdflib |
| `INSTANCE_ID` | the instance to fix. It can be empty, see [What the reports count](#what-the-reports-count) |
| `EXPECTED` | what the rule requires: `at least 1 value(s)`. Empty for some rules (`sh:sparql`, `sh:closed`, `sh:node`, …) |
| `MESSAGE_SOURCE` | `shacl`: the message is from the shape. `engine`: it is from the engine |
| `PROFILE` | schema validations only: the list of profiles, `["EQ", "OP", "SC"]` |
| `VALUE_KIND` | only with `sh:sparql` findings: the [kind](terminology.md#type-classes-and-value-kinds) of the `VALUE` (`class`, `enum`, `reference`, `literal`) |
| `ID_KIND` | only when an `ID` is a text (`sh:targetObjectsOf`): `literal`, or `reference` on the other rows |

The rows are sorted by `KEY`, `VIOLATION_TYPE`, `ID` and `VALUE`. [`enrich`](#context-enrichment-validationcontextpy) adds
columns about the object, the file, the shape and the referenced object.

### What the reports count

One row is one finding: one thing to fix in one file. The frame, SARIF, the SHACL report, CSV and Excel all count rows, so
they give the same total.

| Quantity | Counted by | Question it answers | Where |
|---|---|---|---|
| Issue | rule: `SOURCE_SHAPE` + `VIOLATION_TYPE` | What kind of problem is this? | a grouped SARIF result |
| Finding | row | How much is there to fix? | rows of the frame, CSV and Excel; `sh:result`; SARIF `occurrenceCount`, `properties.count`, the `(N×)` of the rule title and `[context_count]` |
| Object | distinct `ID` | Is it one object or many? | the second number of `[context_count]` |
| Sample | row, first 3 + last 3 | What exactly is wrong? | `[context_examples]`, `sampleIDs`, `sampleValues` |
| Place | `SOURCE_URI` + `SOURCE_LINE` of a sample | Where do I fix it? | SARIF `locations` |

- **A sample is a finding, not an object.** One object can have several wrong values under one rule, and one `ID` can be in
  two files. Each has its own SARIF location. `[context_examples]` gives a text that several samples share only once.
- **The `ID` is not always the wrong object.** A `sh:sparql` rule can report on a fixed `ID` and name the wrong object in
  `VALUE`.
- **The same wrong value in two files is two rows**, each with its `INSTANCE_ID`. Other SHACL tools give one result for it,
  so their count can be lower.
- **Repeats in one instance are one row**: same `ID`, `KEY`, `VALUE`, `VIOLATION_TYPE`, `SOURCE_SHAPE` and `SEVERITY`, and
  for a `sh:sparql` rule the same message.
- **`concat_violations` keeps every row.** Runs that share data can repeat a finding: remove the repeats yourself.

The schema validations give the `INSTANCE_ID` of each finding. `shacl.validate` leaves it empty when no row of the data has
the `ID`, `KEY` and `VALUE` of the finding, unless `data_scope` is one instance:

- a missing KEY, too many values, or a rule about the object itself
- a value found over a [path](#paths) that is more than one KEY
- a `sh:closed` finding of a property shape
- a number that `pyshacl` rewrites (`1.50` to `1.5`). This is one row, also when two files have the value

[`enrich`](#context-enrichment-validationcontextpy) fills it. For a `sh:closed` finding of a property shape, `enrich` and
`locate` show the row of the object with the reference when it has the same `KEY` and `VALUE`.

### Exports

| Function of `violations.validation.report` | Writes | [Run metadata](#run-metadata) | Default `path` |
|---|---|---|---|
| `to_shacl_report` | a standard `sh:ValidationReport` | `prov:generatedAtTime`, `dcterms:creator` (version and engine), `dcterms:source`, `dcterms:references`, and `rdfs:comment` with `[skipped_shapes] …` or `[skipped_components] …` for each skipped item. No counts | `report.ttl` |
| `to_sarif` | [SARIF 2.1.0](#sarif-210-export-validationsarifpy) | tool name, start and end time, a notification for each skipped item, the rest in the run's `properties` | `report.sarif` |
| `to_csv` | the rows | a second file `<name>_meta.csv` with KEY and VALUE. An empty VALUE means none | `violations.csv` |
| `to_excel` | the rows. Needs `triplets[excel]` | a second sheet `metadata`, the same | `violations.xlsx` |

`export_to_memory=True` returns a `BytesIO` with a `.name` and writes no file. `to_csv` then returns a list of them.

`to_shacl_report` takes the format from the file name: `.ttl`, `.xml` or `.rdf` (RDF/XML), `.nt`, `.n3`, `.jsonld`, else
Turtle. `format=` overrides it. The report also holds the definition of each violated shape, such as its `sh:in` list.

### Source locations

`violations.validation.report.locate(sources=[…])` searches the original files and adds these columns. `to_sarif` and
`to_shacl_report` do the same with `sources=`, and keep the locations that the frame already has.

| Columns | Content |
|---------|---------|
| `SOURCE_URI`, `SOURCE_LINE`, `SOURCE_SNIPPET` | file, line number and line text of the finding |
| `TARGET_URI`, `TARGET_LINE`, `TARGET_SNIPPET` | the same for the referenced object (`TARGET_ID`, from `enrich`). Not in the SHACL report |

| Finding | Line |
|---|---|
| a wrong value | the property, in the finding's own file, else in another file that has it (an SSH property of an EQ object) |
| a missing KEY (`sh:minCount`, `xsd:minOccurs`), or a KEY that no source has | the object definition |
| the `ID` is no object of the data, but the `VALUE` is one | the definition of the object in `VALUE` (needs `enrich`) |
| the object is in no source | none |

The object definition is the first `rdf:ID` or `rdf:about` element with the `ID`: in the finding's own file, else in reading
order. Plain files are read before the files in zips.

**Call `enrich(data=…)` before `locate`.** `enrich` gives each finding its file name (`INSTANCE_LABEL`). Without it, a
finding on an `ID` that two files share gets the line in the first file. `to_sarif` with `data=` and `sources=` does both.
`to_shacl_report` has no `data=`: call `enrich` first.

**Give the sources the names that you parsed.** `grid.xml`, `./grid.xml` and the absolute path are different names. With
another name, the finding gets the line in the first file that has its `ID`. A file in a zip is
`<zip file name>/<member name>`, such as `grid.zip/models/grid.xml`, without the directory of the zip. So two zips with the
same file name and member give one name. A zip in a zip gives the name of the inner zip.

### Run metadata

The dict `violations.attrs["validation"]` describes the run. `enrich` and `locate` keep it.

| Key | Runs | Meaning |
|-----|------|---------|
| `started_at`, `generated_at`, `duration_seconds` | all | start, end (UTC) and duration. `shacl.validate` does not count the reading of the shapes |
| `engine`, `creator` | all | the engine; triplets and its version |
| `language` | all | `shacl`, or `rdfs` for the schema validations |
| `source` | all | the names of the validated files |
| `references` | all | the names of the shapes files (`[]` for a Graph), or of the `rdf_map` file (`rdf_map` for a dict) |
| `compiled_hash` | all | identifies the content of the shapes, or the schema with its profiles and options |
| `node_shapes`, `constraints` | all | the number of node shapes and rules. Schema: classes and rules |
| `profiles` | all | the profiles. `None`: no `rdf_map`, or its entries outside any section |
| `skipped_shapes` | all | shapes, datatypes, associations and instances that were not checked, with the reason ([Status & known limitations](#status--known-limitations)) |
| `skipped_components` | all | rule types that the engine cannot check, such as `sh:qualifiedValueShape` |
| `relaxed_constraints` | all | rules that the [merged schema](#merged-schema-schema_scopescoped_rdf_map) made looser |
| `inheritance` | SHACL, associations | whether subclasses were used |
| `ignored_references` | associations | the KEYs and classes that were left out |
| `deactivated_shapes` | SHACL | the shapes that were switched off |
| `aborted` | SHACL | `True`: `abort_on_first` found a `Violation`, so findings can be missing |
| `rule_sets` | joined | the counts of each set of rules. Not exported |
| `anonymous_shapes` | SHACL | names for the [SARIF rule IDs](#sarif-rule-ids) of shapes without an IRI. Not exported |
| `source_shapes` | all | definitions of the violated shapes, for the SHACL report only |

A run without findings can still have skipped rules: read `skipped_shapes` and `skipped_components`. The SHACL report then has
`sh:conforms true`, and an `rdfs:comment` for each skipped item.

`concat_violations(frames)` joins several runs and their metadata: earliest start, latest end, lists joined, the same rules
counted once. Other values that differ become a list. A joined frame can be joined again. SHACL and schema frames do not
join (`ValueError`): give them to [`to_sarif`](#sarif-210-export-validationsarifpy) as a list.

`report_source=` and `report_references=` of `to_shacl_report` replace the file names. A frame without metadata (read from a
file, or joined with `pandas.concat`) exports without it; the SHACL report then has the time of the export. The exports take
such a frame as a schema validation when every `SOURCE_SHAPE` is a schema rule, else as a SHACL validation.

### Message tags

Each text in a SHACL or SARIF report starts with a tag that gives its origin. The message of the rule is never changed.

| Tag | Text | In |
|-----|------|----|
| `[shacl_message]` or `[engine_message]` | the `MESSAGE` column, by its `MESSAGE_SOURCE` | both |
| `[shacl_path]` | the `KEY` | SARIF |
| `[shacl_expected]` | the `EXPECTED` column | both |
| `[rdfs_profile]` | the `PROFILE` column | both |
| `[context_value]` | the `VALUE` | SHACL, SARIF with `group=False` |
| `[context_message]` | the `TARGET` column: the referenced object, or the repeated values | both |
| `[context_object]` | class and name of the object | SHACL |
| `[shacl_description]` | the `sh:description` of the shape | SHACL |
| `[schema_property]`, `[schema_class]` | the KEY (with multiplicity) and the class, as the schema describes them | both |
| `[context_location]`, `[context_snippet]` | file and line; text of the line | SHACL |
| `[context_count]` | `2428 finding(s), 1214 object(s)` | grouped SARIF |
| `[context_examples]` | sample findings | grouped SARIF |

Schema validations write `[rdfs_path]` and `[rdfs_expected]`. SARIF has its own fields for the location and the shape
description. A tag is there only when the frame has its column: [`enrich`](#context-enrichment-validationcontextpy) adds the
columns from `[context_message]` to `[schema_class]`, `locate` those of the location.

To make a report smaller, drop a column before the export, such as `CLASS_DESCRIPTION`. SARIF groups the findings of a rule
into one result (`group=True`). The SHACL report has one `sh:result` for each finding.

### SARIF rule IDs

A ruleId is `<name>/<VIOLATION_TYPE>`. It is the same in every run and on every engine, so GitHub recognises an alert again.

| `SOURCE_SHAPE` | Name | Example |
|---|---|---|
| a shape with an IRI | last part of the IRI, and 8 characters made from the whole IRI | `ACLineSegment.gch-datatype-92553bf5/sh:datatype` |
| a shape without an IRI | the nearest shape above it that has an IRI (else `shape`), the KEY, and 8 characters made from its definition | `LineShape.Equipment.EquipmentContainer-13ea9ed1/sh:class` |
| a schema rule | profiles in alphabetical order, class, KEY | `EQ:OP:SC:Breaker.IdentifiedObject.name/xsd:minOccurs` |

The ID of a shape without an IRI changes when its definition changes. Without run metadata it is new each time rdflib reads
the shapes.

## Schema validation (`schema.validate` / `validate_structure` / `validate_associations`)

These functions check the data against the export schema (`rdf_map`), without SHACL shapes. For the scopes and options see
[Validation functions](#validation-functions).

```python
import triplets
from triplets import cgmes_tools
from triplets.export_schema import schemas

rdf_map = schemas.ENTSOE_CGMES_3_0_0_552_ED2
# eq_id and ssh_id: the INSTANCE_IDs of an EQ file and of its SSH file
violations = data.validation.schema.validate_structure(rdf_map, data_scope=[eq_id], rdf_map_scope=["EQ", "OP", "SC"],
                                                       engine="duckdb", report_undefined_keys=True)
# both checks of the SSH file; its references go to the EQ file
violations = triplets.validation.schema.validate(
    data, rdf_map, [ssh_id], ["SSH"], target_data_scope=[eq_id], target_rdf_map_scope=["EQ"])
# only the references
references = triplets.validation.schema.validate_associations(
    data, rdf_map, [ssh_id], ["SSH"], target_data_scope=[eq_id], target_rdf_map_scope=["EQ"])
# every file, with the profiles from its header; isVersionOf is not checked
violations = cgmes_tools.validate_by_header(data, rdf_map, ignored_references=["isVersionOf"])
# the rules as a table
rules = triplets.validation.schema.compile(rdf_map, ["EQ", "OP", "SC"]).ir
rules = triplets.validation.schema.compile_associations(rdf_map, ["SSH"], ["EQ"]).ir
```

The `pyshacl` engine cannot run them (`ValueError`).

### What is checked

| Finding | From the schema | `VIOLATION_TYPE` |
|---|---|---|
| a required KEY is missing | `xsd:minOccours` | `xsd:minOccurs` |
| a KEY has too many values (the same value twice counts as two) | `xsd:maxOccours` | `xsd:maxOccurs` |
| a value does not fit the datatype | `xsd:type` | `xsd:type` |
| a value fits, but has [an unusual text form](#values-with-an-unusual-text-form) | `xsd:type` | `triplets:lexicalForm` |
| a value is not in the enumeration | `values` | `rdfs:range` |
| the class does not have the KEY (`report_undefined_keys=True`) | the KEYs of the class | `schema:domainIncludes` |
| the referenced object has the wrong class | the range of the association | `rdfs:range` |
| the referenced object is not loaded | the range of the association | `triplets:missing` |

The last two come from `validate_associations`, the others from `validate_structure`. `triplets:lexicalForm` stays a `Warning`
with every `severity=`. An unknown severity raises `ValueError`.

- `SOURCE_SHAPE` gives the profiles, the class and the KEY: `urn:triplets:schema:EQ:OP:SC#Breaker.IdentifiedObject.name`. The
  same check with other profiles is another rule in the reports. Special characters in a profile name are percent-encoded.
- `IdentifiedObject.mRID` is required in CGMES 3.0 and NC, and optional in CGMES 2.4.15.
- Two files that complete each other's objects can be counted as one: give them one `INSTANCE_ID` with one `Distribution`
  label, and give the same data to `enrich`.

### References

- An object can have several classes. One correct class is enough.
- A class that no given profile defines cannot be checked. An association that expects it is in `skipped_shapes`. A
  referenced object that has only such a class gives no finding: NC data refers to grid objects that NC profiles do not
  define.
- Only references in the source instance are reported. The same object in a target file does not add findings.
- `ignored_references=["isVersionOf"]` leaves out one KEY. `["Dataset"]` (a class in the NC schemas) leaves out all
  references that a `Dataset` object holds, not the references to one. A name that the schema does not have is logged as a
  warning.

## CIM helpers (`triplets.cgmes_tools`)

These two functions read the file headers:

```python
from triplets import cgmes_tools

cgmes_tools.declared_profiles(data, rdf_map)        # {INSTANCE_ID: ["EQ"], ...}
violations = cgmes_tools.validate_by_header(data, rdf_map)                      # a full model
violations = cgmes_tools.validate_by_header(data, rdf_map, associations=False)  # one profile
```

`declared_profiles` compares the header KEYs `Model.messageType`, `keyword`, `Model.profile` and `conformsTo` with the names
and identifiers of the schema profiles. If none matches, it looks for the profile URLs of CGMES 2.4.15. An identifier that
several profiles share matches none. An instance without a match gets `[]`.

`validate_by_header` runs `schema.validate` for each instance with the profiles of its header, and joins the results:

- It looks for referenced objects in all loaded instances, also with `data_scope=`.
- `structure=False` or `associations=False` leaves out one check.
- An instance whose header matches no profile is not checked. `skipped_shapes` names it.
- `rdf_map_scope=` replaces the profiles of every instance. Use it for data without headers.

## Call Sequence

For contributors:

```
shacl.validate(data, shapes, rdf_map=..., rdf_map_scope=["EQ"])
|-> shacl.compile(shapes)                   # read_statements of each file, parse_ir; both cached
|-> compiled.runnable(engine)               # without the sh:pattern values the engine cannot run
|-> compiled.active(deactivated_shapes)     # without the shapes that are switched off
|-> scoped_rdf_map(rdf_map, rdf_map_scope)  # merged schema; class ancestors with inheritance=True
|-> absolute_ids(data, rdf_map)             # full IRIs for classes with an ID prefix
|-> engine.validate(data, compiled, ...)    # pyshacl: load_dataset, pyshacl, report_to_violations,
|                                           # and the pandas datatype check with lexical=True
|-> INSTANCE_ID                             # one row for each instance that has the value
'-> EXPECTED, MESSAGE_SOURCE, sort order, run metadata

schema.validate_structure(data, rdf_map, data_scope, rdf_map_scope)
|-> schema.compile(rdf_map, rdf_map_scope)  # merged, cached
|-> engine.validate(...)                    # once for each instance
'-> INSTANCE_ID, PROFILE, then as above

schema.validate_associations(...)
|-> schema.compile_associations(...)        # cached
|-> engine.validate(...)                    # once for the sources that see the same instances
'-> only references that the source instance holds, then as above
```

`report.enrich` is a separate call. `load_dataset` is shared with SPARQL: see
[Shared loading](sparql.md#shared-loading-_rdflib_loaderpy).

## File Layout

```
triplets/
|-- _rdflib_loader.py        # load_dataset, shared with sparql
|-- cgmes_tools/__init__.py  # declared_profiles, validate_by_header
'-- validation/
    |-- __init__.py          # register_engine, get_engine, the shacl / schema / report modules
    |-- shacl.py             # validate, compile, CompiledShapes
    |-- schema.py            # validate, validate_structure, validate_associations, compile, compile_associations
    |-- report.py            # the public report functions, from the four files at the end
    |-- _core.py             # engine registry, engine run, EXPECTED and run metadata
    |-- schema_scope.py      # rdf_map_scope: profiles, merged schema, class_ancestors
    |-- schema_ir.py         # export schema -> CompiledShapes
    |-- shacl_ir.py          # shapes -> CompiledShapes
    |-- value_space.py       # comparison of numbers, dates and other typed values
    |-- shacl_pyshacl.py     # engine pyshacl
    |-- shacl_pandas.py      # engine pandas
    |-- shacl_polars.py      # engine polars
    |-- shacl_duckdb.py      # engine duckdb
    |-- shacl_report.py      # SHACL report <-> violations, CSV, Excel
    |-- context.py           # enrich, concat_violations
    |-- locations.py         # locate
    '-- sarif.py             # SARIF
```

How engine files are named: [Development Notes](development.md#engine-file-names).

## Usage

The rules in a shapes file, on all loaded data. Give the `rdf_map` in every run: it tells which KEYs are references, which
are texts and which datatype they have. Without it a rule can miss a finding or give a wrong one:

```python
import pandas
import triplets
from triplets.export_schema import schemas

data = pandas.read_RDF(["grid.zip"])
rdf_map = schemas.ENTSOE_CGMES_3_0_0_552_ED1
violations = data.validation.shacl.validate("shapes.ttl", rdf_map=rdf_map, rdf_map_scope=["EQ"])

# read the shapes once, use them for many runs
compiled = triplets.validation.shacl.compile(["equipment.ttl", "topology.ttl"])
violations = data.validation.shacl.validate(compiled, rdf_map=rdf_map, rdf_map_scope=["EQ", "TP"])

# switch off some shapes for one run
violations = data.validation.shacl.validate(compiled, rdf_map=rdf_map, rdf_map_scope=["EQ", "TP"],
                                            deactivated_shapes=["http://example.org/shapes#LineName"])

# one instance only
one_instance = str(data["INSTANCE_ID"].iloc[0])
violations = data.validation.shacl.validate("shapes.ttl", data_scope=[one_instance])
```

The `rdf_map` and its profiles give the datatype of each value.

To check each file with its own rules, run it alone: a missing property is then reported for the file that lacks it. A
referenced object can be in another file, so check `sh:class` in a second run over all files.

```python
rules = {first_instance: "first.ttl", second_instance: "second.ttl"}
own = [data.validation.shacl.validate(shapes, data_scope=[instance]) for instance, shapes in rules.items()]
own = [found[found["VIOLATION_TYPE"] != "sh:class"] for found in own]
references = data.validation.shacl.validate(list(rules.values()), components=("sh:class",))
violations = triplets.validation.report.concat_violations([*own, references])
```

`components` runs only the named rule types. `engine="pyshacl"` does not have it (`TypeError`).

```python
data.validation.shacl.validate("shapes.ttl", engine="pyshacl")   # or "polars", "pandas", "duckdb"
triplets.validation.shacl.validate(con, "shapes.ttl")            # a DuckDB connection
violations = data.validation.shacl.validate("shapes.ttl", lexical=False)   # no triplets:lexicalForm warnings
```

Add context, then export:

```python
shapes = triplets.validation.shacl.compile("shapes.ttl")
violations = data.validation.shacl.validate(shapes, rdf_map=rdf_map, rdf_map_scope=["EQ"])
violations = violations.validation.report.enrich(data=data, shapes=shapes, rdf_map=rdf_map, rdf_map_scope=["EQ"])

violations.validation.report.to_sarif(path="report.sarif", sources=["grid.zip"])   # with line numbers
# for data parsed from an absolute path: writes models/grid.xml, relative to source_root
repository = "/srv/checkout/grid-models"
violations.validation.report.to_sarif(path="report.sarif", sources=[f"{repository}/models/grid.xml"],
                                      source_root=repository)

violations.validation.report.to_shacl_report(path="report.ttl", sources=["grid.zip"])
violations.validation.report.to_shacl_report(path="report.xml")   # RDF/XML
violations.validation.report.to_shacl_report(path="report.ttl", rdf_map=rdf_map)

violations.validation.report.to_csv(path="report.csv")      # and report_meta.csv
violations.validation.report.to_excel(path="report.xlsx")   # and a sheet "metadata"

# only the locations
violations = violations.validation.report.locate(sources=["grid.zip"])
```

`rdf_map=` of `to_shacl_report` writes the `VALUE` of a reference or an enumeration as an IRI. Without it these are plain
texts. A KEY that neither the shape nor the schema gives a namespace gets `undefined_namespace=` (default CIM100).

`triplets.validation.shacl_report.report_to_violations(graph, rdf_map=rdf_map)` reads a report back from an rdflib graph.
Pass the `rdf_map` of the export: without it, a value that is an `http` IRI with a `#` loses its namespace.

Complete examples: `examples/shacl_validation.py` (engines and options) and `uv run examples/shacl_reports.py` (reports with
source locations).

## Context enrichment (`validation/context.py`)

`report.enrich(violations, data=, shapes=, rdf_map=, rdf_map_scope=, data_scope=)` adds what a reader needs to fix a
finding: the file, the object, the referenced object, and the descriptions of the rule, the KEY and the class. Call it after
a validation. It returns a pandas DataFrame with all these columns. A column stays empty when you do not give its source:

| Columns | Source | Content |
|---------|--------|---------|
| `TARGET` | `data` | what the data has, as text: see the next table |
| `TARGET_ID`, `TARGET_TYPE` | `data` | ID and class of the referenced object. Empty when it is not in the data |
| `INSTANCE_ID` | `data` | the instance of the finding. `enrich` fills it when it is empty: see below |
| `INSTANCE_LABEL` | `data` | file name of the instance. A file in a zip is `<zip file name>/<label>` |
| `OBJECT_TYPE`, `OBJECT_NAME` | `data` | class and `IdentifiedObject.name` of the object: in the finding's instance, else in the first one that has them |
| `SHAPE_NAME`, `SHAPE_DESCRIPTION` | `shapes` | `sh:name` and `sh:description` of the shape, else those of the NodeShape it is in |
| `SCHEMA_DESCRIPTION`, `SCHEMA_MULTIPLICITY` | `rdf_map` | description and multiplicity of the KEY |
| `CLASS_DESCRIPTION` | `rdf_map` and `data` | description of the class in `OBJECT_TYPE` |

| Finding | Text in `TARGET` |
|---|---|
| a wrong or missing reference: `sh:class`, `triplets:missing`, `rdfs:range` (needs `rdf_map` too) | `referenced object s1 found — Substation "Main Sub"` or `referenced object s9 not found in the data` |
| too many values: `sh:maxCount`, `xsd:maxOccurs` | `found 2 values: 'Main Sub', 'Main Sub 2'`. Only the first 5 are listed. Empty for a [path](#paths) of more than one KEY. Without `shapes` these are the values of its first KEY |
| the class of a referenced object, from a `( KEY rdf:type )` path (needs `shapes` too) | `association target found, of type Substation` |
| the `ID` is no object of the data, but the `VALUE` is one | the object that the `VALUE` names, as for a reference |

An empty `INSTANCE_ID` gets the first instance that fits:

1. for a missing KEY: an instance that has the object without that KEY. Not for a [path](#paths) of more than one KEY
2. for other findings: an instance that has the row `ID`, `KEY`, `VALUE`
3. else an instance that has the `ID`

Rules:

- A cell that has a value is kept. You can call `enrich` again with another source. The same call twice changes nothing.
- Give the `data_scope` of the validation. Otherwise `TARGET` can show an object that the validation did not see.
- Give the same `shapes` object that you validated with. When rdflib reads the files, a shape without an IRI gets a new label
  each time, so its findings do not match a second parse.
- The schema texts come from the profiles in the `PROFILE` column, else in `rdf_map_scope`, else in the run metadata.
  `rdf_map_scope` can also be a dict `{INSTANCE_ID: profiles}`. Without a profile, a bundled schema gives no texts.
- An `INSTANCE_ID` that the data does not have gets no `INSTANCE_LABEL` and no repeated values in `TARGET`. A warning is
  logged.

## SARIF 2.1.0 export (`validation/sarif.py`)

`report.to_sarif(violations, …)` writes the findings to a SARIF file and returns its path. GitHub code scanning, SonarQube
and other SARIF viewers can show it. [Usage](#usage) has an example, [Exports](#exports) has `path` and `export_to_memory`.

| Option | Default | Meaning |
|---|---|---|
| `data`, `shapes`, `rdf_map`, `data_scope` | `None` | run `enrich` with these first |
| `group` | `True` | one result for each rule. `False`: one result for each finding |
| `sources` | `None` | the CIM/XML files, zips or open files that you parsed: a result then points at a line |
| `source_root` | `None` | a directory: names of files in it are written relative to it |

`to_sarif` has no `rdf_map_scope`. For SHACL findings without run metadata, call `enrich` with `rdf_map_scope` before the
export.

For GitHub code scanning:

- Give `data=` and `sources=`. GitHub then shows each finding at its line.
- Parse the files by absolute path, and give the directory of the repository as `source_root=`. GitHub reads a relative
  file name from the root of the repository.

### Rules and results

With `group=True`, all findings of one rule (shape and `VIOLATION_TYPE`) are one result. It has the number of findings
(`occurrenceCount`) and samples: the first 3 and the last 3 findings, or all when there are at most 6. `[context_examples]`
in the message lists the samples. A text that several samples share is there only once.

| In the file | Content | In GitHub |
|---|---|---|
| rule title | `SHACL <sh:name>`. Without a `sh:name`: `SHACL <KEY> <VIOLATION_TYPE>`. Schema validation: `RDFS <profiles> <class> <KEY>`, without the class when the KEY starts with it. A grouped rule ends with the number of findings: `(8×)` | title of the alert |
| `level` | `error`, `warning` or `note`, for `Violation`, `Warning` or `Info` | severity |
| `message` | lines with [tags](#message-tags). An empty `MESSAGE` gets a standard text | text of the alert |
| rule `help` | what the rule checks, the schema texts (needs `rdf_map`), the shape, the profiles, the shapes file when there is only one, and a link to the definition of the constraint | text under the alert |
| rule `tags` | `shacl` or `rdfs`, the constraint (`sh:minCount`), the profiles. At most 10: from the ninth profile on there is no tag | filter for alerts |
| `locations` | for each sample: the object (`<class>/<ID>` and its name), the file and the line | place in the file |
| `relatedLocations` | the referenced object, with the file and line of its definition | link in the text |

The other columns of the finding are in the `properties` of the result.

### Where a result points

| The finding has | The result points at |
|---|---|
| `SOURCE_URI` and `SOURCE_LINE`, from `sources=` or [`locate`](#source-locations) | that line |
| `SOURCE_URI` without `SOURCE_LINE` | the whole file (line 1) |
| `INSTANCE_LABEL`, from `data=` or `enrich` | the whole file (line 1) |
| only an `ID` | the object, without a file |
| none of these | the first shapes file for a `triplets:` finding, else the first data file |

`sources=` can be an open file. A stream that cannot go back to its start is read only once: the next export logs a warning
and finds no lines.

A referenced object is a related location when it is in `data` and in `sources`. The message links to it:
`referenced object [s1](1) found — Substation "Main Sub"`. A grouped result shows and links at most 3 different `TARGET`
texts. An ID with `[`, `]` or `\` is not linked.

### File names (`source_root`)

`to_shacl_report` has this option too. The absolute path of a file in the directory is written relative to it, with `/`. This
applies to the locations, and to `source` and `references` of the run metadata. Symlinks are resolved first.

Other names stay as they are: relative paths, files in a zip (`grid.zip/models/grid.xml`), and absolute paths outside the
directory. One warning lists the paths outside. A `source_root` that is not a directory raises `ValueError`.

### Schema and SHACL findings in one file

`to_sarif([schema_violations, shacl_violations])` writes one file with one run for each DataFrame. The other options apply to
all of them. The tool name of a run is `triplets-rdfs` or `triplets-shacl`, and GitHub can filter by it.

- Two schema or two SHACL DataFrames raise `ValueError`. Join them with `concat_violations` first.
- An empty DataFrame without run metadata in the list gives no run.
- A DataFrame without run metadata is a schema run when every `SOURCE_SHAPE` is a schema rule, else a SHACL run.

### What was not checked

Each entry of `skipped_shapes` and `skipped_components` in the [run metadata](#run-metadata) is a warning in
`toolConfigurationNotifications`, with the id `triplets/skippedShape` or `triplets/skippedComponent`. GitHub does not show
these warnings. The `properties` of the run have both lists too.
