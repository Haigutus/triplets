# Export Schemas

<!-- For contributors: edit this file. docs/source/guides/export_schemas.md includes it in the published docs. -->

An export schema describes the classes and KEYs of the profiles: namespace, datatype, number of values. The CIM XML and
N-Quads exports, SPARQL and the validation read it. Give it as `rdf_map`: a bundled schema, the path of your own JSON file, or
a dict.

## Shipped Bundles

Each bundle is a JSON file with all profiles of one release. `ED1` and `ED2` are the two editions of the CIM XML format:

| `schemas.` | Profile sections |
|--------|--------|
| `ENTSOE_CGMES_2_4_15_552_ED1`, `…_ED2` | `DL`, `DY`, `EQBD`, `EQ`, `FH`, `GL`, `SV`, `SSH`, `TPBD`, `TP` |
| `ENTSOE_CGMES_3_0_0_552_ED1`, `…_ED2` | `DL`, `DY`, `EQ`, `EQBD`, `GL`, `OP`, `SC`, `SV`, `SSH`, `TP` |
| `ENTSOE_NC_2_4_1_552_ED1`, `…_ED2` | `AE`, `AS`, `CO`, `ER`, `GD`, `IAM`, `MA`, `OR`, `PS`, `PSP`, `RA`, `RAS`, `SAR`, `SM`, `SIS`, `SHS`, `SSI` |
| `ENTSOE_NC_2_5_0_552_ED1`, `…_ED2` | the same as NC 2.4.1 |

