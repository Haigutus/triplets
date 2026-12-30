# Building

<!-- For contributors: edit this file. docs/source/guides/building.md includes it in the published docs. -->

## Local Development Build

The compiled extensions are the CIM XML parser and export, made with [pugixml](https://github.com/zeux/pugixml), and the
Turtle reader, made with [serd](https://github.com/drobilla/serd). Fetch the sources first:

```shell
git submodule update --init vendor/pugixml vendor/serd
```

Then build the extensions. They use the Python and the pyarrow of the uv environment, so create it first. Build again
after you change the pyarrow version.

```shell
uv sync --all-extras

# Option 1: pixi, which brings its own C++ compiler
pixi run build-cython-pugixml-arrow

# Option 2: with the C++ compiler of your system
uv run --with Cython --with setuptools python setup_cython_parser.py build_ext --inplace
```

Use pixi only to build. The tests run in the uv environment, see [Testing](testing.md).

Check the result:
```python
import triplets
engine_name, _ = triplets.parser.get_engine("auto")
print(engine_name)  # "cython_pugixml_arrow" if built
print(triplets.engines()["parser_turtle"]["engine"])  # "cython_serd_arrow" if built
```

The submodule `vendor/serd` points to the branch `triplets` of the fork [Haigutus/serd](https://github.com/Haigutus/serd):
serd 0.32.10 with [these fixes](https://github.com/Haigutus/serd/compare/drobilla:v0.32.10...triplets).

`LICENSE.third-party` has the licences of pugixml and serd and goes into the wheels. Update it with the submodules.

## Local Wheel Build

Build a wheel:

```shell
python -m build --wheel --outdir dist/
```

On Linux the wheel gets the tag `linux_x86_64`. You can install it on your own computer. PyPI needs a `manylinux` tag, see
the next section.

## Testing Wheel Repair Locally

### Linux (auditwheel)

PyPI accepts only `manylinux_*` tags for Linux. `auditwheel` sets the tag:

```shell
pip install build auditwheel patchelf

# Build the wheel
python -m build --wheel --outdir dist/

# Inspect dependencies
auditwheel show dist/triplets-*.whl

# Set the manylinux tag; leave out the arrow libraries, which come with pyarrow
LD_LIBRARY_PATH=$(python -c 'import pyarrow; print(pyarrow.get_library_dirs()[0])') \
  auditwheel repair -w dist/repaired dist/triplets-*.whl \
  --exclude 'libarrow_python.so*' --exclude 'libarrow.so*'

# Check the result
ls dist/repaired/  # should show manylinux_*_x86_64.whl
```

### macOS (delocate)

Not needed: PyPI accepts the `macosx_*` tags as they are.

### Windows (delvewheel)

PyPI accepts the `win_amd64` tag. `delvewheel` adds the DLLs that the wheel needs, except those of arrow:

```shell
delvewheel repair -w dist/repaired dist/triplets-*.whl \
  --no-dll arrow_python.dll --no-dll arrow.dll
```

This works only on Windows. The CI does it for each release.

## Local cibuildwheel (Full CI Simulation)

Run the same build as the CI on your computer. Linux builds need Docker:

```shell
pip install cibuildwheel

# Build one Python version on Linux (fast test)
CIBW_BUILD="cp313-manylinux_x86_64" \
CIBW_REPAIR_WHEEL_COMMAND_LINUX="LD_LIBRARY_PATH=\$(python -c 'import pyarrow; print(pyarrow.get_library_dirs()[0])') auditwheel repair -w {dest_dir} {wheel} --exclude 'libarrow_python.so*' --exclude 'libarrow.so*'" \
CIBW_TEST_REQUIRES="pytest pyarrow==25.0.1" \
CIBW_TEST_COMMAND='pytest {project}/tests/test_parser.py {project}/tests/test_parser_turtle.py {project}/tests/test_compiled_modules.py -q --tb=short -k "not realgrid"' \
cibuildwheel --platform linux --output-dir dist/
```

It builds the wheel in the manylinux image, sets the tag and tests the installed wheel.

## CI Build Overview

`.github/workflows/build-wheels.yml` builds the wheels with cibuildwheel. [Testing](testing.md) says when it runs.

| Platform | Runner | Repair tool | Arrow libraries |
|----------|--------|-------------|-------------------|
| Linux x86_64 | ubuntu-latest (Docker) | auditwheel | `--exclude 'libarrow*.so*'` |
| Linux aarch64 | ubuntu-24.04-arm (Docker) | auditwheel | `--exclude 'libarrow*.so*'` |
| macOS arm64 | macos-15 | none | – |
| Windows AMD64 | windows-latest | delvewheel | `--no-dll arrow*.dll` |

The wheels are for CPython 3.11 to 3.14. There is no wheel for macOS on Intel: `pip` builds the package from the sdist there.
The arrow libraries are not in the wheel: they come with pyarrow, so the compiled engines need pyarrow installed.

## qlever SPARQL engine (optional, source-only)

The qlever engine (`triplets.sparql._qlever`) is in no wheel. You build it from source. With `pip` alone, install the
`oxigraph` extra instead. The CI does not build or test qlever: run the tests below after each change of it.

The source is the git submodule `vendor/qlever`. It points to a commit of the fork
`https://github.com/Haigutus/qlever.git`, which adds two things that the engine needs: building an index from memory, and
choosing the graphs of a query.

pixi installs the compiler and the C++ libraries. Run `build-qlever` again after you change the pyarrow version:

```bash
git submodule update --init --checkout vendor/qlever   # --checkout is required
uv sync --all-extras
pixi run -e qlever build-qlever-lib                    # compiles qlever: once, takes long
pixi run -e qlever build-qlever                        # builds triplets.sparql._qlever
uv run pytest tests/test_sparql_qlever.py tests/test_sparql_qlever_ingest.py -q
```

The build looks for the qlever source in `$QLEVER_SRC_DIR`, then `vendor/qlever`, then `../qlever`. Without the extension,
SPARQL uses oxigraph or rdflib, see [SPARQL](sparql.md).

## Troubleshooting

### `unsupported platform tag 'linux_*'`
Run `auditwheel repair` on the wheel, see above.

### `FileNotFoundError: Unable to find library: arrow.dll`
Add `--no-dll arrow.dll --no-dll arrow_python.dll` to the `delvewheel` command.

### Other known gotchas (already handled in CI)

| Problem | Solution |
|---|---|
| Windows: encoding error (`cp1252`) from versioneer | set `PYTHONUTF8=1` |
| macOS: delocate does not find the arrow libraries | do not run delocate |
| cibuildwheel: `pyarrow` is not installed when `CIBW_ENVIRONMENT` is read | set `LD_LIBRARY_PATH` in the repair command |

## Shared Arrow accessor header

The three compiled extensions (parser, CIM XML export, qlever) use the header `triplets/_arrow/string_column.h`. The build
does not notice a change in it: after you edit it, build all three again with `build_ext --inplace --force`.
