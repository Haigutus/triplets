"""Turtle, TriG, N-Triples and N-Quads.

``load_rdf_to_dataframe`` reads a data file, as the RDF/XML engines do. ``read_statements`` reads the shapes for the SHACL
compile, as a triplets table that keeps every part of a statement: one row for each triple of the file,
in the columns ID, KEY, VALUE, INSTANCE_ID, CONTEXT:

- ID, KEY and VALUE are texts: an IRI in full, a blank node as ``_:label``, a literal without its quotes. No two files share
  the label of a blank node.
- CONTEXT is a struct with what the text of a VALUE does not tell, the CONTEXT_FIELDS: ``rdf_value_kind`` (iri, blank or
  literal), ``rdf_datatype`` (its IRI) and ``rdf_language``. An Arrow struct from cython_serd_arrow, a dict from python_rdflib.
"""
from __future__ import annotations

import logging
import os
import time
import uuid

from .._engine_detect import flavor
from .._header import GRAPH_KEYS, GRAPH_TYPE
from .._registry import EngineRegistry, require
from .._timing import log_duration
from ..iri import CLASS, TRIPLETS_NS, TYPE_KEY, decode_iri, local_id
from .nquads import terms_to_triplets
from .utils import STATEMENT_SYNTAXES, metadata_rows

logger = logging.getLogger(__name__)

CONTEXT_FIELDS = ["rdf_value_kind", "rdf_datatype", "rdf_language"]

_REGISTRY = EngineRegistry(
    "parser_turtle", __package__,
    modules={
        "cython_serd_arrow": ".cython_serd_arrow",  # compiled extension, fastest
        "python_rdflib": ".python_rdflib",          # also reads RDF/XML and JSON-LD
    },
    hints={"cython_serd_arrow": "Build with: pixi run build-cython-pugixml-arrow "
                                "(or python setup_cython_parser.py build_ext --inplace).",
           "python_rdflib": "Install with: pip install triplets[validation]."},
    requires={"cython_serd_arrow": ("pyarrow",), "python_rdflib": ("rdflib",)},
)


def read_statements(content, syntax, base, blank_prefix, engine="auto"):
    """The *content* (bytes) of a file as the table above, a pandas.DataFrame, and its prefixes, {prefix: namespace}.

    *syntax*: "turtle" or "nt"; "xml" and "json-ld" are read with rdflib. *base*: the IRI that relative IRIs start from.
    *blank_prefix*: the first part of the labels of the blank nodes, one for each file.

    ValueError, with line and column, when the file is wrong (cython_serd_arrow; rdflib has its own exceptions)."""
    name, module = _REGISTRY.get(engine if syntax in ("turtle", "nt") else "python_rdflib")
    table, prefixes = module.read_statements(content, syntax, base, blank_prefix)
    if name == "cython_serd_arrow":
        import pandas
        table = table.to_pandas(types_mapper=pandas.ArrowDtype)
    return table, prefixes


