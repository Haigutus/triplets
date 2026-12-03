# RDFS schema sources

Committed snapshots of the RDFS profile definitions that `triplets/export_schema/*.json`
is generated from. Snapshots are committed (not fetched at build time) so schema
generation is reproducible offline and upstream changes arrive as reviewable diffs.

| Directory | Source | Version authority |
|---|---|---|
| `ENTSOE_NC_2.4.1/` | [entsoe/application-profiles-library](https://github.com/entsoe/application-profiles-library) release branch `ncp-v2-4-1` | branch name + `SOURCE.json` commit pin |
| `ENTSOE_NC_2.5.0/` | same repo, release branch `ncp-v2-5-0` (tag `ncp-2.5.0`) | branch name + `SOURCE.json` commit pin |
| `ENTSOE_CGMES_3.0.0/PROF/` | [entsoe/application-profiles-library](https://github.com/entsoe/application-profiles-library) commit `f256fdb` (`main` before CGMES moved out; `cgmes-v3-0` has no PROF) | `PROF/SOURCE.json` commit pin |
| `ENTSOE_ERD/` | [entsoe/EnergyReferenceData](https://github.com/entsoe/EnergyReferenceData) PropertyReference reference data (CC BY 4.0): 5.0.0 from `docs/PropertyReference.rdf` at `3d8a1ffa31`, 5.1.0 from [entsoe/ReliCapGrid](https://github.com/entsoe/ReliCapGrid) `Instance/referenceData/NetworkCode/cimxml/PropertyReference-ReferenceData.xml` at `fe9cd6c` | version in filenames (`dcat:version` inside) |
| `ENTSOE_CGMES_2.4.15/`, `ENTSOE_CGMES_3.0.0/`, `ENTSOE_FH/` | legacy hand-collected RDFS sets (predate the fetch workflow) | version in filenames |

NCP 2.4.2 is **not** onboarded (already published; ENTSO-E will not patch it). NCP 2.5.0
has the DatasetMetadata class linkage restored via `schema:domainIncludes`
([application-profiles-library#99](https://github.com/entsoe/application-profiles-library/pull/99),
fixes [#92](https://github.com/entsoe/application-profiles-library/issues/92)).

Every bundle section carries two IRIs in `ProfileMetadata`:

- `versionIRI`: the RDFS vocabulary's own IRI — `owl:versionIRI` of the ontology; for
  CGMES 2.4.15, which has no ontology header, its `entsoeURI` (EQ / EQBD:
  `entsoeURIcore`).
- `profileVersionIRI`: the profile IRI instances declare (`dcterms:conformsTo`,
  `Model.profile`). Taken from the optional PROF descriptors in `PROF/` — the profile
  whose own `owl:versionIRI` or one of whose `prof:hasResource` equals the RDFS
  `versionIRI` — else equal to `versionIRI`.

Profile resolution matches both. They differ only in NCP (`https://ap-voc.cim4.eu/<Profile>/<ver>`
vocabulary vs `https://ap.cim4.eu/<Profile>/<ver>` profile, which only PROF carries);
in CGMES they are the same IRI. The NCP and CGMES 3.0 snapshots hold `PROF/`.

Upstream files are versionless by name (git-diff friendly); the release branch is the
authoritative version — per-profile `owl:versionInfo` inside the files lags the release
(e.g. the AE profile says 2.4.0 on `ncp-v2-4-1`). Each fetched snapshot carries a
`SOURCE.json` with `{repo, ref, commit, path, fetched}`.

## Onboarding a new release

1. Add an entry to `SOURCES` in `triplets/rdfs_tools/fetch_profiles.py`
   (name, upstream ref, path) and to `BUNDLES` in
   `triplets/rdfs_tools/cim_rdfs_to_json.py` (rdfs dir, header profile, indexing).
2. ```
   uv run python -m triplets.rdfs_tools.fetch_profiles ENTSOE_NC_X.Y.Z
   uv run python -m triplets.rdfs_tools.cim_rdfs_to_json ENTSOE_NC_X.Y.Z
   ```
3. Commit `rdfs/ENTSOE_NC_X.Y.Z/` and the generated
   `triplets/export_schema/ENTSOE_NC_X.Y.Z_552_ED*.json` — the bundle is
   automatically available as `schemas.ENTSOE_NC_X_Y_Z_552_ED*`.
4. Run the roundtrip suite: `uv run pytest tests/test_roundtrip_nc.py -q`.

Generation is deterministic: rerunning `cim_rdfs_to_json` must produce no diff
(`git diff --exit-code triplets/export_schema`).

## Streamlining roadmap (not yet implemented)

- Merge `SOURCES` + `BUNDLES` into one registry keyed by upstream ref, with the bundle
  name derived from it (`ncp-v2-5-0` → `ENTSOE_NC_2.5.0`) — onboarding becomes one
  registry line + two commands.
- CI reproducibility guard: regenerate schemas and `git diff --exit-code
  triplets/export_schema` to prevent hand-edited JSON drift.
- Automate the fetch of the upstream `SHACL/*.ttl` snapshots with the same fetch
  spec (the shape files the tests use are the `test_data/CGMES-AP` and
  `test_data/application-profiles-library-cgmes-v2-4` git submodules, not fetched snapshots).
- Migrate the legacy CGMES snapshots to the fetch workflow (upstream branches
  `cgmes-v3-0` / `cgmes-v2-4`); filenames differ from the local copies, so that is a
  separate migration with its own regeneration diff review.

## Known upstream defects (reported)

- `ncp-v2-4-2` dropped `rdfs:domain` from 11 URI-typed `dcat:Dataset` properties
  in `DatasetMetadata-AP-Voc-RDFS2020.rdf` (`conformsTo`, `publisher`, `license`,
  `accessRights`, …; upstream commit `489c5c51ac4f`) — they cannot be tied to the
  Dataset class, so a schema from that branch would lack header attributes.
  Reported as [application-profiles-library#92](https://github.com/entsoe/application-profiles-library/issues/92);
  fixed in NCP 2.5.0 (`ENTSOE_NC_2.5.0`) by
  [PR #99](https://github.com/entsoe/application-profiles-library/pull/99) using
  `schema:domainIncludes` for reused external terms. 2.4.2 stays unpatched.
- Several ReliCapGrid example instances (`cgmes-3.0_ncp-2.5_tc-2.0`) do not conform to
  the released NCP 2.5.0 profiles; each case is listed with its upstream issue in
  `EXPECTED_FAILURES` / `KNOWN_MISMATCH` in `tests/test_roundtrip_nc.py`
  ([relicapgrid#30](https://github.com/entsoe/relicapgrid/issues/30),
  [#340](https://github.com/entsoe/relicapgrid/issues/340),
  [#399](https://github.com/entsoe/relicapgrid/issues/399),
  [#400](https://github.com/entsoe/relicapgrid/issues/400)).
