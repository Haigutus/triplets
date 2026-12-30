# Testing

<!-- For contributors: edit this file. docs/source/guides/testing.md includes it in the published docs. -->

## Quick Start

```shell
# all tests, without the benchmarks
pytest -n auto -q

# run only parser tests
pytest tests/test_parser.py tests/test_parity_parser.py -v
```

A test that needs data you do not have is skipped.

## Requirements

```shell
pip install -e ".[dev]"
```

The `dev` extra installs the test tools and all engines except DuckDB. Add `duckdb` to test that engine too:

```shell
pip install -e ".[dev,duckdb]"
```

To test the compiled engines, build them first: see [Building](building.md).

## Test Files

The docstring at the top of each file says what it tests.

| Area | Files | Data |
|---|---|---|
| Parser | `test_parser.py`, `test_parser_nquads.py`, `test_parser_text.py`, `test_path_handling.py`, `test_compiled_modules.py` | `tests/data`; RealGrid when present |
| Tools, CGMES tools | `test_import.py`, `test_tools.py`, `test_cgmes_tools.py`, `test_difference_models.py`, `test_duckdb_table.py`, `test_lazyframe.py`, `test_api_surface.py` | relicapgrid |
| Same result on every engine | `test_parity_parser.py`, `test_parity_tools.py`, `test_parity_export.py`, `test_parity_cgmes_tools.py`, `test_parity_validation.py`, `test_parity_shacl_matrix.py`, `test_parity_shacl_raw.py` | relicapgrid, CGMES-AP; RealGrid and the CGMES 2.4 shapes for the benchmarks |
| Choice of engine, caches, extras | `test_engines_api.py`, `test_engine_state.py`, `test_engine_detect.py`, `test_missing_extra.py` | none |
| `triplets.iri` | `test_iri.py` | none |
| Export | `test_export_comment.py`, `test_export_file_names.py`, `test_export_profiles.py`, `test_export_undefined.py`, `test_export_xml_characters.py`, `test_roundtrip_nc.py`, `test_cim_spreadsheet.py` | relicapgrid |
| SPARQL | `test_sparql.py` (rdflib), `test_sparql_oxigraph.py`, `test_sparql_qlever.py`, `test_sparql_qlever_ingest.py` | relicapgrid; the qlever tests need the qlever extension |
| Validation | `test_validation.py`, `test_shacl_ir.py`, `test_shacl_engines.py`, `test_shacl_report.py`, `test_schema_validation.py`, `test_schema_references.py`, `test_schema_scope.py`, `test_cgmes_validation.py`, `test_validation_context.py`, `test_locations.py`, `test_sarif.py` | relicapgrid, CGMES-AP, CGMES 2.4 shapes |
| Two files with the same header ID | `test_duplicate_header_ids.py` | none |
| RDFS tools | `test_rdfs_tools.py` | `rdfs/` in the repository |
| Benchmarks | `test_benchmarks_realgrid.py` | RealGrid |

## Test Data

