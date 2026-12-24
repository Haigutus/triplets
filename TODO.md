# TODO

Open work only. Finished work is in CHANGELOG.md, how things work is in docs/.

## Correctness / coverage

- [ ] The pandas, polars and duckdb engines skip a shape with a `sh:target` that has no `sh:select`
  (`sh:SPARQLTargetType`, JavaScript target). They warn and list it in `skipped_shapes`.
- [ ] These engines compare only numbers, `xsd:date` and `xsd:dateTime` (`validation/value_space.py`):
  - a range rule with a limit of another type (`xsd:time`, `xsd:duration`, a string) is skipped;
  - `sh:lessThan` and `sh:lessThanOrEquals` read values of another type as numbers, so a value that is no number is a
    finding. pyshacl compares them in their own type.
- [ ] `string_to_number=True` of the tableview functions raises on DuckDB
  (`tools/duckdb_engine.py:_check_string_to_number`).
- [ ] A tableview has no `INSTANCE_ID`. `tableview_to_triplets` can give all rows only one, with `instance_id=`: the file that
  each value came from is lost.
- [ ] CIM XML export of a DuckDB table loads the whole table. It could read one instance at a time
  (`ORDER BY INSTANCE_ID`). The N-Quads export already reads in parts.
- [ ] No test validates a DuckDB database that is larger than the memory.
- [ ] Compiled CIM XML export with several threads: one file with several threads
  (prototype on the branch `explore/cimxml-export-threading`, https://github.com/Haigutus/triplets/issues/87), or one
  thread for each file (https://github.com/Haigutus/triplets/issues/213).

## qlever (local source build)

- [ ] Use `ad-freiburg/qlever` for `vendor/qlever` when https://github.com/ad-freiburg/qlever/pull/3074 is merged
  (issue https://github.com/ad-freiburg/qlever/issues/3075).
- [ ] The qlever test `LibQlever.buildIndexAndRunQuery` crashes here, also without our change. Report it if their CI has
  the same crash.
- [ ] The index files in `$TMPDIR/triplets-qlever/` are never deleted: one index for each data and schema.
- [ ] The build is not tested on macOS.

## Process

- [ ] Archive the branch `dev_shacl` when nothing more is taken from it: tag it, then delete it locally and on GitHub. It is
  checked out in the main worktree.

## ENTSO-E SHACL notes (application-profiles-library)

- [ ] 17 shapes use `sh:SPARQLTarget`. A validator without SHACL-AF does not run them and does not say so.

## Export schemas

- [ ] `SOURCES` (`fetch_profiles.py`) and `BUNDLES` (`cim_rdfs_to_json.py`) could be one list, so that a new release is added
  in one place.
- [ ] CI could generate the schemas again and fail when a JSON file changes.
- [ ] `fetch_profiles` could also fetch the CGMES RDFS files, which are copied by hand.
