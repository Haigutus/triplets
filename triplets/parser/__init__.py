"""CIM/RDF parser package.

Turtle, TriG, N-Triples and N-Quads files are read with serd (``triplets.parser.turtle``).
Provides pluggable engines for parsing CIM RDF/XML to DataFrames or Arrow tables:
- python_lxml_pandas  (pure Python + lxml → pandas.DataFrame, always available)
- python_lxml_arrow   (pure Python + lxml → Arrow RecordBatch, needs pyarrow)
- cython_pugixml_arrow (Cython + pugixml C++ → Arrow RecordBatch, needs build + pyarrow)

"auto" (the default) takes the first available of cython_pugixml_arrow, python_lxml_arrow,
python_lxml_pandas.

Usage:
    from triplets.parser import parse, read_rdf
    df = parse(["file.xml", "data.zip"], engine="python_lxml_pandas")
    df = parse(path, engine="auto")  # best available
    table = parse(path, return_type="arrow")
"""

from __future__ import annotations

import os
import inspect
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Union, List, Any, Optional, Sequence

from .._header import GRAPH_KEYS
from .._registry import EngineRegistry

logger = logging.getLogger(__name__)

# Auto preference: first importable.
from .._abi import check_pyarrow as _check_pyarrow

_REGISTRY = EngineRegistry(
    "parser_cimxml", __package__,
    modules={
        "cython_pugixml_arrow": ".cython_pugixml_arrow",  # compiled extension, fastest
        "python_lxml_arrow": ".python_lxml_arrow",        # needs pyarrow
        "python_lxml_pandas": ".python_lxml_pandas",      # pure python, always available
    },
    aliases={
        "native": "python_lxml_pandas",
        "pugixml": "cython_pugixml_arrow",
        "performance": "cython_pugixml_arrow",
    },
    hints={"cython_pugixml_arrow": "Build with: pixi run build-cython-pugixml-arrow "
                                   "(or python setup_cython_parser.py build_ext --inplace)."},
    requires={"cython_pugixml_arrow": ("pyarrow",), "python_lxml_arrow": ("pyarrow",)},
    guards={"cython_pugixml_arrow": _check_pyarrow},  # ABI check before the compiled import
)

# Engines whose load_rdf_to_dataframe returns Arrow RecordBatches
_ARROW_ENGINES = {"python_lxml_arrow", "cython_pugixml_arrow"}


def register_engine(name: str, module_or_factory: Any) -> None:
    """Register a custom parser engine."""
    _REGISTRY.register(name, module_or_factory)


def get_engine(name: str = "auto"):
    """Resolve parser engine name (with aliases) and return (name, module)."""
    return _REGISTRY.get(name)


# Re-exports (rdf_parser.py compat layer, public parser surface)
from .utils import RDF_SUFFIXES, STATEMENT_SYNTAXES, find_all_xml, has_suffix, iter_all_xml  # noqa: F401
from ..iri import TRIPLETS_NS, local_id  # noqa: F401 — local_id re-exported

from .nquads import read_nquads  # noqa: F401
from .turtle import load_rdf_to_dataframe as _load_statements, with_empty_context


def _has_statements(path_or_fileobject):
    """Whether a file found by ``iter_all_xml`` is Turtle, TriG, N-Triples or N-Quads."""
    return has_suffix(str(getattr(path_or_fileobject, "name", path_or_fileobject)), tuple(STATEMENT_SYNTAXES))