**In the repository**:
- `tests/data/minimal_cim.xml` — a small CIM file with 5 objects
- `tests/data/sarif-schema-2.1.0.json` — the SARIF 2.1.0 schema, to check the SARIF export
- `test_data/TestConfigurations_packageCASv2.0/MicroGrid`, `…/MiniGrid` and
  `test_data/CGMES_ConformityAssessmentScheme_TestConfigurations_v3-0-3` — CGMES 2.4.15 and 3.0 models with their
  difference models. They are unchanged files of the ENTSO-E conformity assessment, owned by ENTSO-E and provided "as it is".
  The official source are the packages
  [2.0](https://www.entsoe.eu/Documents/CIM_documents/Grid_Model_CIM/TestConfigurations_packageCASv2.0.zip) and
  [3.0.3](https://www.entsoe.eu/Documents/CIM_documents/Grid_Model_CIM/CGMES_ConformityAssessmentScheme_TestConfigurations_v3-0-3.zip)
  on the [ENTSO-E website](https://www.entsoe.eu/data/cim/cim-conformity-and-interoperability/). The folders are those of
  the packages, a zip file in a package is a folder with its name

**Submodules** (`git submodule update --init test_data/relicapgrid test_data/CGMES-AP test_data/application-profiles-library-cgmes-v2-4`):
- `test_data/relicapgrid/` — [ReliCapGrid](https://github.com/entsoe/relicapgrid): CGMES 3.0 grids and NC 2.5 files
- `test_data/CGMES-AP/` — [CGMES-AP](https://github.com/entsoe/CGMES-AP): CGMES 3.0 SHACL shapes
- `test_data/application-profiles-library-cgmes-v2-4/` — [application-profiles-library](https://github.com/entsoe/application-profiles-library) branch `cgmes-v2-4`: CGMES 2.4 SHACL shapes

**Git LFS** (`git lfs pull`):
- `test_data/TestConfigurations_packageCASv2.0/RealGrid/CGMES_v2.4.15_RealGridTestConfiguration_v2.zip`
  — a large CGMES model (1.14 million rows) for the benchmarks

## Engine Detection

The parser tests run on every engine that is installed (fixture `parser_engine` in `conftest.py`):

| Engine | Tested when |
|---|---|
| `python_lxml_pandas` | always |
| `python_lxml_arrow` | pyarrow is installed |
| `cython_pugixml_arrow` | the compiled extension is built |

## Running Specific Engine Tests

```shell
# only the core engine
pytest tests/test_parser.py -v -k "python_lxml_pandas"

# only the arrow engines
pytest tests/test_parser.py -v -k "python_lxml_arrow or cython_pugixml_arrow"

# the engines against each other
pytest tests/test_parity_parser.py -v
```

## Compiled-Module Guard

Tests of the compiled engines are skipped when the extensions are not built. Set `TRIPLETS_REQUIRE_COMPILED=1` to get a
failure instead: `tests/test_compiled_modules.py` then checks that `triplets.parser.cython_pugixml_arrow`,
`triplets.parser.cython_serd_arrow` and `triplets.export.cimxml_cython_pugixml` can be imported. The CI sets it for the wheels and for the `pytest-compiled` job.

```shell
TRIPLETS_REQUIRE_COMPILED=1 pytest tests/test_compiled_modules.py -v
```

## Benchmarks

The benchmarks have the marker `performance`. A normal run leaves them out. All of them take about 35 minutes:

```shell
pytest -m performance
```

They need the RealGrid file (`git lfs pull`):

```shell
# only the parser
pytest tests/test_benchmarks_realgrid.py -m performance -k "parse" -v

# save the results
pytest tests/test_benchmarks_realgrid.py -m performance \
  --benchmark-json=tests/performance_results/parsers_performance.json -k "parse"
```

## Local flow

Run the tests in the uv environment. Use pixi only to build the compiled extensions:

```shell
uv sync --all-extras
uv run pytest -n auto -q

# the compiled extensions
pixi run build-cython-pugixml-arrow
pixi run -e qlever build-qlever       # compile qlever first, see Building
```

After that, `uv run pytest` tests the compiled engines too.

## CI Workflows

### `tests.yml` — unit tests

Runs for every pull request, for every push to `main`, and when you start it by hand. All jobs run the whole test suite on
Linux with all the test data:

| Job | Python | Engines |
|---|---|---|
| `pytest` | 3.11, 3.13, 3.14 | without the compiled engines. 3.11 with the oldest pandas that `pyproject.toml` allows, the others with the newest |
| `pytest-compiled` | 3.13 | with the compiled parsers and CIM XML export |

The qlever engine is not tested in the CI.

### `build-wheels.yml` — wheels + publish

| Trigger | What happens |
|---------|-------------|
| **GitHub release** (pre-release or final) | builds the sdist and the wheels, uploads them to PyPI |
| **Pull request** that changes the build files, the Cython or C++ code, or a test that the wheel job runs | builds only |
| **By hand** (any branch) | builds only |

The upload needs no token. PyPI trusts the workflow: its [publishing settings](https://pypi.org/manage/project/triplets/settings/publishing/)
name the repository `Haigutus/triplets`, the workflow `build-wheels.yml` and the environment `pypi`.

Each wheel is tested during the build. A wheel without its compiled extensions fails.

The platforms and Python versions are in [Building](building.md#ci-build-overview).

## Publishing a Release

1. In `CHANGELOG.md`, give the `[Unreleased]` entries the heading of the new version, and merge that to `main`.
2. Tag the merge commit. The tag is the version number, without a `v`:
   ```shell
   git tag 0.3.0rc1      # pre-release
   git push origin 0.3.0rc1
   ```
3. Create a GitHub release from the tag. Mark an `a`, `b` or `rc` version as a pre-release.
4. `build-wheels.yml` builds the packages and uploads them to PyPI.

Install:

```shell
pip install triplets             # the latest final version
pip install --pre triplets       # the latest version, also a pre-release
pip install triplets==0.3.0rc1   # this version
```

### Verifying the Cython Engine in a Wheel

Check that the installed wheel has the compiled parser:

```python
import triplets

engine_name, _ = triplets.parser.get_engine("auto")
print(engine_name)  # "cython_pugixml_arrow" when it has it and pyarrow is installed
```

## Warnings policy

The tests must not print warnings:

- An unclosed file gives a `ResourceWarning`. Close the file.
- A test of a deprecated function catches its warning with `pytest.warns` or `pytest.mark.filterwarnings`.
- `filterwarnings` in `pyproject.toml` hides two deprecation warnings that rdflib gives for its own code.
