import os
import sys
from glob import glob
from setuptools import setup, find_packages, Extension
import versioneer

# Build cython_pugixml_arrow extension if Cython + pyarrow are available
# (wheels via cibuildwheel, or local dev with pixi/build env)
ext_modules = []

# Use relative paths (setuptools rejects absolute paths in containers)
PUGIXML_SRC = os.path.join("vendor", "pugixml", "src")
SERD_SRC = os.path.join("vendor", "serd", "src")

if os.path.exists(os.path.join(PUGIXML_SRC, "pugixml.cpp")):
    try:
        from Cython.Build import cythonize
        import pyarrow
        import numpy

        # bake the built-against pyarrow into the wheel — triplets._abi raises
        # a clear error when the runtime pyarrow is older (internal-ABI link)
        with open(os.path.join("triplets", "_build_info.py"), "w") as build_info:
            build_info.write(f'BUILD_PYARROW = "{pyarrow.__version__}"\n')

        pa_include = pyarrow.get_include()
        pa_lib_dirs = pyarrow.get_library_dirs()
        np_include = numpy.get_include()

        if sys.platform == "win32":
            extra_compile_args = ["/O2", "/std:c++20"]
            extra_link_args = []
            runtime_library_dirs = []
            libraries = ["arrow_python", "arrow"]
        else:
            extra_compile_args = ["-O3", "-std=c++20", "-fPIC"]
            extra_link_args = ["-Wl,-rpath," + d for d in pa_lib_dirs]
            runtime_library_dirs = pa_lib_dirs
            libraries = ["arrow_python"]
            if sys.platform.startswith("linux"):
                # GNU ld only. conda toolchains default to --as-needed, which drops
                # libarrow_python from NEEDED (the module references only libarrow
                # symbols, resolved through libarrow_python's own dependencies) and
                # the import then fails with undefined arrow:: symbols. Link it from
                # extra_link_args (after the objects) behind --no-as-needed instead.
                extra_link_args = ["-Wl,--no-as-needed", "-larrow_python"] + extra_link_args
                libraries = []

        # Parser: cython_pugixml_arrow (Arrow → pugixml → triplet DataFrame)
        parser_ext = Extension(
            "triplets.parser.cython_pugixml_arrow",
            sources=["triplets/parser/cython_pugixml_arrow.pyx"],
            # pugixml in the header, so the compiler can inline its calls: the parser makes several per row
            define_macros=[("PUGIXML_HEADER_ONLY", "1")],
            depends=[os.path.join(PUGIXML_SRC, "pugixml.cpp")],
            include_dirs=[PUGIXML_SRC, pa_include, np_include, os.path.join("triplets", "_arrow")],
            library_dirs=pa_lib_dirs,
            libraries=libraries,
            language="c++",
            extra_compile_args=extra_compile_args,
            extra_link_args=extra_link_args,
            runtime_library_dirs=runtime_library_dirs,
        )

        extensions = [parser_ext]

        # Export: cimxml_cython_pugixml (Arrow triplets → pugixml DOM → CIM XML)
        cimxml_pyx = "triplets/export/cimxml_cython_pugixml.pyx"
        if os.path.exists(cimxml_pyx):
            export_ext = Extension(
                "triplets.export.cimxml_cython_pugixml",
                sources=[
                    cimxml_pyx,
                    os.path.join(PUGIXML_SRC, "pugixml.cpp"),
                ],
                include_dirs=[PUGIXML_SRC, pa_include, np_include, os.path.join("triplets", "_arrow")],
                library_dirs=pa_lib_dirs,
                libraries=libraries,
                language="c++",
                extra_compile_args=extra_compile_args,
                extra_link_args=extra_link_args,
                runtime_library_dirs=runtime_library_dirs,
            )
            extensions.append(export_ext)

        # Turtle: cython_serd_arrow (serd → Arrow triplets). serd is C, so this extension is too, and it has none of the
        # C++ and Arrow flags
        if os.path.exists(os.path.join(SERD_SRC, "reader.c")):
            extensions.append(Extension(
                "triplets.parser.cython_serd_arrow",
                sources=["triplets/parser/cython_serd_arrow.pyx",
                         *sorted(set(glob(os.path.join(SERD_SRC, "*.c"))) - {os.path.join(SERD_SRC, "serdi.c")})],   # serdi: its command line
                include_dirs=[os.path.join("vendor", "serd", "include")],
                define_macros=[("SERD_STATIC", "1")],
                libraries=[] if sys.platform == "win32" else ["m"],
                extra_compile_args=["/O2"] if sys.platform == "win32" else ["-O3"],
            ))

        ext_modules = cythonize(
            extensions,
            compiler_directives={
                "language_level": "3",
                "boundscheck": False,
                "wraparound": False,
            },
        )
    except ImportError:
        pass  # Cython/pyarrow not available — build pure-python wheel

setup(
    # Most metadata (name, version dynamic, description, license, authors, dependencies,
    # readme) comes from pyproject.toml. We keep setup.py for:
    # - versioneer cmdclass (for sdist etc)
    # - conditional cython ext_modules (complex platform logic + vendor submodule)
    # - package discovery + export_schema data
    cmdclass=versioneer.get_cmdclass(),
    version=versioneer.get_version().split("+")[0],
    packages=find_packages(),
    package_data={
        'triplets.export_schema': ['*.json'],
        'triplets.cgmes_tools': ['static/*'],
    },
    include_package_data=True,
    ext_modules=ext_modules,
    entry_points={
        'console_scripts': [
            'cim-spreadsheet=triplets.cli.cim_spreadsheet:main',
            'cim-diff=triplets.cli.cim_diff:main',
        ],
    },
)
