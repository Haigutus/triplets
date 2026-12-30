"""Build script for the compiled extensions.

Usage (local dev):
    python setup_cython_parser.py build_ext --inplace

Also invoked by cibuildwheel for cross-platform wheel builds.
"""

from setuptools import setup, Extension
from Cython.Build import cythonize
from glob import glob
import os
import sys
import pyarrow
import numpy

PUGIXML_SRC = os.path.join("vendor", "pugixml", "src")
SERD_SRC = os.path.join("vendor", "serd", "src")

if not (os.path.exists(os.path.join(PUGIXML_SRC, "pugixml.cpp")) and os.path.exists(os.path.join(SERD_SRC, "reader.c"))):
    raise RuntimeError(
        f"pugixml or serd source not found at {PUGIXML_SRC} and {SERD_SRC}. "
        "Run: git submodule update --init vendor/pugixml vendor/serd"
    )

pa_include = pyarrow.get_include()
pa_lib_dirs = pyarrow.get_library_dirs()
try:
    np_include = numpy.get_include()
except Exception:
    np_include = None

# Platform-specific compiler flags + libraries (must match setup.py exactly)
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

TRIPLETS_ARROW_INCLUDE = os.path.abspath(os.path.join("triplets", "_arrow"))
include_dirs = [PUGIXML_SRC, pa_include, TRIPLETS_ARROW_INCLUDE] + ([np_include] if np_include else [])

# Parser extension
parser_ext = Extension(
    "triplets.parser.cython_pugixml_arrow",
    sources=["triplets/parser/cython_pugixml_arrow.pyx"],
    # pugixml in the header, so the compiler can inline its calls: the parser makes several per row
    define_macros=[("PUGIXML_HEADER_ONLY", "1")],
    depends=[os.path.join(PUGIXML_SRC, "pugixml.cpp")],
    include_dirs=include_dirs,
    library_dirs=pa_lib_dirs,
    libraries=libraries,
    language="c++",
    extra_compile_args=extra_compile_args,
    extra_link_args=extra_link_args,
    runtime_library_dirs=runtime_library_dirs,
)

extensions = [parser_ext]

# CIM XML export extension (if .pyx exists)
cimxml_pyx = "triplets/export/cimxml_cython_pugixml.pyx"
if os.path.exists(cimxml_pyx):
    export_ext = Extension(
        "triplets.export.cimxml_cython_pugixml",
        sources=[
            cimxml_pyx,
            os.path.join(PUGIXML_SRC, "pugixml.cpp"),
        ],
        include_dirs=include_dirs,
        library_dirs=pa_lib_dirs,
        libraries=libraries,
        language="c++",
        extra_compile_args=extra_compile_args,
        extra_link_args=extra_link_args,
        runtime_library_dirs=runtime_library_dirs,
        depends=[os.path.join(TRIPLETS_ARROW_INCLUDE, "string_column.h")],
    )
    extensions.append(export_ext)

# Turtle: serd is C, so this extension is too, and it has none of the C++ and Arrow flags
extensions.append(Extension(
    "triplets.parser.cython_serd_arrow",
    sources=["triplets/parser/cython_serd_arrow.pyx",
             *sorted(set(glob(os.path.join(SERD_SRC, "*.c"))) - {os.path.join(SERD_SRC, "serdi.c")})],   # serdi: its command line
    include_dirs=[os.path.join("vendor", "serd", "include")],
    define_macros=[("SERD_STATIC", "1")],
    libraries=[] if sys.platform == "win32" else ["m"],
    extra_compile_args=["/O2"] if sys.platform == "win32" else ["-O3"],
))

setup(
    name="triplets-cython-extensions",
    packages=[],
    ext_modules=cythonize(
        extensions,
        compiler_directives={
            "language_level": "3",
            "boundscheck": False,
            "wraparound": False,
        },
    ),
)
