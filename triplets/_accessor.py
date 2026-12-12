"""Method registration for pandas / polars DataFrames and DuckDB connections.

Binds each engine's own functions directly onto its class — both on the root
(monkey-patch, backwards compat) and under the `triplets` namespace accessor.
No per-call dispatch: the object a method is called on determines the engine.

Usage:
    import triplets

    data = pandas.read_RDF(["grid.xml"])
    data.triplets.type_tableview("ACLineSegment")
    data.triplets.types_dict()
    data.triplets.export_to_excel(export_to_memory=True)

    data = polars.read_rdf(["grid.xml"])
    data.triplets.type_tableview("ACLineSegment")
"""

import logging
import inspect
import functools

import pandas

from . import tools, export
from .iri import TYPE_KEY, load_rdf_map, subject_prefixes
from .tools import _engine_functions, pandas_engine

logger = logging.getLogger(__name__)

try:
    import polars
except ImportError:
    polars = None

try:
    import duckdb
except ImportError:
    duckdb = None


# Export methods live in export/ — not the engine modules — so they stay listed
# explicitly. The exporters accept any DataFrame flavor (converting internally).
EXPORT_METHODS = [
    "export_to_excel", "export_to_csv", "export_to_cimxml",
    "export_to_nquads", "export_to_networkx", "export_to_arrow",
]

DUCKDB_EXPORT_METHODS = ["export_to_excel", "export_to_csv", "export_to_nquads", "export_to_cimxml"]

_EXPORTS = {name: getattr(export, name) for name in EXPORT_METHODS}


def _is_native(target_class, name):
    """True if *name* is already a non-triplets (native) attribute of target_class."""
    existing = getattr(target_class, name, None)
    return existing is not None and not getattr(existing, "__module__", "").startswith("triplets")


def _accessor_method(function):
    @functools.wraps(function)
    def method(self, *args, **kwargs):
        return function(self._obj, *args, **kwargs)
    return method


def _accessor_class(methods, name, doc=None):
    """An accessor class named ``<Name>Accessor``: each function becomes a method delegating
    function(self._obj, ...), each nested ``Namespace`` a property returning its accessor bound
    to the same object."""
    class Accessor:
        def __init__(self, obj):
            self._obj = obj

    Accessor.__name__ = Accessor.__qualname__ = f"{name.title().replace('.', '')}Accessor"
    Accessor.__doc__ = doc
    for member_name, member in methods.items():
        if isinstance(member, Namespace):
            nested = _accessor_class(member.methods, f"{name}.{member_name}", member.doc)
            setattr(Accessor, member_name, property(lambda self, nested=nested: nested(self._obj), doc=member.doc))
        else:
            setattr(Accessor, member_name, _accessor_method(member))
    return Accessor


class Namespace:
    """A nested accessor namespace mirroring *module*: its public functions (``__all__``) whose
    first parameter is *first* — the accessor's object goes there, so a function added to the
    module is a method too."""

    def __init__(self, module, first):
        self.first = first
        self.doc = f"``{module.__name__}`` functions called on this object."
        self.methods = {name: getattr(module, name) for name in module.__all__
                        if inspect.isfunction(getattr(module, name))
                        and next(iter(inspect.signature(getattr(module, name)).parameters), None) == first}


def _namespace(methods, attach_namespace, name, doc=None):
    """Build the accessor class of *methods* (``Namespace`` members nest) and attach it."""
    attach_namespace(_accessor_class(methods, name, doc))


def _register(target_class, methods, attach_namespace):
    """Bind each callable onto the class root and attach the set as a `triplets` namespace.

    Root: plain functions bind self as their data/connection argument. Names that are
    native attributes are skipped so we never clobber them, but the current
    implementation still supersedes triplets' own legacy patches (e.g. the deprecated
    rdf_parser monkey-patches applied earlier at import time).
    """
    for name, function in methods.items():
        if _is_native(target_class, name):
            logger.debug("skip %s.%s — native attribute present", target_class.__name__, name)
            continue
        setattr(target_class, name, function)

    _namespace(methods, attach_namespace, "triplets", doc="Triplet operations via the `triplets` namespace.")
    logger.debug("Registered %d triplets methods on %s (root + namespace)",
                 len(methods), target_class.__name__)


def _methods(engine_module):
    """Engine functions + first-class aliases + deprecated warning wrappers, all direct."""
    implemented = _engine_functions(engine_module)
    methods = dict(implemented)
    methods |= {alias: implemented[target]
                for alias, target in tools.ALIASES.items() if target in implemented}
    methods |= {old: tools._deprecated_alias(old, new, implemented[new])
                for old, new in tools.DEPRECATED_ALIASES.items() if new in implemented}
    return methods


# ── Engine table ─────────────────────────────────────────────────────────────
_register(pandas.DataFrame, _methods(pandas_engine) | _EXPORTS,
          pandas.api.extensions.register_dataframe_accessor("triplets"))

if polars:
    from .tools import polars_engine

    _register(polars.DataFrame, _methods(polars_engine) | _EXPORTS,
              polars.api.register_dataframe_namespace("triplets"))
else:
    logger.debug("polars not installed, skipping triplets namespace accessor")