def parse(
    list_of_paths_to_zip_globalzip_xml: Union[str, List, Any],
    max_workers: Optional[int] = None,
    engine: str = "auto",
    return_type: str = "pandas",
    categorical_columns: Optional[Sequence[str]] = ("INSTANCE_ID", "KEY"),
    local_resources: bool = True,
    string_type: str = "auto",
    default_base: str = TRIPLETS_NS,
    graph_keys: Sequence[str] = GRAPH_KEYS,
    context: bool = False,
) -> Any:
    """Main entry: parse RDF files (or zips) — CIM RDF/XML with the chosen engine, Turtle, TriG, N-Triples and N-Quads
    with serd.

    Parameters
    ----------
    list_of_paths_to_zip_globalzip_xml : str, path, file object, or a list of them
        ``.xml`` / ``.rdf`` / ``.owl`` (RDF/XML), ``.ttl``, ``.trig``, ``.nt`` and ``.nq`` files, and ``.zip``
        files, whose members are read too (also a zip in a zip). A file object needs a ``.name`` with the extension. A missing or other
        file is skipped with a warning.
    max_workers : int, optional
        Number of threads that parse the files. None = one file after the other. It helps with the
        cython_pugixml_arrow engine, the lxml engines make the rows in Python. Each thread has a
        whole XML file in memory.
    engine : str, default "auto"
        Parser engine for RDF/XML. "auto" picks best available.
        Options: "python_lxml_pandas", "python_lxml_arrow", "cython_pugixml_arrow".
    return_type : str, default "pandas"
        Output format: "pandas", "arrow", or "polars".
    categorical_columns : tuple or None, default ("INSTANCE_ID", "KEY")
        Columns to dictionary-encode for memory savings. Pass None to disable.
    local_resources : bool, default True
        Resource (``rdf:resource`` / ``rdf:nodeID``) values in local form,
        ``triplets.iri.local_value``: the ID prefix stripped and http(s) IRIs cut to their
        ``#fragment`` (CIM instance data convention; a namespace IRI ending in ``#`` stays whole) — enumerations are stored as
        ``ControlAreaTypeKind.Interchange``; filters against the full CIM URI will not match.
        False is the absolute form: IDs and resource references are resolved against the
        document's declared absolute ``xml:base`` at parse time, ``triplets.iri.resolve_iri``
        (``rdf:ID="X"`` → ``base#X``; e.g. RDFS schema parsing); only the python engines
        support this: name one, because "auto" takes cython_pugixml_arrow when it is built.
    string_type : str, default "auto"
        Arrow layout of the string columns that are not in *categorical_columns* (arrow/polars output,
        and pandas via ArrowDtype): "utf8" (32-bit offsets), "large_utf8"
        (64-bit), or "string_view" (polars' native layout, adopted zero-copy;
        needs pyarrow >= 16). "auto" picks the layout the return_type adopts
        zero-copy: string_view for polars, utf8 otherwise. Dictionary-encoded
        columns are unaffected (consumers use the indices). Ignored by the
        pandas engine (python_lxml_pandas).
    default_base : str, default "http://triplets#"
        Base for ``local_resources=False`` when the document declares no absolute ``xml:base``
        (the file location is never used as a base).
    graph_keys : list or tuple of str, default GRAPH_KEYS
        KEYs whose value is a graph, not a text: the objects inside the property are read as an instance with its own
        INSTANCE_ID, and the VALUE is the ID of the ``Statements`` object of this instance. The default has the KEYs of CIM
        difference models. Add your own with ``graph_keys=[*GRAPH_KEYS, "myGraph"]``. In TriG and N-Quads every named
        graph is an instance, whatever refers to it.
    context : bool, default False
        Add the column CONTEXT, what the text of a VALUE does not tell: a struct of ``rdf_value_kind`` (iri, blank or
        literal), ``rdf_datatype`` and ``rdf_language``. Null for the rows that the parser adds, and for RDF/XML files.

    Returns
    -------
    pandas.DataFrame, pyarrow.Table or polars.DataFrame
        Triplets of all files with columns ID, KEY, VALUE, INSTANCE_ID (one INSTANCE_ID per
        file, or per named graph, see *graph_keys*), and CONTEXT on request; empty when no file is found.

    Raises
    ------
    ValueError
        ``local_resources=False`` with the cython_pugixml_arrow engine. A Turtle, TriG, N-Triples or N-Quads file that
        is wrong, with line and column.
    ImportError
        A Turtle, TriG, N-Triples or N-Quads file without the compiled extension or pyarrow.
    """
    engine_name, engine_mod = get_engine(engine)
    graph_keys = tuple(graph_keys)
    is_arrow_engine = engine_name in _ARROW_ENGINES
    string_type = _resolve_string_type(string_type, return_type)

    parse_one = getattr(engine_mod, "load_rdf_to_dataframe", None)
    if parse_one is None:
        raise RuntimeError(f"Engine {engine_name} missing load_rdf_to_dataframe entrypoint")
    # Engines that build the requested layout natively take string_type; the
    # rest are cast once at finalize (one pass over the combined table).
    native_string_type = "string_type" in inspect.signature(parse_one).parameters

    # Normalize input to list for find_all_xml
    if (isinstance(list_of_paths_to_zip_globalzip_xml, (str, bytes, os.PathLike))
            or hasattr(list_of_paths_to_zip_globalzip_xml, "read")):
        items = [list_of_paths_to_zip_globalzip_xml]
    else:
        items = list(list_of_paths_to_zip_globalzip_xml) if list_of_paths_to_zip_globalzip_xml else []

    rdf_files = find_all_xml(items, RDF_SUFFIXES)

    if not rdf_files:
        return _empty(return_type, categorical_columns, string_type, context)
    if context and not all(map(_has_statements, rdf_files)):
        logger.warning("The column CONTEXT is empty for the RDF/XML files")

    def _one(f: Any):
        if _has_statements(f):
            batch = _load_statements(f, local_resources, default_base, context)
            return batch if is_arrow_engine else _plain_strings(batch).to_pandas()
        one_kwargs = {"string_type": string_type} if native_string_type else {}
        rows = parse_one(f, **one_kwargs, **_rdfxml_options(engine_name, graph_keys, local_resources, default_base))
        return with_empty_context(rows) if context else rows

    if max_workers and len(rdf_files) > 1:
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            results = list(ex.map(_one, rdf_files))
    else:
        results = [_one(f) for f in rdf_files]

    if not results:
        # Fallback empty after file list processing (should be rare; engines return DataFrames/Batches)
        return _empty(return_type, categorical_columns, string_type, context)

    if is_arrow_engine:
        return _finalize_arrow(results, return_type, categorical_columns, string_type)
    else:
        return _finalize_pandas(results, return_type, categorical_columns)


