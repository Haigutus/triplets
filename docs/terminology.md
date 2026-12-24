# Terminology

> **Single source of truth:** edit this file only. The published docs include it
> from `docs/source/guides/terminology.md` via MyST `{include}`.

triplets holds RDF data as a table with four text columns. This page explains the words of the documentation and gives the
RDF, SHACL and SPARQL words for the same things.

## Columns

| triplets | RDF | holds |
|---|---|---|
| `ID` | subject | the ID of an object, without a prefix: `9d1b6e40-8a2f-4c3e-9b51-2f0c7d4e6a10` |
| `KEY` | predicate | the local name of a property: `IdentifiedObject.name`. `Type` is `rdf:type` |
| `VALUE` | object | a text, a local name, or the ID of another object |
| `INSTANCE_ID` | named graph | the instance (file) the row comes from |

One row as a triplet:

| ID | KEY | VALUE | INSTANCE_ID |
|---|---|---|---|
| `9d1b6e40-…6a10` | `IdentifiedObject.name` | `Breaker 1` | `c3a5e1d2-…5e6f` |

The same row as an N-Quad. `export_to_nquads` writes it with a CGMES 3.0 schema:

```
<urn:uuid:9d1b6e40-…6a10> <http://iec.ch/TC57/CIM100#IdentifiedObject.name> "Breaker 1" <urn:uuid:c3a5e1d2-…5e6f> .
```

## Other words

| Word | Meaning |
|---|---|
| object | all rows with the same `ID` |
| instance | all rows with the same `INSTANCE_ID`: one file |
| header | the object that describes the file. Its class is `FullModel` or `Dataset` |
| profile | the classes and KEYs of one kind of file: EQ, SSH, TP. The header declares the profiles of its file |
| export schema, `rdf_map` | the definition of one or more profiles, as a dict or a JSON file: [export_schemas.md](export_schemas.md). `rdf_map` is the parameter name. The part for one profile is a section |
| finding | one row of a validation result: one problem in the data |
| engine | one of several implementations of the same function. `engine=` chooses it |

## Local and absolute

The table holds *local* forms: an ID without a prefix, and local names. N-Quads, SPARQL and SHACL reports hold *absolute*
IRIs:

| | local | absolute |
|---|---|---|
| ID, reference | `9d1b6e40-…6a10` | `urn:uuid:` + ID |
| KEY, class, enumeration value | `IdentifiedObject.name` | namespace + local name |

The exports write the absolute form, and the readers make it local again. An ID that is another absolute IRI, such as
`http://example.org/a`, stays whole in both directions. A reference to an `http` IRI with a `#` can lose its namespace when
it is read: see [Known limitations](parsers.md#known-limitations).

`triplets.iri` has one function for each column and direction: [development.md](development.md#iri-contract-tripletsiri).

## Type, classes and VALUE kinds

`Type` is a KEY, the triplets name of `rdf:type`. Its VALUE is a *class*: `Breaker`. The rdf_map entry of a KEY decides the
kind of its VALUEs and what they become in RDF (`triplets.iri.value_types`):

| VALUE kind | rdf_map entry of the KEY | RDF object |
|---|---|---|
| literal | Attribute | literal: `"400"^^xsd:float`, `"text"@en` |
| enum | Enumeration, or an Association with `value_prefix` `""` | IRI: namespace + name |
| reference | Association | IRI of the ID that the VALUE names |
| class | none: the KEY is `Type` | IRI: namespace + class name |

For a KEY that the schema does not have, the text decides. An absolute IRI or a UUID in lower case is a reference. Any other
text is a literal.

## Prefixes

Three prefixes make IRIs. Each belongs to a different thing:

| prefix | of | set by | default |
|---|---|---|---|
| namespace | a name: class, KEY, enumeration value | `namespace` of the rdf_map entry (`triplets.iri.namespaces`) | `undefined_namespace` |
| `value_prefix` | the VALUEs of a KEY | `attrib.value_prefix` of an Association or Enumeration entry (`triplets.iri.value_prefixes`) | none: the VALUE kind decides |
| ID prefix | the IDs of a class | an absolute `attrib.value_prefix` of a Class entry (`triplets.iri.class_id_prefixes`) | `urn:uuid:` |

`undefined_namespace` is a parameter. Its default is `http://triplets#` in the exports, and CIM100
(`http://iec.ch/TC57/CIM100#`) in SPARQL and SHACL.

No bundled schema has an ID prefix or an absolute `value_prefix`. Your own schema can have them. They stay in the table: a
file read back holds `http://example.org/Scheme`, not `Scheme`. `triplets.iri.absolute_ids(data, rdf_map)` puts them into a
table that does not have them:

- An ID of a class with an ID prefix becomes ID prefix + ID. If the object has several such classes, the first prefix in
  text order is used.
- A reference under a KEY with an absolute `value_prefix` becomes `value_prefix` + VALUE.
- All other IDs and references stay as they are. N-Quads writes them as `urn:uuid:` + ID.

`export_to_nquads`, `shacl.validate` and `sparql.query` do this first, so their results hold those IRIs. `enrich` does it
for the findings of `shacl.validate`.

`triplets.iri.ID_PREFIXES` is something else: the ID forms (`urn:uuid:`, `#_`, `#`, `_`) that `local_id` removes when it
reads an IRI.

## SHACL and SPARQL words

| SHACL / SPARQL | triplets |
|---|---|
| focus node | ID |
| value node | VALUE (an ID on an inverse path) |
| `sh:targetNode` | ID |
| `sh:targetClass` | the VALUE of a `Type` row (a class) |
| `sh:targetSubjectsOf` / `sh:targetObjectsOf` | a KEY: the rule checks its IDs / its VALUEs |
| `sh:path` | KEY |
| `sh:in` / `sh:hasValue` members | VALUE texts |
| CONSTRUCT subject / object | ID / VALUE |
| named graph (`GRAPH`, `FROM`) | INSTANCE_ID (`data_scope`) |

## For contributors

Use the triplets words in code names: `ID`, `KEY`, `VALUE`, `INSTANCE_ID`, class, ID prefix, `value_prefix`. Use the RDF and
SHACL words (subject, object, node, focus node) only for a term of the specification, and where the code meets rdflib or
pyshacl.