def load_rdf_to_dataframe(path_or_fileobject, local_resources=True, default_base=TRIPLETS_NS, graph_keys=GRAPH_KEYS,
                          context=False):
    """One Turtle, TriG, N-Triples or N-Quads file (the end of its name says which) as a pyarrow.RecordBatch, with the
    names of ``triplets.iri`` as from RDF/XML. serd reads it: it needs the compiled extension.

    Each graph with statements is an instance with a new INSTANCE_ID and its own ``Distribution`` and ``NamespaceMap``
    object. The name of a named graph is the ID of an object in it, with the Type:

    - ``Statements`` when an object refers to the graph with a KEY in *graph_keys*, as in a CIM difference model
    - the Type that the graph states for this ID, such as ``FullModel`` when the graph has the name of its header
    - else ``Graph``

    *local_resources*, *default_base*, *context*: as in ``triplets.parser.parse``."""
    import pandas

    pyarrow = require("pyarrow", "arrow")
    _, reader = _REGISTRY.get("cython_serd_arrow")
    start_time = time.perf_counter()

    # Name and content of the file
    if isinstance(path_or_fileobject, (str, os.PathLike)):
        file_name, container = os.fspath(path_or_fileobject), None
        with open(file_name, "rb") as file:
            content = file.read()
    else:
        file_name, container = str(getattr(path_or_fileobject, "name", "")), getattr(path_or_fileobject, "container", None)
        if getattr(path_or_fileobject, "seekable", lambda: False)():      # a stream is read as it is
            path_or_fileobject.seek(0)
        content = path_or_fileobject.read()

    # Statements with full IRIs. For short names a relative IRI stays as written, as in RDF/XML
    base = None if local_resources else default_base
    try:
        batch, prefixes, last_base, graphs = reader.read_file(
            content if isinstance(content, bytes) else content.encode(),
            STATEMENT_SYNTAXES[os.path.splitext(file_name)[1].lower()], base, f"{uuid.uuid4()}-")
    except ValueError as error:
        raise ValueError(f"{file_name}: {error}") from error
    start_time = log_duration(logger, f"[{file_name}] serd parse", start_time)

    # ID, KEY and VALUE by the rules of triplets.iri
    text = pandas.ArrowDtype(pyarrow.large_string())
    frame = pandas.DataFrame({"ID": pandas.Series(batch["ID"], dtype=text),
                              "KEY": pandas.Series(batch["KEY"].dictionary_decode(), dtype=text),
                              "VALUE": pandas.Series(batch["VALUE"], dtype=text)})
    is_literal = pandas.Series(batch["CONTEXT"].field("rdf_value_kind").indices.to_numpy() == reader.VALUE_KINDS.index("literal"))
    graph_IDs = {INSTANCE_ID: name.removeprefix("_:") for INSTANCE_ID, name in graphs.items() if name}
    if local_resources:
        terms_to_triplets(frame, is_literal=is_literal, graph_names=graph_IDs.values())
        graph_IDs = {INSTANCE_ID: local_id(decode_iri(name)) for INSTANCE_ID, name in graph_IDs.items()}
    else:
        _shorten_names(frame, is_literal)
    frame["INSTANCE_ID"] = pandas.Series(batch["INSTANCE_ID"], dtype=pandas.ArrowDtype(batch["INSTANCE_ID"].type))

    # The rows that the parser adds to each graph
    declared_base = last_base if last_base != base else None
    graph_types = _graph_types(frame, graph_IDs, graph_keys)
    rows = []
    for INSTANCE_ID in graphs:
        rows += [(*row, INSTANCE_ID) for row in metadata_rows(prefixes, declared_base, file_name, container)]
        if INSTANCE_ID in graph_types:
            rows.append((graph_IDs[INSTANCE_ID], TYPE_KEY, graph_types[INSTANCE_ID], INSTANCE_ID))

    # One table. What repeats is a dictionary
    IDs, KEYs, VALUEs, INSTANCE_IDs = (pyarrow.array(column, pyarrow.large_string()) for column in zip(*rows))
    added = pyarrow.table({"ID": IDs, "KEY": KEYs, "VALUE": VALUEs,
                           "INSTANCE_ID": INSTANCE_IDs.cast(pyarrow.string()).dictionary_encode()})
    statements = pyarrow.Table.from_pandas(frame, preserve_index=False).replace_schema_metadata(None)
    if context:
        statements = statements.append_column("CONTEXT", batch["CONTEXT"])
    table = pyarrow.concat_tables([added, statements], promote_options="default")       # the added rows have no CONTEXT
    table = table.set_column(1, "KEY", table["KEY"].cast(pyarrow.string()).dictionary_encode())
    result = table.combine_chunks().to_batches()[0]
    log_duration(logger, f"[{file_name}] Extraction", start_time)
    return result


def with_empty_context(rows):
    """*rows* (pandas or pyarrow) with an empty column CONTEXT, for a file that was read without one."""
    if flavor(rows) == "pandas":
        return rows.assign(CONTEXT=None)
    import pyarrow
    texts = pyarrow.dictionary(pyarrow.int32(), pyarrow.large_string())
    kind = pyarrow.dictionary(pyarrow.int8(), pyarrow.string())
    return rows.append_column("CONTEXT", pyarrow.nulls(rows.num_rows, pyarrow.struct([*zip(CONTEXT_FIELDS, (kind, texts, texts))])))


def _graph_types(frame, graph_IDs, graph_keys):
    """{INSTANCE_ID: Type} of the objects to add for the named graphs of a file, *graph_IDs* is {INSTANCE_ID: ID}. A graph
    that a KEY in *graph_keys* refers to needs the Type ``Statements``, another one any Type. None where the graph states it."""
    if not graph_IDs:
        return {}
    referred = set(frame.loc[frame["KEY"].isin(graph_keys), "VALUE"])
    typed = frame[(frame["KEY"] == TYPE_KEY) & frame["ID"].isin([*graph_IDs.values()])]
    stated = {}
    for INSTANCE_ID, ID, VALUE in zip(typed["INSTANCE_ID"], typed["ID"], typed["VALUE"]):
        stated.setdefault((INSTANCE_ID, ID), set()).add(VALUE)
    graph_types = {}
    for INSTANCE_ID, ID in graph_IDs.items():
        types = stated.get((INSTANCE_ID, ID), set())
        if ID in referred and GRAPH_TYPE not in types:
            graph_types[INSTANCE_ID] = GRAPH_TYPE
        elif not types:
            graph_types[INSTANCE_ID] = "Graph"
    return graph_types


def _shorten_names(frame, is_literal):
    """The columns of *frame* with ``local_resources=False``: an ID and a reference stay full IRIs, a KEY and the VALUE of
    ``Type`` are names. Converted in place."""
    from ..iri import iri_pandas

    frame["ID"] = frame["ID"].str.removeprefix("_:")
    frame["KEY"] = iri_pandas.by_distinct(frame["KEY"], iri_pandas.local_key)
    is_class = (frame["KEY"] == TYPE_KEY) & ~is_literal
    classes = iri_pandas.by_distinct(frame["VALUE"].where(is_class), lambda names: iri_pandas.local_value(names, CLASS))
    frame["VALUE"] = frame["VALUE"].where(is_literal, frame["VALUE"].str.removeprefix("_:")).where(~is_class, classes)