def parse_batches(
    list_of_paths_to_zip_globalzip_xml: Union[str, List, Any],
    engine: str = "auto",
    local_resources: bool = True,
    max_workers: Optional[int] = None,
    default_base: str = TRIPLETS_NS,
    graph_keys: Sequence[str] = GRAPH_KEYS,
) -> Any:
    """Parse RDF files lazily into a ``pyarrow.RecordBatchReader``.

    One RecordBatch per file, produced as the reader is consumed — the
    dataset is never materialized in Python (out-of-core ingest, e.g. the
    duckdb ``read_rdf``). Fixed all-utf8 schema [ID, KEY, VALUE, INSTANCE_ID]:
    no dictionary encoding and no string_type layout, because per-file
    dictionaries would differ batch to batch and database consumers re-encode
    internally anyway.

    ``max_workers`` parses up to that many files ahead on a thread pool — a
    bounded, in-order prefetch: multi-file ingest parallelizes while memory
    stays bounded by max_workers+1 batches (None = fully sequential, one
    batch alive at a time). Batch order always follows file order.

    The other parameters are those of :func:`parse`.

    Requires an arrow parser engine ("auto" resolves one whenever pyarrow is
    installed); raises ValueError otherwise — no silent pandas fallback.
    """
    import pyarrow as pa

    engine_name, engine_mod = get_engine(engine)
    graph_keys = tuple(graph_keys)
    if engine_name not in _ARROW_ENGINES:
        raise ValueError(f"parse_batches requires an arrow parser engine, got {engine_name!r}. "
                         f"Install with: pip install triplets[arrow].")
    parse_one = engine_mod.load_rdf_to_dataframe
    schema = pa.schema([(c, pa.string()) for c in ("ID", "KEY", "VALUE", "INSTANCE_ID")])

    def one(rdf_file):
        batch = (_load_statements(rdf_file, local_resources, default_base) if _has_statements(rdf_file)
                 else parse_one(rdf_file, **_rdfxml_options(engine_name, graph_keys, local_resources, default_base)))
        return batch if batch.schema == schema else batch.cast(schema)

    def batches():
        rdf_files = iter_all_xml(list_of_paths_to_zip_globalzip_xml, RDF_SUFFIXES)
        if not max_workers:
            for rdf_file in rdf_files:
                yield one(rdf_file)
            return
        from collections import deque
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            window = deque()
            for rdf_file in rdf_files:
                window.append(pool.submit(one, rdf_file))
                if len(window) > max_workers:
                    yield window.popleft().result()
            while window:
                yield window.popleft().result()

    return pa.RecordBatchReader.from_batches(schema, batches())


_STRING_TYPES = ("utf8", "large_utf8", "string_view")


def _string_view_available():
    import pyarrow as pa
    return hasattr(pa, "string_view")


def _resolve_string_type(string_type, return_type):
    """"auto" = the layout the return_type adopts zero-copy: string_view for
    polars (its native layout), utf8 otherwise (the stable default contract)."""
    if string_type == "auto":
        return "string_view" if return_type == "polars" and _string_view_available() else "utf8"
    if string_type not in _STRING_TYPES:
        raise ValueError(f"Unknown string_type: {string_type!r}. "
                         f"Known: auto, {', '.join(_STRING_TYPES)}")
    if string_type == "string_view" and not _string_view_available():
        raise ValueError('string_type="string_view" requires pyarrow >= 16')
    return string_type


def _string_target(string_type):
    import pyarrow as pa
    return {"utf8": pa.string(), "large_utf8": pa.large_string(),
            "string_view": pa.string_view()}[string_type]


