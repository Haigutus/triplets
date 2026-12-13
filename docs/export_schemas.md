# Export Schemas

> **Single source of truth:** edit this file only. The published docs include it
> from `docs/source/guides/export_schemas.md` via MyST `{include}`.

Export schemas are the JSON bundles in `triplets/export_schema/` that tell the
CIM XML / N-Quads exporters (and the validation context enrichment) what a
profile looks like: which classes exist, how objects are identified
(`rdf:ID` vs `rdf:about`), which attributes/associations/enumerations each
class carries, their namespaces, datatypes and multiplicities. They are
generated from the ENTSO-E RDFS profile definitions — never edited by hand.

## Shipped Bundles

One JSON per (profile release, IEC 61970-552 serialization edition):

| Bundle | Source | Runtime attribute |
|--------|--------|-------------------|
| `ENTSOE_CGMES_2.4.15_552_ED1/ED2.json` | `rdfs/ENTSOE_CGMES_2.4.15/` (legacy hand-collected) | `schemas.ENTSOE_CGMES_2_4_15_552_ED1/ED2` |
| `ENTSOE_CGMES_3.0.0_552_ED1/ED2.json` | `rdfs/ENTSOE_CGMES_3.0.0/` (legacy hand-collected RDFS; `PROF/` fetched, commit-pinned in `PROF/SOURCE.json`) | `schemas.ENTSOE_CGMES_3_0_0_552_ED1/ED2` |
| `ENTSOE_NC_2.4.1_552_ED1/ED2.json` | `rdfs/ENTSOE_NC_2.4.1/` — snapshot of [entsoe/application-profiles-library](https://github.com/entsoe/application-profiles-library) branch `ncp-v2-4-1`, commit-pinned in `SOURCE.json` | `schemas.ENTSOE_NC_2_4_1_552_ED1/ED2` |
| `ENTSOE_NC_2.5.0_552_ED1/ED2.json` | `rdfs/ENTSOE_NC_2.5.0/` — NCP 2.5.0, release branch `ncp-v2-5-0` | `schemas.ENTSOE_NC_2_5_0_552_ED1/ED2` |

`triplets/export_schema/__init__.py` walks the directory at import time and
exposes every JSON as an attribute on the `schemas` object (filename sanitized:
`.`/`-` become `_`), so a new bundle file is available without code changes.
Source provenance, release onboarding and known upstream defects are documented
in [`rdfs/README.md`](https://github.com/Haigutus/triplets/blob/main/rdfs/README.md).

## 552_ED1 vs 552_ED2

The two serialization editions of IEC 61970-552 differ in how identifiers are
written; each bundle is generated once per edition (`cim_serializations` in
`rdfs_tools/cim_rdfs_to_json.py`):

| | `552_ED1` (2013) | `552_ED2` (2016) |
|---|---|---|
| object identity | `rdf:ID="_uuid"` | `rdf:about="urn:uuid:uuid"` |
| references | `rdf:resource="#_uuid"` | `rdf:resource="urn:uuid:uuid"` |
| `conformsTo` | `urn:iso:std:iec:61970-552:2013` | `urn:iso:std:iec:61970-552:2016` |

The header profile inside every bundle is always converted with `552_ED2`
rules — `md:FullModel` / `dcat:Dataset` headers use `rdf:about` with
`urn:uuid:` in real documents regardless of the body edition.

**The edition only affects CIM XML export.** N-Quads export is
serialization-edition-independent: `export_to_nquads` writes every ID,
reference and named graph as an absolute `urn:uuid:` IRI from the bare ID
(`triplets.iri.absolute_id`), so a bundle's ED1 and ED2 produce byte-identical
`.nq` output — both valid input for any SPARQL engine. Only an absolute
`value_prefix` (`http://…`), which no bundle has, replaces `urn:uuid:`: on a class
`attrib` it is the ID prefix of every ID of the class, as CIM XML writes `rdf:about`, and of
every reference to one that would be `urn:uuid:`; on a reference key it prefixes its values, as
CIM XML writes them ([exports.md](exports.md#cim-xml-engines),
[terminology.md](terminology.md#prefixes)). The
`#uuid` fragment-reference pitfall that makes ED1 unsafe to load into a
triplestore is specific to RDF/XML (`rdf:resource="#uuid"` resolves against
the document `xml:base`, often the filename); it does not arise here because
N-Quads never uses relative fragments. Pass either edition for N-Quads; the
examples use ED2 only for consistency with the CIM XML calls beside them.

## Anatomy of a Bundle

A bundle is a dict of profile sections keyed by profile keyword
(`EQ`, `SSH`, ... / `AE`, `CO`, `RAS`, ...). Each section:

```
"AE": {
    "ProfileMetadata":     keyword, title, versionInfo, versionIRI, profileVersionIRI,
                           conformsTo, serialization, ... + "header": identity of the injected
                           header profile (keyword, title, identifier, versionInfo,
                           versionIRI)
    "ProfileNamespaceMap": prefix -> namespace (profile + header, merged)
    "ProfileXMLBase":      xml:base of the profile
    "<Class>":             {"attrib": {"attribute": rdf:ID|rdf:about, "value_prefix": ...},
                            "type": "Class", "inheritance": [...], "stereotyped": bool,
                            "namespace": ..., "parameters": [...]}
    "<Class.attribute>":   {"type": "Attribute", "dataType": ..., "xsd:type": ...,
                            "multiplicity": ..., "namespace": ...}
                            # xsd:type: any prefixed name (prefixes from ProfileNamespaceMap;
                            # xsd, rdf, rdfs built in) or absolute IRI, written as is as
                            # rdf:datatype / ^^<…>; xsd:string, rdf:langString and "" (no XSD,
                            # e.g. LangString) write a plain literal; an unbound prefix raises
                            # optional "language": a fixed tag ("en"), see below
    "<Class.Association>": {"type": "Association", "range": ..., "attrib": {...}}
    "<Class.enumAttr>":    {"type": "Enumeration", "range": ..., "values": [...]}
    "<EnumValue>":         {"type": "EnumerationValue", "namespace": ...}
    "<ExternalValue>":     {"type": "ExternalValue", "namespace": ...}
                            # a schema term no section defines, listed by reference data
                            # (NC PropertyReference values); see below
    "<Datatype>":          {"type": "Primitive" | "CIMDatatype" | "Compound" | "ConstrainedPrimitive",
                            "xsd:type": ..., "namespace": ...}
                            # supporting definitions referenced by the entries above
}
```

`type` is one string, derived by the generator. Every generated entry also carries
the RDFS source types of its object as lists, in source order, deduplicated, and left
out when the object has none:

- `"stereotype"`: the `cims:stereotype` values. A literal stays as its text; an IRI
  stereotype (`http://iec.ch/TC57/NonStandard/UML#attribute`) becomes its local name
  (`attribute`).
- `"rdf:type"`: the `rdf:type` values as prefixed names (`rdfs:Class`, `rdf:Property`,
  `cim:UnitSymbol` for an enum value). The prefixes come from the section's
  `ProfileNamespaceMap`, and `xsd`, `rdf` and `rdfs` are built in. An IRI in an
  unbound namespace stays absolute.

```json
"DateTimeStamp": {"description": "...", "type": "Primitive", "stereotype": ["Primitive", "eumd"],
                  "rdf:type": ["rdfs:Class"], "xsd:type": "xsd:dateTimeStamp", "namespace": "..."}
```

The `type` of a datatype entry is the first of `Primitive`, `CIMDatatype`,
`Compound`, `ConstrainedPrimitive` and `Enumeration` among its stereotypes. The other
stereotypes, such as `eumd` above, are kept in `stereotype` and never become `type`. If a datatype has none of
these stereotypes, its `type` is `""` and the generator logs a warning.
`iri.key_types(rdf_map)` reads all three: name → `{"type": ...}`, plus `stereotype` and
`rdf:type` where the entry has them. A hand-made schema can omit the lists.

`inheritance` (the class itself first, then its ancestors) and every `range` are
absolute IRIs: the generator resolves a relative `rdf:resource="#Name"` against the
profile's `xml:base`, so a cross-namespace parent (an NC class extending
`https://cim.ucaiug.io/ns#IdentifiedObject`) is stated, never guessed from the
child's namespace. Consumers that only need the local name use `iri.split_iri(…)[1]`.

Two class flavors matter for export:

- **concrete** classes (stereotype `concrete`) are instantiated with the
  edition's ID attribute (`rdf:ID` in ED1);
- **Description** classes (stereotype `Description`) are defined in another
  profile and referenced with `rdf:about` — e.g. NC profiles attaching
  associations to EQ equipment, or CGMES SSH updating `RegulatingCondEq`.
  `"stereotyped": true` marks them.

### Fixed language tag (`language`)

An Attribute entry with `"language": "<tag>"` writes every value of that KEY
language-tagged: `"text"@en` in N-Quads (pandas, polars, streaming; hence the rdflib /
pyshacl loader; the qlever SPARQL ingest writes a plain literal) and `xml:lang="en"` on
the literal element in both CIM XML engines, with or without `datatypes=`. Like
`xsd:type` the tag is read from the whole schema: the first entry of the KEY that
carries a `language` tags it in every profile. A tagged literal has no datatype
annotation, so the KEY's `xsd:type` (its first entry with one) must be `""`,
`xsd:string` or `rdf:langString`; any other type, or a tag that is not a well-formed
BCP 47 tag (`en`, `en-GB`), raises `ValueError` naming the KEY — in the exports and in
`schema.validate_structure`, which checks no datatype on a tagged KEY. The parsers drop the tag
([parsers.md](parsers.md)).

The generator gives every Attribute whose datatype is `rdf:LangString` (or
`rdf:langString`) `"language": "en"`; the RDFS fixes no tag. In the shipped bundles these
are the NC DatasetMetadata `description` and `versionNotes` (NC 2.4.1 and 2.5.0); the
CGMES bundles have no such Attribute. `ProfileMetadata.language` is the vocabulary's own
and tags nothing. Change or remove the tag in a downstream schema JSON, or on the loaded
bundle:

```python
from triplets.export_schema import schemas
from triplets.iri import load_rdf_map

rdf_map = load_rdf_map(schemas.ENTSOE_NC_2_5_0_552_ED2)      # a fresh dict per call
for section in rdf_map.values():                             # every profile tags it
    if "description" in section:
        section["description"]["language"] = "fr"
files = data.export_to_cimxml(rdf_map=rdf_map)   # <dcterms:description xml:lang="fr">…
```

### References to schema terms (`ExternalValue`)

The NC `*.PropertyReference` keys (ER, RA) reference a CIM property, not an object: their
range is `PropertyReference` and the generator gives them `"value_prefix": ""`. The exporters
look the VALUE name up as a schema name — in the file's profiles, then in any profile
(`Equipment.inService` from SSI). Names that no profile defines get an `ExternalValue` entry
in every section with such a key, from the EnergyReferenceData PropertyReference list in
`rdfs/ENTSOE_ERD/`. A name already defined gets no stub, so no stub shadows a real entry.

```json
{
  "GridStateAlteration.PropertyReference": {"type": "Association", "attrib": {"value_prefix": ""}},
  "ACDCConverter.p": {"namespace": "https://cim.ucaiug.io/ns#", "type": "ExternalValue"}
}
```

One property is listed once per CIM namespace (`cim16`, `cim17`, `cim`); the stub takes the
first listed namespace the bundle binds.

## How Exporters Pick a Section

`export/cimxml_utils.resolve_instance_config` resolves the header through
`triplets/_header.py` — one rule shared with `cgmes_tools.declared_profiles` —
against the schema's own identity metadata; there is no hardcoded per-release knowledge:

```
resolve_instance_config(instance_data, rdf_map)
|
|-> _instance_profile_hints(instance_data)
|   header fields in priority order:
|   Model.messageType > keyword > Model.profile > conformsTo
|
|-> _header.profile_sections(hints, rdf_map)
|   |-> _profile_identity_index(rdf_map)
|   |   every section registers: section key, ProfileMetadata.keyword,
|   |   versionIRI, profileVersionIRI, conformsTo -> section name
|   |-> every hint found in the index, in hint order (EQ, OP, SC for a CGMES 3.0 EQ file)
|   '-> fallback: legacy 2.4.15 Model.profile URL substrings (PROFILE_URL_MAP)
|-> fallback: the schema's root entries (a flat schema; warns on a schema with sections whose root entries define no class of the instance)
|
'-> _header.merge_sections(): the matched sections as one schema, merged like
    validation's rdf_map_scope; then a class concrete in any matched section is
    instantiated (rdf:ID in ED1), described (rdf:about) only when every matched
    section describes it; the first matched section gives the ProfileNamespaceMap
```

A flat schema — entries at the root, no profile sections — is used as it is. At the
root, a dict with a `type` string is an entry, one without is a profile section;
`ProfileMetadata` and `ProfileNamespaceMap` are neither.

`versionIRI` is the RDFS vocabulary's own IRI; `profileVersionIRI` is the profile
IRI headers declare. With W3C PROF descriptors in `rdfs/<bundle>/PROF/` it is the
`owl:versionIRI` of the `prof:Profile` whose own `owl:versionIRI` or one of whose
`prof:hasResource` equals the RDFS `versionIRI`; without PROF it equals `versionIRI`.
They differ only in NC: an NC dataset declares `dcterms:conformsTo`
`https://ap.cim4.eu/<Profile>/<ver>`, its vocabulary is `https://ap-voc.cim4.eu/...`.
CGMES 2.4.15 has no RDFS ontology header; its `versionIRI` is the ENTSO-E profile URI
constant (`entsoeURI`; EQ / EQBD `entsoeURIcore`, FH `europeanProfileURI`).

## Generation Pipeline

Two registry-driven scripts in `triplets/rdfs_tools/`; both take bundle names
as arguments and default to all:

```
python -m triplets.rdfs_tools.fetch_profiles [bundle ...]
|
|-> SOURCES registry: name -> {repo, ref (branch or commit), path?, prof_path?}
|-> shallow sparse fetch of the upstream ref
|-> per path: wipe + recreate rdfs/<bundle>/ (path), rdfs/<bundle>/PROF/ (prof_path),
|   copy *.rdf
'-> write SOURCE.json {repo, ref, commit, path, prof_path, fetched} into the first
    of them (PROF/ for a PROF-only spec)

python -m triplets.rdfs_tools.cim_rdfs_to_json [bundle ...]
|
|-> BUNDLES registry: name -> {rdfs_dir, header, exclude, index}
|
'-> build_bundle(name, spec)
    |
    |-> parse header RDFS -> convert_profile(552_ED2)   # header entries + namespaces
    |   '-> header identity (get_metadata) kept for ProfileMetadata["header"]
    |
    |-> parse all profile RDFS in rdfs_dir (minus exclude)
    |   parse(..., engine="python_lxml_pandas", local_resources=False)
    |   # lossless: ranges/inheritance/stereotypes are cross-namespace URIs
    |
    |-> profile_version_iris(rdfs_dir/PROF)   # RDFS versionIRI -> profile versionIRI
    |
    '-> per serialization edition (552_ED1, 552_ED2):
        |-> convert(): one section per RDFS profile (classes, attributes,
        |   associations, enumerations, datatypes + ProfileMetadata)
        |   # xsd:type: CIMDatatype .value → XSD rdfs:range, or → Primitive
        |   #   via cgmes_data_types_map; "" if neither resolves
        |   # attribute→class binding (rdfs_tools.get_class_parameters):
        |   # CIM-owned terms bind via rdfs:domain; reused external terms
        |   # (dcterms:/prov:/dcat:) via the non-inferential
        |   # schema:domainIncludes (application-profiles-library#92)
        |-> spec["index"]: section keying strategy
        |   index_by_keyword          (CGMES 3.0, NC — error on missing keyword)
        |   index_largest_per_keyword (CGMES 2.4 — dedup, "_" stripped)
        |-> inject header entries per section, only where missing
        |   (a profile's own definitions are never overwritten)
        '-> write triplets/export_schema/<name>_<edition>.json
```

Generation is deterministic — regenerating must produce no diff:

```shell
uv run python -m triplets.rdfs_tools.cim_rdfs_to_json
git diff --exit-code triplets/export_schema
```

## Onboarding a New Release

1. Add one entry to `SOURCES` (`fetch_profiles.py`) and one to `BUNDLES`
   (`cim_rdfs_to_json.py`). Unpublished drafts keep a `-dev` suffix
   until a release branch exists.
2. Fetch, generate, and run the roundtrip suite:

```shell
uv run python -m triplets.rdfs_tools.fetch_profiles ENTSOE_NC_X.Y.Z
uv run python -m triplets.rdfs_tools.cim_rdfs_to_json ENTSOE_NC_X.Y.Z
uv run pytest tests/test_roundtrip_nc.py -q
```

3. Commit the snapshot and the generated JSONs — the bundle appears as
   `schemas.ENTSOE_NC_X_Y_Z_552_ED*` automatically.

The roundtrip suite (`tests/test_roundtrip_nc.py`) parses every ReliCapGrid
(TSO, profile) example instance, exports it through the bundle, re-parses and
requires exact row-set equality — deviations are named per case in
`EXPECTED_FAILURES` (strict xfail, linked to the upstream issue) and `KNOWN_MISMATCH`,
never tolerated fuzzily.

## File Layout

```
rdfs/                              # RDFS sources (committed snapshots)
|-- README.md                      # provenance, onboarding, upstream defects
|-- ENTSOE_NC_2.4.1/               # fetched: *.rdf + PROF/ + SOURCE.json commit pin
|-- ENTSOE_NC_2.5.0/               # fetched: *.rdf + PROF/ + SOURCE.json commit pin
|-- ENTSOE_CGMES_2.4.15/           # legacy hand-collected
|-- ENTSOE_CGMES_3.0.0/            # legacy hand-collected RDFS; fetched PROF/ + SOURCE.json
'-- ENTSOE_FH/                     # header profiles for the CGMES bundles

triplets/rdfs_tools/
|-- fetch_profiles.py              # SOURCES registry, upstream snapshot fetch
|-- cim_rdfs_to_json.py            # BUNDLES registry, build_bundle(), converters
'-- rdfs_tools.py                  # RDFS query helpers (lossless parse, stereotypes)

triplets/export_schema/
|-- __init__.py                    # schemas object: filename -> attribute
'-- ENTSOE_*_552_ED{1,2}.json      # the generated bundles
```

## Usage

```python
import pandas
import triplets
from triplets.export_schema import schemas

data = pandas.read_RDF(["nc_instances.zip"])

# exporters take a bundle as rdf_map (Path or dict)
files = data.export_to_cimxml(rdf_map=schemas.ENTSOE_NC_2_4_1_552_ED1, export_to_memory=True)
# N-Quads is edition-independent (absolute urn:uuid: IRIs for every bundle) — see the note below
data.export_to_nquads("nc.nq", rdf_map=schemas.ENTSOE_NC_2_4_1_552_ED2)

# validation and its context enrichment use the same bundles, scoped to the profiles
report = data.validation.shacl.validate(shapes, rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1, rdf_map_scope=["EQ"])
report = report.validation.report.enrich(data=data, rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1, rdf_map_scope=["EQ"])

# a bundle is plain JSON — inspect it directly
import json
schema = json.loads(schemas.ENTSOE_NC_2_4_1_552_ED1.read_text())
print(schema["AE"]["ProfileMetadata"]["versionInfo"])     # profile version
print(schema["AE"]["ProfileMetadata"]["header"])          # injected header identity
```