if duckdb:
    from .tools import duckdb_engine

    from ._engine_detect import to_arrow as _to_arrow, to_pandas as _to_pandas

    _STREAM_BATCH_ROWS = 1_000_000

    def _stream_sql(cursor, ref, rdf_map):
        """The streamed N-Quads rows. A schema with class subject prefixes adds the
        ``SUBJECT_PREFIX`` of each row's ID and the ``REFERENCE_PREFIX`` of its VALUE, joined by
        duckdb: ``nquads_polars._subject_prefixes`` of the Type rows naming such a class, read
        first — one row per prefixed ID in memory."""
        prefixes = subject_prefixes(load_rdf_map(rdf_map))
        if not prefixes:
            return f"SELECT ID, KEY, VALUE, INSTANCE_ID FROM {ref}"
        from .export.nquads_polars import REFERENCE_PREFIX, SUBJECT_PREFIX, _subject_prefixes
        types = cursor.sql(f"SELECT ID, KEY, VALUE FROM {ref} WHERE KEY = ? AND list_contains(?, VALUE)",
                           params=[TYPE_KEY, list(prefixes)]).pl()
        cursor.register("_triplets_subject_prefixes", _subject_prefixes(types, prefixes).collect())
        return (f"SELECT t.ID, t.KEY, t.VALUE, t.INSTANCE_ID, s.{SUBJECT_PREFIX}, r.{SUBJECT_PREFIX} AS "
                f"{REFERENCE_PREFIX} FROM {ref} t LEFT JOIN _triplets_subject_prefixes s ON t.ID = s.ID "
                f"LEFT JOIN _triplets_subject_prefixes r ON t.VALUE = r.ID")

    def _duckdb_export_fn(name):
        """A connection-first export callable: fetch the triplets table, run the export.

        N-Quads streams through duckdb's record-batch reader (one ~1M-row
        batch in memory at a time — works larger-than-RAM; needs the polars
        engine, so it runs only when the nquads registry resolves to polars —
        an explicit engine="pandas" gets the whole-table path). The other
        formats fetch the table through duckdb's native arrow result path
        (~4x cheaper than materialising pandas), whole-table in memory.
        """
        function = getattr(export, name)
        signature = inspect.signature(function)
        streams = name == "export_to_nquads"

        def fn(connection, *args, table=None, schema=None, table_name=None, **kwargs):
            arguments = signature.bind(None, *args, **kwargs).arguments
            if streams and export._NQUADS.get(arguments.get("engine", "auto"))[0] == "polars":
                ref = duckdb_engine._resolve_table(connection, table=table, schema=schema,
                                                   table_name=table_name)
                cursor = connection.cursor()   # streaming pins a connection; isolate it
                try:
                    # no ORDER BY: every N-Quads line is row-local, so duckdb
                    # streams straight off the table scan (an ORDER BY would
                    # buffer the sort; it is only needed for grouped formats)
                    reader = cursor.sql(_stream_sql(cursor, ref, arguments.get("rdf_map"))).to_arrow_reader(
                        _STREAM_BATCH_ROWS)
                    return function(reader, *args, **kwargs)
                finally:
                    cursor.close()
            data = _to_arrow(connection, table=table, schema=schema, table_name=table_name)
            return function(data, *args, **kwargs)

        fn.__name__ = name
        fn.__doc__ = function.__doc__
        return fn

    def _duckdb_export_to_arrow(connection, table=None, schema=None, table_name=None):
        """Triplet columns as a pyarrow.Table, straight from duckdb's native
        arrow result path (no pandas materialization)."""
        return _to_arrow(connection, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"],
                         table=table, schema=schema, table_name=table_name)

    # duckdb has no register_*_namespace API — attach the accessor via a property
    # (accepted on the C-extension type). None of the method names is "triplets".
    _register(duckdb.DuckDBPyConnection,
              _methods(duckdb_engine)
              | {name: _duckdb_export_fn(name) for name in DUCKDB_EXPORT_METHODS}
              | {"export_to_arrow": _duckdb_export_to_arrow},
              lambda accessor: setattr(duckdb.DuckDBPyConnection, "triplets", property(accessor)))
else:
    logger.debug("duckdb not installed, skipping DuckDB tools/export patches")


# ── SPARQL / validation namespaces ───────────────────────────────────────────
# Namespace-only (no root monkey-patches): "query" and "validate" are too generic
# to claim on DataFrame/connection classes. The dispatchers auto-detect the input
# flavor, so the same function backs all three namespaces. `validation` nests
# its submodules (df.validation.schema.validate mirrors triplets.validation.schema.validate)
# — a flat df.schema is impossible: polars DataFrame.schema is native.
from . import sparql, validation

_QUERY_NAMESPACES = {
    "sparql": ({"query": sparql.query}, "SPARQL queries via the `sparql` namespace."),
    # report functions take a *violations* frame (plain pandas) — the namespace is
    # registered on every DataFrame, so violations.validation.report.to_sarif() works
    "validation": ({"shacl": Namespace(validation.shacl, "data"),
                    "schema": Namespace(validation.schema, "data"),
                    "report": Namespace(validation.report, "violations")},
                   "Validation via the `validation` namespace, mirroring triplets.validation."),
}


def _connection_methods(methods):
    """A DuckDB connection holds triplets, never a violations frame: no violations-first namespaces."""
    return {name: member for name, member in methods.items()
            if not (isinstance(member, Namespace) and member.first == "violations")}


for _name, (_ns_methods, _doc) in _QUERY_NAMESPACES.items():
    _namespace(_ns_methods, pandas.api.extensions.register_dataframe_accessor(_name), _name, doc=_doc)
    if polars:
        _namespace(_ns_methods, polars.api.register_dataframe_namespace(_name), _name, doc=_doc)
    if duckdb:
        _namespace(_connection_methods(_ns_methods),
                   lambda accessor, name=_name: setattr(duckdb.DuckDBPyConnection, name, property(accessor)),
                   _name, doc=_doc)
logger.debug("Registered sparql + validation namespaces")