def _empty(return_type, categorical_columns=(), string_type="utf8", context=False):
    """Empty result with the standard triplet columns, matching the non-empty schema.

    Arrow/polars empties carry the same string / dictionary-encoded columns as a
    non-empty parse, so they concatenate cleanly with real results.
    """
    if return_type == "pandas":
        import pandas as pd
        return pd.DataFrame(columns=["ID", "KEY", "VALUE", "INSTANCE_ID", *(["CONTEXT"] if context else [])])
    import pyarrow as pa
    cats = set(categorical_columns or ())
    target = _string_target(string_type)
    schema = pa.schema([(c, pa.dictionary(pa.int32(), pa.string()) if c in cats else target)
                        for c in ("ID", "KEY", "VALUE", "INSTANCE_ID")])
    table = with_empty_context(schema.empty_table()) if context else schema.empty_table()
    if return_type == "polars":
        import polars as pl
        return pl.from_arrow(table)
    return table


def _rdfxml_options(engine_name, graph_keys, local_resources, default_base):
    """What an RDF/XML engine gets besides the file: only what is not its default."""
    if not local_resources and engine_name == "cython_pugixml_arrow":
        raise ValueError("local_resources=False is not supported by the cython_pugixml_arrow engine, "
                         "use engine='python_lxml_pandas' or 'python_lxml_arrow'")
    return ({} if graph_keys == GRAPH_KEYS else {"graph_keys": graph_keys}) | (
        {} if local_resources else {"local_resources": False, "default_base": default_base})


def _plain_strings(batch):
    """An Arrow *batch* with its texts as utf8, not as large_string or dictionary."""
    import pyarrow as pa
    return batch.cast(pa.schema([field if field.name == "CONTEXT" else pa.field(field.name, pa.string()) for field in batch.schema]))


def _finalize_arrow(batches, return_type, categorical_columns, string_type="utf8"):
    """Combine Arrow RecordBatches, dictionary-encode, and convert to return_type."""
    import pyarrow as pa

    if any(batch.schema != batches[0].schema for batch in batches):    # RDF/XML and Turtle files: plain strings in common
        batches = [_plain_strings(batch) for batch in batches]
    table = pa.Table.from_batches(batches)

    # Dictionary-encode repetitive columns
    if categorical_columns:
        for col_name in categorical_columns:
            if col_name in table.column_names:
                try:
                    texts = table[col_name]
                    dict_arr = pa.compute.dictionary_encode(texts.cast(pa.string()) if texts.type == pa.large_string() else texts)
                    table = table.set_column(table.schema.get_field_index(col_name), col_name, dict_arr)
                except Exception as e:
                    logger.debug("Could not dictionary-encode %s: %s", col_name, e)

    # Cast string columns to the requested layout (no-op when the engine
    # already built it natively; one pass for engines that emit utf8 only),
    # and a dictionary the engine built itself when the caller did not ask for it
    target = _string_target(string_type)
    string_family = {pa.string(), pa.large_string()} | ({pa.string_view()} if _string_view_available() else set())
    for col_name in table.column_names:
        field_type = table.schema.field(col_name).type
        if pa.types.is_dictionary(field_type) and col_name not in (categorical_columns or ()):
            field_type = field_type.value_type
            table = table.set_column(table.schema.get_field_index(col_name), col_name, table[col_name].cast(field_type))
        if field_type in string_family and field_type != target:
            index = table.schema.get_field_index(col_name)
            table = table.set_column(index, col_name, table[col_name].cast(target))

    if return_type == "pandas":
        import pandas as pd
        try:
            return table.to_pandas(types_mapper=pd.ArrowDtype)  # zero-copy, Arrow-backed dtypes
        except Exception:
            return table.to_pandas()
    if return_type == "arrow":
        return table
    if return_type == "polars":
        import polars as pl
        return pl.from_arrow(table)
    raise ValueError(f"Unknown return_type: {return_type}")


def _finalize_pandas(dataframes, return_type, categorical_columns):
    """Combine pandas DataFrames, optionally apply Categorical, and convert to return_type."""
    import pandas as pd

    if len(dataframes) == 1:
        df = dataframes[0]
    else:
        df = pd.concat(dataframes, ignore_index=True)

    # Apply Categorical for memory savings (pandas equivalent of Arrow dictionary encoding)
    if categorical_columns:
        for col_name in categorical_columns:
            if col_name in df.columns:
                try:
                    df[col_name] = df[col_name].astype("category")
                except Exception as e:
                    logger.debug("Could not categorize %s: %s", col_name, e)

    if return_type == "pandas":
        return df
    if return_type == "arrow":
        import pyarrow as pa
        return pa.Table.from_pandas(df, preserve_index=False)
    if return_type == "polars":
        import polars as pl
        return pl.from_pandas(df)
    raise ValueError(f"Unknown return_type: {return_type}")


def read_rdf(*args: Any, **kwargs: Any) -> Any:
    """Alias for parse (for pandas.read_rdf registration)."""
    return parse(*args, **kwargs)