Each `schemas.` name is the path of a JSON file in `triplets/export_schema/`. The bundles are generated from RDFS files
([`rdfs/README.md`](https://github.com/Haigutus/triplets/blob/main/rdfs/README.md)). Do not edit them by hand.

## 552_ED1 vs 552_ED2

The two editions write IDs and references in different forms:

| | `552_ED1` (2013) | `552_ED2` (2016) |
|---|---|---|
| object | `rdf:ID="_<ID>"` | `rdf:about="urn:uuid:<ID>"` |
| object whose class another profile defines | `rdf:about="#_<ID>"` | `rdf:about="urn:uuid:<ID>"` |
| reference | `rdf:resource="#_<ID>"` | `rdf:resource="urn:uuid:<ID>"` |

The file header (`md:FullModel` or `dcat:Dataset`) has the `ED2` form in both.

Only the CIM XML export depends on the edition. N-Quads, SPARQL and the validation give the same result with both.

## The File Header

Every section also has the classes and KEYs of the file header:

| Bundles | Header profile | Class |
|---|---|---|
| CGMES 2.4.15, CGMES 3.0.0 | the CGMES File Header (`FH`) of IEC 61970-600-2 | `FullModel`, `DifferenceModel` |
| NC 2.4.1, NC 2.5.0 | Dataset Metadata (`DM`) 3.0 | `Dataset` |

The CGMES header has no `dcterms` and `dcat` KEYs. In a `FullModel` that has them they are
[undefined names](exports.md#names-that-the-schema-does-not-have). To export them, add the ENTSO-E document header, which
defines them for a `FullModel`. Its RDFS file is in the repository, not in the installed package:

```python
import triplets
from triplets.export_schema import schemas
from triplets.rdfs_tools.cim_rdfs_to_json import convert_profile
from triplets.rdfs_tools.rdfs_tools import load_all_to_dataframe

rdf_map = triplets.iri.load_rdf_map(schemas.ENTSOE_CGMES_3_0_0_552_ED2)
header = convert_profile(load_all_to_dataframe("rdfs/ENTSOE_FH/Header-AP-Voc-RDFS2020_v2-3-5.rdf"))
for section in rdf_map.values():
    section["ProfileNamespaceMap"] = {**header["ProfileNamespaceMap"], **section["ProfileNamespaceMap"]}
    for name, entry in header.items():
        section.setdefault(name, entry)
```

## Anatomy of a Bundle

A bundle has one section for each profile. A section has one entry for each class, KEY, enumeration value and datatype.
This is a shortened part of `ENTSOE_CGMES_3.0.0_552_ED1.json`:

```json
{
  "EQ": {
    "ProfileMetadata": {
      "keyword": "EQ",
      "versionInfo": "3.0.0",
      "versionIRI": "http://iec.ch/TC57/ns/CIM/CoreEquipment-EU/3.0",
      "profileVersionIRI": "http://iec.ch/TC57/ns/CIM/CoreEquipment-EU/3.0"
    },
    "ProfileNamespaceMap": {"cim": "http://iec.ch/TC57/CIM100#", "xsd": "http://www.w3.org/2001/XMLSchema#"},
    "Breaker": {
      "type": "Class",
      "namespace": "http://iec.ch/TC57/CIM100#",
      "attrib": {"attribute": "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}ID", "value_prefix": "_"},
      "inheritance": ["http://iec.ch/TC57/CIM100#Breaker", "http://iec.ch/TC57/CIM100#ProtectedSwitch"],
      "parameters": ["Switch.retained", "Equipment.EquipmentContainer"]
    },
    "Switch.retained": {
      "type": "Attribute",
      "namespace": "http://iec.ch/TC57/CIM100#",
      "dataType": "Boolean",
      "xsd:type": "xsd:boolean",
      "multiplicity": "1..1",
      "xsd:minOccours": "1",
      "xsd:maxOccours": "1"
    },
    "Equipment.EquipmentContainer": {
      "type": "Association",
      "namespace": "http://iec.ch/TC57/CIM100#",
      "attrib": {"attribute": "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}resource", "value_prefix": "#_"},
      "range": "http://iec.ch/TC57/CIM100#EquipmentContainer",
      "multiplicity": "0..1",
      "xsd:minOccours": "0",
      "xsd:maxOccours": "1"
    }
  }
}
```

The `type` of an entry:

| `type` | The entry is |
|---|---|
| `Class` | a class |
| `Attribute` | a KEY with a text: `Switch.retained` |
| `Association` | a KEY with a reference: `Equipment.EquipmentContainer` |
| `Enumeration` | a KEY with an enumeration value: `SynchronousMachine.type` |
| `EnumerationValue` | an enumeration value: `SynchronousMachineKind.generator` |
| `ExternalValue` | a name that no profile defines, see [below](#references-to-schema-terms-externalvalue) |
| `Primitive`, `CIMDatatype`, `Compound`, `ConstrainedPrimitive` | a datatype: `ActivePower`. The `type` is `""` when the RDFS gives none of these |

The fields of an entry:

| Field | Entries | Meaning |
|---|---|---|
| `namespace` | all | the IRI in front of the name |
| `attrib` | Class, Association, Enumeration | `attribute`: the XML attribute for the ID or the reference. `value_prefix`: the text in front of it. `""` means that the VALUE is a name with its own entry. It can also be an [IRI](terminology.md#prefixes) |
| `parameters` | Class | the KEYs of the class, inherited KEYs included |
| `inheritance` | Class | IRIs of the class and its parents |
| `stereotyped` | Class | `true`: another profile defines the class, this profile adds KEYs to it |
| `xsd:minOccours`, `xsd:maxOccours` | KEYs | lowest and highest number of values. `"n"` is no limit. `multiplicity` has both as one text |
| `range` | Association, Enumeration | IRI of the class or enumeration that the VALUE belongs to |
| `values` | Enumeration | names of the allowed values |
| `xsd:type` | Attribute, datatypes | datatype of the text, see [Datatypes](#datatypes-xsdtype). The bundles also have it on Association and Enumeration, where it has no effect |
| `dataType` | Attribute | name of the datatype entry |
| `language` | Attribute | [fixed language tag](#fixed-language-tag-language) |
| `description` | all but `ExternalValue` | text from the RDFS. `enrich` adds it to the findings |
| `stereotype`, `rdf:type` | all but `ExternalValue` | types from the RDFS, as lists. Left out when the RDFS has none. `triplets.iri.key_types(rdf_map)` reads them |

A datatype entry of the NC bundles:

```json
"DateTimeStamp": {"description": "...", "type": "Primitive", "stereotype": ["Primitive", "eumd"],
                  "rdf:type": ["rdfs:Class"], "xsd:type": "xsd:dateTimeStamp", "namespace": "..."}
```

The other parts of a section:

| Part | Holds |
|---|---|
| `ProfileMetadata` | what the RDFS says about the profile. `header` has the same for the header profile |
| `ProfileNamespaceMap` | prefixes and their namespaces |
| `ProfileXMLBase` | the `xml:base` of the RDFS file |

In `ProfileMetadata`, `versionIRI` is the IRI of the RDFS file and `profileVersionIRI` is the IRI that data files give in their
header. They differ only in the NC profiles.

### Your own schema

Change a bundled schema, as in the example [below](#fixed-language-tag-language), or write your own dict or JSON file.

- Every entry needs `type` and `namespace`, and a `Class` also needs `attrib`. For a class without `namespace` or `attrib`
  the CIM XML export raises `KeyError`. A reference KEY without `attrib` is written as text in CIM XML. An Attribute without
  `type` or `namespace` is left out of CIM XML without a message, and gets the namespace `http://triplets#` in N-Quads.
- The validation needs the other fields. `validate_structure` checks only the KEYs in `parameters`.
- Sections are optional. Without them, put the entries at the top level: the exports use them for every file, and the
  validation takes them without `rdf_map_scope`. A dict with a `type` text is an entry, a dict without one is a section.

### Datatypes (`xsd:type`)

`xsd:type` is a full IRI or a name with a prefix from `ProfileNamespaceMap`: `xsd:float`, `cim:ActivePower`. The prefixes
`xsd`, `rdf` and `rdfs` always work. `xsd:string`, `rdf:langString` and `""` give a text without a datatype.

N-Quads and SPARQL always use the datatype. The CIM XML export writes `rdf:datatype` only with `datatypes=True`. These
functions and `validate_structure` raise `ValueError` for an unknown prefix or a name without one, also when the data does
not have the KEY.

### Fixed language tag (`language`)

An Attribute with `"language": "en"` gives every VALUE of the KEY this language: `"text"@en` in N-Quads and SPARQL,
`xml:lang="en"` in CIM XML. The readers leave the tag out ([parsers.md](parsers.md#known-limitations)).

- The first section with a `language` for the KEY sets it for all profiles.
- The `xsd:type` must be `""`, `xsd:string` or `rdf:langString`, and the tag must look like `en` or `en-GB`. Anything else
  raises `ValueError` with the name of the KEY, in the exports, in SPARQL and in `validate_structure`.

In the NC bundles, `description` and `versionNotes` of the header have the tag `en`: the generator gives it to every Attribute
with the datatype `rdf:LangString`. The CGMES bundles have no tag. The `language` in `ProfileMetadata` has no effect. Change
or remove a tag on the loaded schema:

```python
import pandas
import triplets
from triplets.export_schema import schemas
from triplets.iri import load_rdf_map

data = pandas.read_RDF(["nc_instances.zip"])
rdf_map = load_rdf_map(schemas.ENTSOE_NC_2_5_0_552_ED2)      # a new dict on every call
for section in rdf_map.values():                             # every profile has the tag
    if "description" in section:
        section["description"]["language"] = "fr"
files = data.export_to_cimxml(rdf_map=rdf_map)   # <dcterms:description xml:lang="fr">…
```

### References to schema terms (`ExternalValue`)

The VALUE of the NC `*.PropertyReference` KEYs (in ER and RA) is the name of a CIM property, not an ID. Their `value_prefix` is
`""`: the exports take the namespace from the entry of that name, first in the profiles of the file, then in all others. A
property that no profile defines has an `ExternalValue` entry:

```json
{
  "GridStateAlteration.PropertyReference": {"type": "Association", "attrib": {"value_prefix": ""}},
  "ACDCConverter.p": {"namespace": "https://cim.ucaiug.io/ns#", "type": "ExternalValue"}
}
```

## How Exporters Pick a Section

The CIM XML export reads the header of each file:

1. It takes `Model.messageType`, `keyword`, `Model.profile` and `conformsTo`, in this order.
2. It compares each value with the section names and with `keyword`, `versionIRI`, `profileVersionIRI` and `conformsTo` in
   `ProfileMetadata`. A value that several sections have selects none of them.
3. If no section is found, it looks for parts of the CGMES 2.4.15 profile URLs: `EquipmentCore` selects `EQ`.
4. If still none is found, it uses the entries at the top level. The bundles have none: a warning says that the header `matches
   none of the schema profiles`, and the file has no objects unless you set `export_undefined=True`.

Several sections, such as `EQ`, `OP` and `SC` for a CGMES 3.0 EQ file, are merged as in the
[validation](validation.md#merged-schema-schema_scopescoped_rdf_map). A class that one of them defines and another only
extends (`stereotyped`) is written as a defined class.

`cgmes_tools.declared_profiles(data, rdf_map)` gives the sections of each file. `cgmes_tools.validate_by_header` uses them.

## Generation Pipeline

Run the scripts in a checkout of the repository. Without a name they do every release in their list, `SOURCES` or `BUNDLES`:

```shell
# download the RDFS files into rdfs/<bundle>/. The files there are deleted first
uv run python -m triplets.rdfs_tools.fetch_profiles ENTSOE_NC_2.5.0
# write triplets/export_schema/<bundle>_552_ED1.json and _552_ED2.json
uv run python -m triplets.rdfs_tools.cim_rdfs_to_json ENTSOE_NC_2.5.0
```

`SOURCES` in `fetch_profiles.py` has the git repository, the branch or commit (`ref`) and the directories: `path` for the RDFS
files, `prof_path` for the PROF files. It covers the NC bundles, and for CGMES 3.0.0 only the PROF files. The other CGMES files
are copied by hand.

`BUNDLES` in `cim_rdfs_to_json.py` has all bundles, and says how each schema is made:

| Key | Meaning |
|---|---|
| `rdfs_dir`, `exclude` | directory of the RDFS files, and files to leave out |
| `header` | RDFS file of the header profile. Its entries are added to every section that does not have them |
| `external_values` | list of CIM properties for the `ExternalValue` entries |
| `index` | how the sections are named. `index_by_keyword`: by `keyword`. `index_largest_per_keyword`: the same without `_`, and only the largest of several files with one keyword |

- A property belongs to a class by `rdfs:domain` or `schema:domainIncludes`. One without either is in no `parameters`, and is
  logged as a warning.
- An association that is not used (`AssociationUsed` is `No`) is left out.
- A CIM datatype gets the `xsd:type` of its `.value`, and a primitive the one in `cgmes_data_types_map`.
- An RDFS file without a `keyword` is left out and logged as an error.

The same RDFS files always give the same JSON. This must show no difference:

```shell
uv run python -m triplets.rdfs_tools.cim_rdfs_to_json
git diff --exit-code triplets/export_schema
```

## Onboarding a New Release

1. Add the release to `SOURCES` and `BUNDLES`. The test in step 2 covers only the schemas in `ROUNDTRIP_MAPS` and
   `RESOLUTION_BUNDLES` of `tests/test_roundtrip_nc.py`: add the new ones there.
2. Fetch, generate and test:

```shell
uv run python -m triplets.rdfs_tools.fetch_profiles ENTSOE_NC_X.Y.Z
uv run python -m triplets.rdfs_tools.cim_rdfs_to_json ENTSOE_NC_X.Y.Z
uv run pytest tests/test_roundtrip_nc.py -q
```

3. Commit `rdfs/ENTSOE_NC_X.Y.Z/` and the JSON files. The schemas are then `schemas.ENTSOE_NC_X_Y_Z_552_ED1` and `…_ED2`.

The test reads the NC files of ReliCapGrid, exports them with the schema and reads the result. All rows must be the same.
Known differences are in `EXPECTED_FAILURES` and `KNOWN_MISMATCH`.

## File Layout

```
rdfs/                              # RDFS sources, see rdfs/README.md

triplets/rdfs_tools/
|-- fetch_profiles.py              # SOURCES, downloads the RDFS files
|-- cim_rdfs_to_json.py            # BUNDLES, writes the schemas
|-- rdfs_tools.py                  # functions that read RDFS
|-- cim_rdfs_to_html.py            # RDFS as HTML pages
'-- RDFS_to_AzureDTDL_V2.py        # RDFS as Azure DTDL

triplets/export_schema/
|-- __init__.py                    # the schemas object
'-- ENTSOE_*_552_ED{1,2}.json      # the bundles
```

## Usage

```python
import json

import pandas
import triplets
from triplets.export_schema import schemas

rdf_map = schemas.ENTSOE_NC_2_5_0_552_ED1
data = pandas.read_RDF(["nc_instances.zip"])

# exports
files = data.export_to_cimxml(rdf_map=rdf_map, export_to_memory=True)
data.export_to_nquads("nc.nq", rdf_map=rdf_map)

# validation, with the descriptions of the schema
violations = data.validation.shacl.validate("shapes.ttl", rdf_map=rdf_map, rdf_map_scope=["AE"])
violations = violations.validation.report.enrich(data=data, rdf_map=rdf_map)

# a bundle is a JSON file
schema = json.loads(rdf_map.read_text())
print(schema["AE"]["ProfileMetadata"]["versionInfo"])     # version of the profile
print(schema["AE"]["ProfileMetadata"]["header"])          # the header profile
```
