# Terminology

> **Single source of truth:** edit this file only. The published docs include it
> from `docs/source/guides/terminology.md` via MyST `{include}`.

triplets holds RDF as a table of four string columns. This page maps its words to the RDF,
SHACL and SPARQL words, so a reader of either side can find the other.

## Columns

| triplets | RDF | holds |
|---|---|---|
| `ID` | subject | the bare ID of an object, e.g. `9d1b6e40-8a2f-4c3e-9b51-2f0c7d4e6a10` |
| `KEY` | predicate | the local name of a property, e.g. `IdentifiedObject.name`; `Type` is `rdf:type` |
| `VALUE` | object | a literal text, a local name, or the bare ID of another object |
| `INSTANCE_ID` | named graph | the instance (file) the row came from |

One row as a triplet:

| ID | KEY | VALUE | INSTANCE_ID |
|---|---|---|---|
| `9d1b6e40-…6a10` | `IdentifiedObject.name` | `Breaker 1` | `c3a5e1d2-…5e6f` |

The same row as the N-Quad `export_to_nquads` writes with a CGMES 3 schema:

```
<urn:uuid:9d1b6e40-…6a10> <http://iec.ch/TC57/CIM100#IdentifiedObject.name> "Breaker 1" <urn:uuid:c3a5e1d2-…5e6f> .
```

## Local and absolute

The table holds *local* forms: a bare ID, a KEY local name, a VALUE local name. RDF
serializations (N-Quads, SPARQL stores, SHACL reports) hold *absolute* IRIs. The export
makes a bare ID an ID IRI (`urn:uuid:` + ID) and a KEY its predicate IRI (namespace + local
name); the readers do the reverse. An ID or VALUE that is an absolute IRI in the table stays
whole both ways. `triplets.iri` defines both directions once, one function
per column: see the function table in [development.md](development.md#iri-contract-tripletsiri).

## Type, classes and VALUE kinds

`Type` is a KEY: the triplets name of `rdf:type`. The VALUE of a `Type` row is a *class*,
e.g. `Breaker`. The rdf_map entry type of a KEY decides the kind of its VALUEs and the RDF
term they become (`triplets.iri.value_types`):

| VALUE kind | rdf_map entry of the KEY | RDF object |
|---|---|---|
| literal | Attribute | literal: `"400"^^xsd:float`, `"text"@en` |
| enum | Enumeration (or an Association with `value_prefix` `""`) | IRI: namespace + name |
| reference | Association | IRI of the ID the VALUE names |
| class | none: the KEY is `Type` | IRI: namespace + class name |

A KEY the schema lacks has no kind: its VALUE is a reference when it reads as an absolute
IRI or a canonical UUID, else a plain literal.

## Prefixes

Three prefixes build IRIs. Each belongs to a different thing:

| prefix | of | set by | default |
|---|---|---|---|
| namespace | a name: class, KEY, enumeration value | the rdf_map entry's `namespace` (`triplets.iri.namespaces`) | `undefined_namespace` |
| `value_prefix` | the VALUEs of a KEY | `attrib.value_prefix` of an Association or Enumeration entry (`triplets.iri.value_prefixes`) | none: the VALUE kind decides |
| ID prefix | the IDs of a class | an absolute `attrib.value_prefix` of a Class entry (`triplets.iri.class_id_prefixes`) | `urn:uuid:` |

An ID prefix and an absolute `value_prefix` stay in the table: a parsed file holds
`http://example.org/Scheme`, not `Scheme`. `triplets.iri.absolute_ids(data, rdf_map)` gives a
table with bare IDs the same IRIs: an ID of a class with an ID prefix becomes ID prefix + ID
(of several such classes its `Type` rows name, the smallest prefix in text order), a reference
VALUE under a KEY with an absolute `value_prefix` becomes `value_prefix` + VALUE. The N-Quads
export, `shacl.validate` and `sparql.query` run it, and their results hold those IRIs;
`enrich` runs it for `shacl.validate` findings. Any other bare ID or reference is `urn:uuid:` + text in N-Quads.

`triplets.iri.ID_PREFIXES` is a different thing: the CIM XML ID forms (`urn:uuid:`, `#_`, `#`,
`_`) that `local_id` strips when it reads an IRI.

## SHACL and SPARQL words

| SHACL / SPARQL | triplets |
|---|---|
| focus node | ID |
| value node | VALUE (an ID on an inverse path) |
| `sh:targetNode` | ID |
| `sh:targetClass` | the VALUE of a `Type` row (a class) |
| `sh:targetSubjectsOf` / `sh:targetObjectsOf` | KEY: its IDs / its VALUEs are the focus nodes |
| `sh:path` | KEY |
| `sh:in` / `sh:hasValue` members | VALUE texts |
| CONSTRUCT subject / object | ID / VALUE |
| named graph (`GRAPH`, `FROM`) | INSTANCE_ID (`data_scope`) |

## For contributors

Code names use the triplets terms: `ID`, `KEY`, `VALUE`, `INSTANCE_ID`, class, ID prefix,
`value_prefix`. Use the RDF and SHACL words (subject, object, node, focus node) only where the
specification names the thing, or at the boundary with rdflib and pyshacl.
