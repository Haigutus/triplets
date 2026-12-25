# RDFS schema sources

The RDFS files of the profiles. The export schemas in `triplets/export_schema/` are generated from them:
[docs/export_schemas.md](../docs/export_schemas.md#generation-pipeline). The files are in the repository, so the generation
needs no network, and a change of the source is visible in git.

| Directory | Source | Version |
|---|---|---|
| `ENTSOE_NC_2.4.1/` | [entsoe/application-profiles-library](https://github.com/entsoe/application-profiles-library), branch `ncp-v2-4-1` | commit in `SOURCE.json` |
| `ENTSOE_NC_2.5.0/` | the same repository, branch `ncp-v2-5-0` | commit in `SOURCE.json` |
| `ENTSOE_CGMES_3.0.0/PROF/` | the same repository, commit `f256fdb` | commit in `PROF/SOURCE.json` |
| `ENTSOE_ERD/` | the PropertyReference list (CC BY 4.0). 5.0.0: `docs/PropertyReference.rdf` of [entsoe/EnergyReferenceData](https://github.com/entsoe/EnergyReferenceData). 5.1.0: `Instance/referenceData/NetworkCode/cimxml/PropertyReference-ReferenceData.xml` of [entsoe/ReliCapGrid](https://github.com/entsoe/ReliCapGrid) | in the file names. Commits: `3d8a1ffa31` and `fe9cd6c` |
| `ENTSOE_CGMES_2.4.15/`, `ENTSOE_CGMES_3.0.0/` | ENTSO-E RDFS files, copied by hand. The header file of 3.0.0 is from [entsoe/CGMES-AP](https://github.com/entsoe/CGMES-AP), commit `e96dd4e` | in the file names |
| `ENTSOE_FH/` | ENTSO-E header files, copied by hand: the document header 2.3.5, which adds the `dcterms`, `dcat`, `prov` and `eumd` KEYs to the CGMES header ([docs/export_schemas.md](../docs/export_schemas.md#the-file-header)), and the dataset metadata 3.0.0, which no bundle uses | in the file names |

- `SOURCE.json` has `repo`, `ref`, `commit` and `fetched` (the date), and the directories `path` and `prof_path`.
- The RDFS files of the NC profiles have no version in their names. The branch gives the version of the release. The
  `owl:versionInfo` in a file is the version of that profile: AE is 2.4.0 in NC 2.4.1.

Every section of a schema has two IRIs in its `ProfileMetadata`. The CIM XML export compares both with the header of a data
file, see [How Exporters Pick a Section](../docs/export_schemas.md#how-exporters-pick-a-section):

| Field | Taken from | NC example |
|---|---|---|
| `versionIRI` | `owl:versionIRI` in the RDFS file. In CGMES 2.4.15 `entsoeURI`, for EQ and EQBD `entsoeURIcore`, for FH `europeanProfileURI` | `https://ap-voc.cim4.eu/AssessedElement/2.4` |
| `profileVersionIRI` | the PROF file whose `owl:versionIRI` or `prof:hasResource` is the `versionIRI`. Without such a file it is the `versionIRI` | `https://ap.cim4.eu/AssessedElement/2.4` |

They are different only in the NC profiles.

## Onboarding a new release

See [docs/export_schemas.md](../docs/export_schemas.md#onboarding-a-new-release).

## Known upstream defects

There is no schema for NC 2.4.2 (branch `ncp-v2-4-2`). In its RDFS, 11 header properties have no class, such as `conformsTo`,
`publisher` and `license`. The header class of a schema would not have them.

Some ReliCapGrid example files do not match the NC 2.5.0 profiles. Rows with a class or KEY that the profiles do not define are
left out by the CIM XML export. The files and KEYs are in `EXPECTED_FAILURES` and `KNOWN_MISMATCH` in
`tests/test_roundtrip_nc.py`.
