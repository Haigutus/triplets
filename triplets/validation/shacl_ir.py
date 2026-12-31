"""Compile SHACL shapes once into an engine-agnostic IR (constraint table).

The shapes are read once into a ``CompiledShapes``: the shapes themselves (``Shapes``,
which gives the pyshacl reference engine its graph) plus a flat constraint table
(consumed by the pandas/polars/duckdb executors). The shapes are a triplets table
(``triplets.parser.turtle``), and the compile joins it: each shape by itself, then the shapes
as the targets reach them (``parse_ir``). Compilation is cached by content hash
and file names, and each engine caches its own compiled artifact (LazyFrame plan builders,
SQL) in ``CompiledShapes.plans`` — re-validating new data against the same
shapes never recompiles anything.

IR: one row per shape x target x path x constraint component::

    shape_id, shapes, target_on, target_by, path, steps,
    component, params, severity, message, name, description

``params`` holds the component's parameter: a scalar (sh:minCount), a
(space, lexical form) pair (a date or dateTime range bound), a (KEY, space)
pair (sh:lessThan beside a sh:datatype), a list
(sh:in), or nested row-dict lists (sh:or / sh:and / sh:xone / sh:not, and the
``rows`` of sh:node / sh:property). A nested row without a path below a property
shape's sh:node or logical operators has ``focus_path``: that shape's
(path, steps), whose value nodes it judges, each read as that path reads it.
Unknown components are kept as rows and logged: an engine skips what it does not
have, pyshacl runs every component. ``shapes`` is the row's
lineage — the shape ids whose ``sh:deactivated`` removes it; every shape
compiles, and ``CompiledShapes.active()`` filters the switched-off ones.
"""
import hashlib
import logging
import os
import re

from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from functools import cache, cached_property
from itertools import chain, product, repeat
from math import isfinite
from pathlib import Path
from types import SimpleNamespace

import pandas

from .._caches import register_cache
from .._registry import require
from ..iri import (CLASS, ENUM, LITERAL, RDF_NS, RDFS_NS, REFERENCE, SH_NS, TYPE_KEY, XSD_NS, absolute_name, absolute_value,
                   decode_iri, is_absolute, is_iri, local_id, local_key, local_value, split_iri, value_kind)
from ..parser.turtle import CONTEXT_FIELDS, read_statements
from .value_space import bound_space, datatype_patterns, key_space, pair_operands, pair_params, range_bound

logger = logging.getLogger(__name__)

IR_COLUMNS = ["shape_id", "shapes", "target_on", "target_by", "path", "steps",
              "component", "params", "severity", "message", "name", "description"]

_SHAPE_FORMATS = {".ttl": "turtle", ".rdf": "xml", ".xml": "xml", ".nt": "nt", ".jsonld": "json-ld"}


@dataclass
class CompiledShapes:
    """Shapes compiled once, shared by all validation engines."""

    shapes: object                # Shapes — the shapes as read, what pyshacl and the report consume; None for a schema
    ir: pandas.DataFrame          # constraint table — what the vectorized engines consume
    hash: str                     # content hash of the shape sources (any file name; a filtered compile keeps it)
    sources: tuple = ()           # shape file basenames, sorted, each name once (report metadata; () for a Graph)
    language: str = "shacl"       # constraint language — "rdfs" for schema-compiled IR
    # cardinality counts every element (XSD, schema_ir.compile), else the distinct value nodes (SHACL)
    count_elements: bool = False
    # triplets:range (schema_ir.compile_associations): the classes the run defines — a reference
    # target typed with none of them is not judged
    known_classes: frozenset = frozenset()
    stats: dict = field(default_factory=dict)  # coverage facts (see _shape_stats)
    plans: dict = field(default_factory=dict)  # engine name → compiled artifact (lazy)
    # shape ids switched off: on the full compile those the graph declares
    # sh:deactivated; on a filtered compile the set switched off in it
    deactivated: frozenset = frozenset()
    base: object = field(default=None, repr=False)   # the full compile this one was filtered from
    _active: dict = field(default_factory=dict, repr=False, compare=False)   # switched-off set → filtered
    _runnable: dict = field(default_factory=dict, repr=False, compare=False)   # engine name → without its unusable patterns
    _evaluable: dict = field(default_factory=dict, repr=False, compare=False)   # schema → without what it cannot evaluate
    # what the IR cannot express, as (lineage, text, drop): a switched-off shape takes its entries
    # along; drop — what pyshacl's graph loses because its run would stop on it (a malformed
    # shape, a constraint), else None
    _skipped: frozenset = field(default=frozenset(), repr=False, compare=False)

    @property
    def graph(self):
        """The shapes as an rdflib.Graph, made on first use; None for a schema compile."""
        return self.shapes and self.shapes.graph

    def active(self, deactivated_shapes=None):
        """The run's rule set: *deactivated_shapes* (a shape IRI or an iterable of
        them) switched off — None = this compile's own set (on the full compile the
        shapes the graph declares), [] = every shape runs, any other set replaces the
        declared one. The same compile and ``hash``, its IR without their rows; cached
        per set on the full compile, the full compile itself when nothing is declared
        or chosen.
        [] over a declared set is a compile of its own: pyshacl then validates the
        declared shapes too."""
        base = self.base or self
        if isinstance(deactivated_shapes, str):
            deactivated_shapes = [deactivated_shapes]
        chosen = self.deactivated if deactivated_shapes is None else frozenset(map(str, deactivated_shapes))
        if not chosen and not base.deactivated:
            return base
        if base.shapes is None:
            raise ValueError("deactivated_shapes needs SHACL shapes — a schema compile has none")
        if chosen not in base._active:
            base._active[chosen] = _switched_off(base, chosen)
        return base._active[chosen]

    def runnable(self, engine_name, pattern_error):
        """This rule set without the sh:pattern constraints the engine cannot run, each named in
        ``skipped_shapes`` with the reason; cached per engine on the full compile, the same
        rules when the engine runs them all. *pattern_error*: ``(regex text, nested, sh:flags) → why the
        engine cannot run it, or None``, *nested* for a regex that a logical operator, sh:node or
        sh:property holds."""
        base = self.base or self
        if base.shapes is None:
            return self
        if engine_name not in base._runnable:
            unusable = _unusable_patterns(base, engine_name, pattern_error)
            base._runnable[engine_name] = (_compiled(base.shapes, base.hash, base.sources, unusable) if unusable
                                           else base)
        return base._runnable[engine_name].active(self.deactivated)


_COMPILE_CACHE: dict = register_cache({})  # (content hash, file names) → CompiledShapes
_FILE_CACHE: dict = register_cache({})     # file content digest → (rows, prefixes) of the file


def compile(shapes) -> CompiledShapes:  # noqa: A001 — the public validation.shacl.compile
    """Parse SHACL *shapes* (str/path | list of paths | rdflib.Graph) once.

    Returns the cached ``CompiledShapes`` when the same shape content was
    compiled before under the same file names (directories, order and
    duplicates do not matter).
    """
    require("rdflib", "validation")
    content, sources = _content_hash(shapes), _source_names(shapes)
    key = (content, sources)   # the names too: a compile reports them, so it is never shared between names
    if key in _COMPILE_CACHE:
        logger.debug("shapes compile cache hit: %s", content[:12])
        return _COMPILE_CACHE[key]

    _COMPILE_CACHE[key] = _compiled(_load_shapes(shapes), content, sources)
    return _COMPILE_CACHE[key]


def _compiled(shapes, content, sources, unusable=None):
    """The compile of the ``Shapes`` *shapes*; *unusable*: ``parse_ir``'s."""
    table = shapes.table
    ir, skipped = parse_ir(table, _graph(shapes.prefixes).namespace_manager, unusable)
    skipped = _dropped_terms(table, skipped)
    _warn(skipped)
    stats = _shape_stats(table, ir, skipped)
    if stats["unknown_components"]:
        logger.info("IR contains components no vectorized engine implements yet: %s", ", ".join(stats["unknown_components"]))
    logger.debug("compiled %d constraint rows from %d shape triples", len(ir), len(table))
    return CompiledShapes(shapes=shapes, ir=ir, hash=content, sources=sources, stats=stats,
                          deactivated=_declared_deactivated(table), _skipped=skipped)


def _warn(skipped):
    """Log each text of the *skipped* entries (``CompiledShapes._skipped``) once."""
    for text, lost in sorted({(text, drop is not None) for _, text, drop in skipped}):
        logger.warning("%s%s", text, "" if lost else '; use engine="pyshacl" for coverage')


def _dropped_terms(table, skipped):
    """``parse_ir``'s skipped entries with rdflib terms for pyshacl's graph: a dropped ID as its node, a dropped row of
    the *table* as its triple."""
    rows = table.loc[[drop for _, _, drop in skipped if drop is not None and not isinstance(drop, str)]]
    triples = dict(zip(rows.index, _triples(rows)))
    return frozenset((lineage, text, _as_term(drop) if isinstance(drop, str) else triples.get(drop))
                     for lineage, text, drop in skipped)


def _unusable_patterns(compiled, engine_name, pattern_error):
    """{row of the shapes table: (ID, the skip reason)} for each sh:pattern the engine cannot run
    (``CompiledShapes.runnable``)."""
    nested = {inner["params"] for row in compiled.ir.to_dict("records") for member in _nested(row["component"], row["params"])
              for inner in every_row(member) if inner["component"] == "sh:pattern"}
    rows, errors, unusable = _by_key(compiled.shapes.table), {}, {}
    every_flags = _first(rows, "sh:flags")
    for row, ID, pattern in _each(rows, "sh:pattern", "row", "ID", "TEXT"):
        flags = every_flags.get(ID, "")
        regex = _regex(pattern, flags)
        if (regex, flags) not in errors:
            errors[regex, flags] = pattern_error(regex, regex in nested, flags)
        if errors[regex, flags]:
            unusable[row] = ID, (f"the sh:pattern value {pattern} is not a regular expression "
                                 f"the {engine_name} engine can run ({errors[regex, flags]})")
    return unusable


def regex_error(run, *args):
    """Why ``run(*args)`` rejects a regex (the first line of its error), None when it takes it."""
    try:
        run(*args)
    except Exception as error:                            # noqa: BLE001 — every regex engine has its own type
        return str(error).splitlines()[0]
    return None


def _shape_stats(table, ir, skipped, off=frozenset()):
    """Coverage facts for the report metadata: shape/constraint counts plus
    what the vectorized engines skip (parse_ir's *skipped* entries as data —
    the pyshacl reference engine covers everything but the malformed shapes, so
    shacl.validate() reports for it only ``malformed_shapes``: the entries of
    what its graph loses). *off*: the shapes switched off."""
    declared = table["ID"][(table["KEY"] == "rdf:type") & (table["REF"] == SH_NS + "NodeShape")]
    nested = ir.loc[ir["component"].isin(_NESTED)]
    return {
        "node_shapes": sum(_name(ID) not in off for ID in declared),
        "constraints": len(_distinct(ir)),
        "skipped_shapes": sorted({text for _, text, _ in skipped}),
        "malformed_shapes": sorted({text for _, text, drop in skipped if drop is not None}),
        "unknown_components": sorted({*ir["component"], *_components_in(nested.to_dict("records"))} - KNOWN_COMPONENTS),
    }


def every_row(rows):
    """The IR row dicts *rows* and every row nested in them."""
    for row in rows:
        yield row
        for member in _nested(row["component"], row["params"]):
            yield from every_row(member)


def rows_with_steps(ir):
    """The rows of *ir* whose path is more than one KEY, the nested ones included, as dicts."""
    walked = ir.loc[ir["steps"].astype(bool) | ir["component"].isin(_NESTED)]
    return [row for row in every_row(walked.to_dict("records")) if row["steps"]]


def closed_on_a_path(ir):
    """The ids of the shapes in *ir* with sh:closed on the value nodes of a path, the nested ones
    included: KEY and VALUE of their findings are not of the object in ID."""
    walked = ir.loc[ir["component"].isin({"sh:closed", *_NESTED})]
    return {row["shape_id"] for row in every_row(walked.to_dict("records"))
            if row["component"] == "sh:closed" and row["path"] is not None}


def _components_in(rows):
    """Every component in *rows*, the nested ones included."""
    return {row["component"] for row in every_row(rows)}


def _declared_deactivated(table):
    """Shape ids the shapes *table* marks sh:deactivated, as pyshacl reads the flag:
    bool(literal.value) — true, a non-empty plain literal (so a plain "false")
    or a non-zero number deactivates; "false"^^xsd:boolean and an ill-typed
    literal (no value) do not. A non-literal or a second value makes the shape
    malformed: the compile skips it (_malformed)."""
    flags = table[table["KEY"] == "sh:deactivated"]
    flags = flags[~flags["ID"].duplicated(keep=False)]
    return frozenset(_name(ID) for ID, flag in zip(flags["ID"], _terms(flags)) if is_literal(flag) and bool(flag.value))


def _term(shape_id):
    """A shape id (``shape_id`` / ``shapes`` string form) → its rdflib term."""
    return _as_term(_id(shape_id))


def _id(shape_id):
    """A shape id → the ID in the shapes table (``_name`` the other way)."""
    return shape_id if is_absolute(shape_id) else f"_:{shape_id}"


MESSAGE_VARIABLE = re.compile(r"\{[?$](\w+)\}")
"""``{?name}`` / ``{$name}`` in the sh:message of a sh:sparql constraint: replaced by the
solution's value of that variable."""


def holds_names(key, value_types):
    """Whether the VALUEs under *key* are names that stand for IRI nodes: classes
    (``Type``) and enumeration values. As a focus node — ``sh:targetObjectsOf``, a
    ``sh:targetNode`` class, the focus of an inverse path — such a VALUE is its IRI
    (``iri.absolute_name``: the name's schema namespace, else the undefined
    namespace); a reference VALUE is a node id as it is."""
    return key == TYPE_KEY or value_types.get(key) == ENUM


def _mark_switched_off(graph, compiled):
    """*graph* — the compiled shapes graph or a part of it — with sh:deactivated
    true on exactly *compiled*'s switched-off shapes: re-enabled shapes lose
    their declaration. In place, and only on shapes that are subjects in
    *graph*; a no-op when the set is the declared one."""
    import rdflib

    deactivated = rdflib.URIRef(SH_NS + "deactivated")
    for shape in compiled.deactivated ^ (compiled.base or compiled).deactivated:
        node = _term(shape)
        if (node, None, None) not in graph:
            continue
        graph.remove((node, deactivated, None))   # also a declared false: two values would not load
        if shape in compiled.deactivated:
            graph.add((node, deactivated, rdflib.Literal(True)))
    return graph


def _switched_off(base, off):
    """*base* with the shapes in *off* switched off: rows whose lineage meets *off*
    dropped, nested members and sh:node targets pruned the same way. Engines cache
    their split per object, so the filtered compile gets fresh ``plans``; its
    ``hash`` stays the shape files' — ``deactivated`` names what is off."""
    unknown = sorted(off.difference(map(_name, base.shapes.table["ID"])))
    if unknown:
        logger.warning("deactivated_shapes names no shape in the shapes graph: %s", ", ".join(unknown))
    ir = base.ir.loc[base.ir["shapes"].map(off.isdisjoint)].reset_index(drop=True)
    ir["params"] = pandas.Series([_prune(component, params, off) for component, params in zip(ir["component"], ir["params"])],
                                 index=ir.index, dtype=object)   # object: the members keep their term kind
    skipped = frozenset(entry for entry in base._skipped if off.isdisjoint(entry[0]))
    return CompiledShapes(shapes=base.shapes, ir=ir, hash=base.hash,
                          sources=base.sources, language=base.language,
                          stats=_shape_stats(base.shapes.table, ir, skipped, off), deactivated=off, base=base,
                          _skipped=skipped)


def _without(rows, off):
    """Nested row dicts without the switched-off ones, their own nesting pruned."""
    return [{**row, "params": _prune(row["component"], row["params"], off)}
            for row in rows if off.isdisjoint(row["shapes"])]


SPARQL_ON_VALUES = ("sh:sparql on value nodes (literal, enumeration or class values) not evaluated — passing "
                    "values in and out of the SPARQL engine per path or value is inefficient and error-prone; use "
                    "native SHACL components (sh:minExclusive, sh:pattern, sh:in, sh:class, …) or a sh:sparql on the object")


def evaluable(compiled, value_types, value_prefixes):
    """*compiled* without the constraints that the vectorized engines cannot evaluate by the schema,
    each named in ``skipped_shapes``; cached per schema:

    - a sh:sparql whose focus nodes ($this) are value nodes other than objects (``_on_values``):
      the engines bind them as object IRIs;
    - a path with a step that does not fit the values it starts from (``_unfit_step``).

    A logical operator over a member holding one and a sh:node target with nothing left go too, as
    at compile time (``_operators``). The same object when there is none. What only the data can
    tell is left out in the run (``evaluable_rows`` in the pandas engine, which runs every sh:sparql)."""
    schema = (frozenset(value_types.items()), frozenset(value_prefixes.items()))
    if schema not in compiled._evaluable:
        ir, skipped = evaluable_rows(compiled.ir, value_types, value_prefixes)
        if skipped:
            skipped |= compiled._skipped
            compiled._evaluable[schema] = replace(
                compiled, ir=ir, stats=_shape_stats(compiled.shapes.table, ir, skipped, compiled.deactivated),
                plans={}, _skipped=frozenset(skipped), _evaluable={})
        else:
            compiled._evaluable[schema] = compiled
    return compiled._evaluable[schema]


def evaluable_rows(ir, value_types, value_prefixes, gives_texts=lambda target_by, target_on: False):
    """The rows of *ir* without what ``evaluable`` leaves out, and the skipped entries that name it.
    *gives_texts*: whether the focus nodes of a sh:sparql hold a text where the schema does not tell:
    those of a SPARQL target (``"SPARQL"``, its query) and the VALUEs of a KEY that the schema lacks
    (``"VALUE"``, the KEY). By the schema alone they count as objects."""
    skipped = set()
    walked = ir.loc[ir["component"].isin({"sh:sparql", *_NESTED}) | ir["steps"].astype(bool)]
    rows = {index: _evaluable(row, None, value_types, value_prefixes, gives_texts, skipped)
            for index, row in zip(walked.index, walked.to_dict("records"))}
    if not skipped:
        return ir, skipped
    _warn(skipped)
    ir = ir.drop(index=[index for index, row in rows.items() if row is None])
    ir["params"] = pandas.Series([rows[index]["params"] if index in rows else params
                                  for index, params in zip(ir.index, ir["params"])], index=ir.index, dtype=object)
    return ir.reset_index(drop=True), skipped


def _unfit_step(row, focus, value_types, value_prefixes):
    """The first step of *row*'s path that does not fit the values it starts from by the schema, as text, else None.
    An inverse step over an Attribute starts from its text, every other step from an object: the parsers do not read
    what is nested in an Attribute (``Location.mainAddress``), and a class or an enumeration value is no object.
    A KEY that the schema lacks can be of any kind. *focus* as for ``_evaluable``."""
    if focus is None:   # the target's: a step from a text (sh:targetObjectsOf an Attribute) is judged as in pyshacl
        start = REFERENCE if focus_kind(SimpleNamespace(**row), value_types) == REFERENCE else None
    else:
        start, _ = value_text(SimpleNamespace(path=focus[0], steps=focus[1]), value_types, value_prefixes)
    for steps in row["steps"] or (((row["path"], False),),):
        kind = start
        for key, inverse in steps:
            own = CLASS if key == TYPE_KEY else value_types.get(key)
            if kind in (CLASS, ENUM) or kind and (kind == LITERAL) != (inverse and own == LITERAL):
                return f"{'^' * inverse}{key} from a VALUE ({kind})"
            kind = REFERENCE if inverse else own
    return None


def _evaluable(row, focus, value_types, value_prefixes, gives_texts, skipped):
    """*row* without what ``evaluable`` leaves out, None when it goes itself. *focus*: the
    (path, steps) whose value nodes are *row*'s focus nodes, None for the target's.
    *gives_texts*: as for ``evaluable_rows``."""
    component = row["component"]
    if row["path"] is not None and (step := _unfit_step(row, focus, value_types, value_prefixes)):
        skipped.add((row["shapes"], f"{row['shape_id']}: sh:path step {step} not evaluated", None))
        return None
    if component == "sh:sparql":
        if not _on_values(row, focus, value_types, value_prefixes, gives_texts):
            return row
        skipped.add((row["shapes"], f"{row['shape_id']}: {SPARQL_ON_VALUES}", None))
        return None
    if component not in _NESTED:
        return row
    # below a path, its value nodes are the focus nodes
    inner = (row["path"], row["steps"]) if row["path"] is not None else focus
    lists, rebuild = _NESTED[component]
    kept, reasons = [], []
    for rows in lists(row["params"]):
        found = set()
        kept.append([new for nested in rows
                     if (new := _evaluable(nested, inner, value_types, value_prefixes, gives_texts, found)) is not None])
        skipped |= found
        if not found:
            continue
        # as at compile time: a logical operator over a partial member, a sh:node target with nothing left
        if component in ("sh:or", "sh:and", "sh:xone", "sh:not"):
            reasons.append(f"{row['shape_id']}: {component} member {rows[0]['shapes'][len(row['shapes'])]} "
                           "holds a part that was not evaluated")
        elif component == "sh:node" and not kept[-1]:
            reasons.append(f"{row['shape_id']}: sh:node target {row['params']['shape']} not evaluated")
    skipped |= {(row["shapes"], reason, None) for reason in reasons}
    return None if reasons else {**row, "params": rebuild(row["params"], kept)}


def _on_values(row, focus, value_types, value_prefixes, gives_texts):
    """Whether a sh:sparql *row*'s focus nodes — on a *focus* path, or the VALUEs of a
    ``sh:targetObjectsOf`` KEY — are values of a literal, enumeration or class kind
    (``value_text``): an Attribute or Enumeration KEY, ``rdf:type`` and ``( assoc rdf:type )``
    (with or without a schema), an Association whose values are names (value prefix ``""``).
    *gives_texts* decides for a KEY the schema lacks and for a SPARQL target. A target's class and
    enumeration names are the IRIs they stand for (``holds_names``), bound as such."""
    if focus is None:
        if row["target_by"] == "SPARQL":
            return gives_texts("SPARQL", row["target_on"])
        if row["target_by"] != "VALUE" or holds_names(row["target_on"], value_types):
            return False   # objects (a class's instances, subjects, a sh:targetNode) or name IRIs
        focus = (row["target_on"], ())
    path, steps = focus
    kind, _ = value_text(SimpleNamespace(path=path, steps=steps), value_types, value_prefixes)
    return gives_texts("VALUE", last_step(path, steps)[0]) if kind is None else kind in (LITERAL, ENUM, CLASS)


def _prune(component, params, off):
    """A switched-off member or sh:node target empties: an empty sh:or / sh:and /
    sh:xone member and sh:node target conform, an empty sh:not shape flags every value —
    pyshacl's sh:deactivated semantics."""
    if component not in _NESTED:
        return params
    lists, rebuild = _NESTED[component]
    return rebuild(params, [_without(rows, off) for rows in lists(params)])


# component → (its nested row lists, params rebuilt from new lists)
_NESTED = {
    "sh:or": (lambda params: params, lambda params, lists: lists),
    "sh:and": (lambda params: params, lambda params, lists: lists),
    "sh:xone": (lambda params: params, lambda params, lists: lists),
    "sh:not": (lambda params: [params], lambda params, lists: lists[0]),
    "sh:node": (lambda params: [params["rows"]], lambda params, lists: {**params, "rows": lists[0]}),
    "sh:property": (lambda params: [params["rows"]], lambda params, lists: {**params, "rows": lists[0]}),
}


def _nested(component, params):
    """The nested row lists of a logical, sh:node or sh:property row; [] for any other component."""
    return _NESTED[component][0](params) if component in _NESTED else []


def _paths(shapes):
    """Shape source(s) → list of paths (single str/bytes/PathLike or sequence)."""
    return ([shapes] if isinstance(shapes, (str, bytes)) or hasattr(shapes, "__fspath__")
            else list(shapes))


def _source_names(shapes):
    """Shape file basenames for report metadata: sorted, each name once — the order and
    repeats of the given paths do not matter."""
    import rdflib

    if isinstance(shapes, rdflib.Graph):
        return ()
    return tuple(sorted({os.path.basename(str(path)) for path in _paths(shapes)}))


def _load_shapes(shapes):
    """str/path | list of paths | rdflib.Graph → the ``Shapes`` of all files together.

    Each file is read once per content (cached) — different shape unions
    sharing member files (the NC per-area unions) reuse its rows.
    Cached bnode labels shared across unions are a feature — sh:sourceShape
    labels stay stable for the same shape file everywhere."""
    import rdflib

    files = [_graph_rows(shapes)] if isinstance(shapes, rdflib.Graph) else (
        [_file_rows(path) for path in _paths(shapes)] or [_graph_rows(rdflib.Graph())])   # no files: no rules
    table = pandas.concat([rows for rows, _ in files])
    # a triple counts once, also when several files state it; @en and @EN are one language
    stated = table[["ID", "KEY", "REF", "rdf_datatype", "rdf_language"]].assign(rdf_language=table["rdf_language"].str.lower())
    return Shapes(table.loc[~stated.duplicated().to_numpy()].reset_index(drop=True),
                  [pair for _, prefixes in files for pair in prefixes.items()])


def _file_rows(path):
    """The rows (``_unpacked``) and the prefixes of a file, cached by content digest (path-independent)."""
    key = _file_digest(path)
    if key not in _FILE_CACHE:
        with open(path, "rb") as file:
            content = file.read()
        syntax = _SHAPE_FORMATS.get(os.path.splitext(path)[1].lower(), "turtle")
        table, prefixes = read_statements(content, syntax, base=Path(path).absolute().as_uri(), blank_prefix=key[:16])
        _FILE_CACHE[key] = _unpacked(table), prefixes
    return _FILE_CACHE[key]


def _graph_rows(graph):
    """As ``_file_rows``, of an rdflib *graph*. It gives its triples in the order of a set, so they are taken ID by ID."""
    from ..parser.python_rdflib import statements

    IDs = dict.fromkeys(ID for KEY in sorted(set(graph.predicates())) for ID in graph.subjects(KEY))
    return (_unpacked(statements((ID, *stated) for ID in IDs for stated in graph.predicate_objects(ID))),
            dict(graph.namespaces()))


def _file_digest(path):
    with open(path, "rb") as file:
        return hashlib.sha256(file.read()).hexdigest()


def _content_hash(shapes):
    """Union key: sha256 over the SORTED SET of per-file digests — path,
    order and duplicates don't matter, so reordered/overlapping unions of the
    same files hit the same compile cache entry."""
    import rdflib

    digest = hashlib.sha256()
    if isinstance(shapes, rdflib.Graph):
        digest.update(b"\n".join(sorted(shapes.serialize(format="nt").encode().splitlines())))
        return digest.hexdigest()

    for file_digest in sorted({_file_digest(path) for path in _paths(shapes)}):
        digest.update(file_digest.encode())
    return digest.hexdigest()


# Nested/query components every vectorized engine delegates to the pandas
# implementations — part of the shared IR contract, defined here so no engine
# needs to import another engine for a constant.
FALLBACK_COMPONENTS = {"sh:or", "sh:and", "sh:xone", "sh:not", "sh:node", "sh:property", "sh:sparql"}


def split_rules(ir, implemented, fallback_components, engine, own_regex_error):
    """IR rows → (vectorized, fallback, skipped components) against an
    engine's registries; a sh:pattern the engine's own regex does not know
    (*own_regex_error*: regex text → error or None) is a fallback.

    Engines cache the result in ``CompiledShapes.plans[engine]`` so the split
    runs once per compiled shapes, not once per validate call; shacl.validate()
    reads the skipped components into the report metadata.
    """
    rules = list(_distinct(ir).itertuples())
    errors = {regex: own_regex_error(regex) for regex in {rule.params for rule in rules if rule.component == "sh:pattern"}}
    foreign = {rule.Index for rule in rules if rule.component == "sh:pattern" and errors[rule.params]}
    vectorized = [rule for rule in rules if rule.component in implemented and rule.Index not in foreign]
    fallback = [rule for rule in rules if rule.component in fallback_components or rule.Index in foreign]
    skipped = {rule.component for rule in rules} - set(implemented) - set(fallback_components)
    if skipped:
        logger.debug("%s engine skips components: %s (pyshacl covers them)",
                     engine, ", ".join(sorted(skipped)))
    return vectorized, fallback, sorted(skipped)


def _distinct(ir):
    """One rule per constraint for the engines: rows that differ only in lineage
    (one property shape under two node shapes with a common target) run once:
    the polars engine counts every rule row."""
    signature = ir.drop(columns=["shapes"]).assign(params=ir["params"].astype(str))
    return ir.loc[~signature.duplicated()]


# ── the shapes as a table ────────────────────────────────────────────────────

_NAMESPACES = {"sh:": SH_NS, "rdf:": RDF_NS}


class Shapes:
    """The shapes as read, shared by a compile and those filtered from it: *table*, the rows of ``_unpacked``, and *prefixes*,
    the (prefix, namespace) of each file. What needs rdflib is made from them."""

    def __init__(self, table, prefixes):
        self.table, self.prefixes = table, prefixes

    @cached_property
    def graph(self):
        """All shapes as an rdflib.Graph, for pyshacl."""
        return _graph(self.prefixes, _triples(self.table))

    @cached_property
    def _places(self):
        return self.table.groupby("ID", sort=False).indices   # ID → the places of its rows

    def definition(self, shape_id):
        """The rows of a shape and of the blank nodes below it as an rdflib.Graph, empty for an unknown shape."""
        places, below = {}, [_id(shape_id)]
        while below:
            ID = below.pop()
            places[ID] = self._places.get(ID, [])
            below += [REF for REF in self.table["REF"].iloc[places[ID]] if REF.startswith("_:") and REF not in places]
        return _graph((), _triples(self.table.iloc[[*chain.from_iterable(places.values())]]))


def _graph(prefixes, triples=()):
    """An rdflib.Graph of the *triples* with the *prefixes*."""
    import rdflib

    graph = rdflib.Graph()
    for prefix, namespace in prefixes:
        graph.bind(prefix, namespace)
    for triple in triples:
        graph.add(triple)
    return graph


def _triples(rows):
    """The *rows* of a shapes table as rdflib triples."""
    return zip(map(cache(_as_term), rows["ID"]), map(cache(lambda KEY: _as_term(_iri(KEY))), rows["KEY"]), _terms(rows))


def _as_term(VALUE, kind="iri", datatype=None, language=None):
    """The rdflib term of a VALUE and its CONTEXT; of an ID without the fields."""
    import rdflib
    if kind == "literal":
        return rdflib.Literal(VALUE, lang=language, datatype=None if language else datatype)
    return rdflib.BNode(VALUE[2:]) if VALUE.startswith("_:") else rdflib.URIRef(VALUE)


def _unpacked(table):
    """A *table* of ``triplets.parser.turtle`` as the compile reads it: the CONTEXT as columns, the KEYs of SHACL and RDF as
    ``sh:path`` and ``rdf:first``, REF — the ID the VALUE refers to (``_ref``) — and TEXT, the VALUE as results show it. A
    literal is written as rdflib writes it (``01`` as ``1``), whatever read the file."""
    listed = lambda column: column.to_numpy(object, na_value=None).tolist()   # noqa: E731
    context, arrow = table["CONTEXT"], isinstance(table["CONTEXT"].dtype, pandas.ArrowDtype)
    fields = {field: listed(context.struct.field(field)) if arrow else [row[field] for row in context] for field in CONTEXT_FIELDS}
    written = cache(lambda VALUE, datatype: str(_as_term(VALUE, "literal", datatype)))
    VALUES = [written(VALUE, datatype) if datatype else VALUE
              for VALUE, datatype in zip(listed(table["VALUE"]), fields["rdf_datatype"])]
    refs = [*map(_ref, VALUES, fields["rdf_value_kind"])]
    return pandas.DataFrame({"ID": listed(table["ID"]), "KEY": [*map(cache(_key), listed(table["KEY"]))], "VALUE": VALUES,
                             "REF": refs, "TEXT": [*map(_name, refs)], **fields}, dtype=object)


def _ref(VALUE, kind, *_):
    """The ID a VALUE refers to; of a literal ``"text``, which is no ID."""
    return f'"{VALUE}' if kind == "literal" else VALUE


def _name(REF):
    """An ID or a REF as results show it: a blank node without ``_:``."""
    return REF.removeprefix("_:").removeprefix('"')


def _key(iri):
    """The IRI of a KEY as the compile names it: ``sh:path``, ``rdf:first``, any other as ``<iri>``."""
    for prefix, namespace in _NAMESPACES.items():
        if iri.startswith(namespace):
            return prefix + iri[len(namespace):]
    return f"<{iri}>"


def _iri(KEY):
    """The IRI of a KEY as the compile names it."""
    prefix, name = KEY.split(":", 1)
    return KEY[1:-1] if KEY.startswith("<") else _NAMESPACES[prefix + ":"] + name


def _terms(rows):
    """The VALUEs of *rows* as rdflib terms, equal ones made once."""
    return [*map(cache(_as_term), rows["VALUE"], *(rows[field] for field in CONTEXT_FIELDS))]


def _by_key(table):
    """KEY → {column: the values of its rows}, with ``row``, the number of the row; empty columns for a KEY the *table* does
    not have."""
    columns = {"row": table.index, **{column: values.to_numpy() for column, values in table.items()}}
    rows = {KEY: {column: values[places].tolist() for column, values in columns.items()}
            for KEY, places in table.groupby("KEY", sort=False).indices.items()}
    return defaultdict(lambda: dict.fromkeys(columns, ()), rows)


def _each(rows, KEY, *columns):
    """The *columns* of the rows with this KEY, as tuples."""
    return zip(*(rows[KEY][column] for column in columns))


def _first(rows, KEY, column="TEXT"):
    """ID → its first VALUE under this KEY."""
    return dict(reversed([*_each(rows, KEY, "ID", column)]))


# ── shapes table → constraint table ──────────────────────────────────────────

def parse_ir(table, namespaces, unusable=None):
    """The unpacked shapes *table* → (the IR, the skipped entries).

    1. What each shape says by itself: why it is malformed, which shapes it refers to (``_edges``), its rules (``_rules``).
    2. ``_visits``: the shapes as the targets reach them, one join for each step from shape to shape; one more join gives
       every visit the rules of its shape.
    3. ``_operators``: the rules below a sh:node, sh:or, … go into the params of its row.

    A skipped entry is (lineage, text, drop) as in ``CompiledShapes._skipped``, the drop an ID or a row of the table.
    *namespaces*: the rdflib NamespaceManager that shortens the terms in the skip reasons. *unusable*: rows of the table
    to leave out, each with its (ID, reason) (``_unusable_patterns``); what lacks a sh:path or a part of its
    sh:qualifiedValueShape (``_unusable_rows``) is left out in the same way.
    """
    rows = _by_key(table)
    links = {KEY: _first(rows, KEY, "REF") for KEY in _LINKS}
    value = lambda ID, KEY: links[KEY].get(ID)   # noqa: E731
    messages, headers = _messages(rows), _headers(rows)
    malformed = _malformed(rows, value, _endless(links))
    unusable = _unusable_rows(rows, malformed) | (unusable or {})

    edges = _edges(rows, value, malformed, unusable)
    visits = _visits(_targets(rows, headers), edges, _shape_reader(rows, value, malformed, messages))
    walked = visits[visits["stop"].isna()]
    shapes = dict(zip(walked["ID"], zip(walked["path"].notna(), walked["mixed"])))
    rules = _rules(rows, value, shapes, unusable, headers, messages, namespaces)
    rules = _join(walked, rules, "_shape")
    rules["shapes"] = [(*lineage, query) if query else lineage for lineage, query in zip(rules["shapes"], rules["query"])]
    rules["message"] = rules["message"].where(rules["message"].notna(), rules["message_shape"])
    # a focus node whose kind the rows cannot tell: no rule on the node itself, no query on a text
    on_node = rules["unknown"] & rules["path"].isna() & rules["component"].isin(NODE_LEVEL)
    rules.loc[on_node, "reason"] = "node-level " + rules["component"][on_node] + " not evaluated"
    on_text = rules["unknown"] & (rules["target_by"] == "ID") & (rules["component"] == "sh:sparql")

    entries = lambda found, reasons, drops: zip(found["into"], found["shapes"], found["shape_id"], reasons, drops)   # noqa: E731
    stopped, left_out = visits[visits["stop"].notna()], rules[rules["reason"].notna()]
    skipped = [(into, lineage, f"{shape}: {reason}", drop) for into, lineage, shape, reason, drop in chain(
        entries(stopped, stopped["stop"], [ID if malformed.get(ID) == stop else None
                                           for ID, stop in zip(stopped["ID"], stopped["stop"])]),
        entries(left_out, left_out["reason"], left_out["drop"]),
        entries(rules[on_text], repeat(SPARQL_ON_VALUES), repeat(None)))]
    rules = rules[rules["reason"].isna() & ~on_text]
    operators = _operators(visits, rules[rules["into"] >= 0], skipped, set(table["ID"]))
    return (_in_order(rules[rules["into"] < 0], operators, visits["root"]),
            [entry[1:] for entry in skipped] + _unvisited(rows, malformed, unusable, {drop for *_, drop in skipped}))


def _join(left, right, suffix):
    """The rows of *left*, each with the rows of *right* that have its ID, in the order of both. (An inner merge gives them in
    another order in some versions of pandas.) *suffix*: for the columns of *left* that both have."""
    joined = left.merge(right, on="ID", how="left", suffixes=(suffix, ""), indicator=True)
    return joined[joined["_merge"] == "both"].drop(columns="_merge").reset_index(drop=True)


def _in_order(rules, operators, roots):
    """The IR of the *rules* and the rows of the *operators*: target by target, a shape before its property shapes, its
    own rules before its operators."""
    found = [*zip(roots[rules["visit"]], rules["visit"], rules["visit"], *(rules[column] for column in IR_COLUMNS)),
             *((roots[visit], visit, member, *(row[column] for column in IR_COLUMNS)) for visit, member, row in operators)]
    found.sort(key=lambda rule: rule[:3])
    ir = pandas.DataFrame([rule[3:] for rule in found], columns=IR_COLUMNS)
    # object dtype: the str dtype would turn an all-text params column into plain text and lose
    # the term kind of the rdflib Literal / URIRef sh:in / sh:hasValue members
    ir["params"] = pandas.Series([rule[3 + IR_COLUMNS.index("params")] for rule in found], index=ir.index, dtype=object)
    # a shape declared twice is ONE shape: the ENTSO-E files declare shared property
    # shapes once per profile file. Rows that differ
    # only in lineage (one property shape under two node shapes with the same
    # target) both stay, so switching one node shape off keeps the other's;
    # split_rules hands the engines one of them.
    signature = ir.assign(params=ir["params"].astype(str))
    ir = ir.loc[~signature.duplicated()].reset_index(drop=True)
    nulls_as_none(ir)
    return ir


def nulls_as_none(ir):
    """Write None for a rule without a message or a path. DataFrame construction turns None into NaN —
    which is TRUTHY, so the engines' ``rule.message or default`` would emit NaN instead of the default
    and ``rule.path is None`` would never hold (object dtype: the str dtype would coerce the None
    straight back to NaN)."""
    for column in ("message", "path"):
        ir[column] = ir[column].astype(object).where(ir[column].notna(), None)


def _unvisited(rows, malformed, unusable, named):
    """The skipped entries of what the targets do not reach: a sh:target or sh:rule that is not read, and the
    *malformed* shapes and *unusable* rows no visit has *named*: pyshacl refuses the whole graph for them too."""
    entry = lambda ID, reason, drop=None: ((_name(ID),), f"{_name(ID)}: {reason}", drop)   # noqa: E731
    selects = _first(rows, "sh:select")
    # without sh:select: a SPARQLTargetType instance, a JS or custom target — pyshacl only
    return [*(entry(ID, "sh:target not walked (no sh:select)")
              for ID, query in _each(rows, "sh:target", "ID", "REF") if query not in selects),
            # pyshacl (advanced=True) applies SPARQLRule inference; the IR does not
            *(entry(ID, "sh:rule not applied") for ID in rows["sh:rule"]["ID"]),
            *(entry(ID, reason, ID) for ID, reason in malformed.items() if ID not in named),
            *(entry(ID, reason, row) for row, (ID, reason) in unusable.items() if row not in named and ID not in malformed)]


def _malformed(rows, value, endless):
    """ID → why the shape is malformed: a parameter taken once (_SINGLE) given twice, an
    empty sh:or / sh:and / sh:xone list, a parameter value of the wrong kind (_VALUES),
    sh:ignoredProperties without sh:closed, a declared sh:PropertyShape without sh:path, a
    declared sh:NodeShape with sh:path, an *endless* list (_endless). The compile skips such a shape; pyshacl would stop
    the whole run for it."""
    closed, with_path, reasons = set(rows["sh:closed"]["ID"]), set(rows["sh:path"]["ID"]), {}
    for ID, reason in chain(
            ((ID, f"two {KEY} {kind}") for KEY, kind in _SINGLE.items()
             for ID, times in Counter(rows[KEY]["ID"]).items() if times > 1),
            ((ID, f"empty {KEY} list") for KEY in _LISTS for ID, head in _each(rows, KEY, "ID", "REF")
             if not _list_nodes(value, head)),
            ((ID, f"the {KEY} value {term} is not {kind}") for KEY, (valid, kind) in _VALUES.items()
             for ID, term in zip(rows[KEY]["ID"], _terms(rows[KEY])) if not valid(term)),
            ((ID, "sh:ignoredProperties without sh:closed") for ID in rows["sh:ignoredProperties"]["ID"] if ID not in closed),
            ((ID, "sh:PropertyShape without sh:path") for ID in _typed(rows, "PropertyShape") if ID not in with_path),
            ((ID, "sh:NodeShape with sh:path") for ID in _typed(rows, "NodeShape") if ID in with_path),
            ((ID, f"endless list in {KEY}") for KEY in [*rows] if KEY.startswith("sh:") and KEY not in _LINKS
             for ID, REF in _each(rows, KEY, "ID", "REF") if REF in endless)):
        reasons.setdefault(ID, reason)   # the first one counts
    return reasons


def _endless(links):
    """The IDs of the RDF lists whose rdf:rest leads back into them, and of the lists and paths around one."""
    rest = links["rdf:rest"]
    for _ in range(len(rest).bit_length()):   # each round goes twice as far: the lists that end are gone
        rest = {ID: rest[REF] for ID, REF in rest.items() if REF in rest}
    endless = set(rest)
    while around := {ID for link in links.values() for ID, REF in link.items() if REF in endless} - endless:
        endless |= around
    return endless


def _typed(rows, name):
    """The IDs declared as this SHACL class."""
    return [ID for ID, kind in _each(rows, "rdf:type", "ID", "REF") if kind == SH_NS + name]


def _unusable_rows(rows, malformed):
    """Row of the table → (ID, skip reason) of what pyshacl stops its run for: the constraints on the values of a path
    (the counts, sh:lessThan*, sh:uniqueLang) without a sh:path, a sh:property whose value is no property shape (a
    declared one is ``_malformed``), and the sh:qualified* rows of a shape without a count or
    a well-formed sh:qualifiedValueShape."""
    with_path = set(rows["sh:path"]["ID"])
    property_shapes = with_path.union(_typed(rows, "PropertyShape"))
    counted = {*rows["sh:qualifiedMinCount"]["ID"], *rows["sh:qualifiedMaxCount"]["ID"]}
    complete = {ID for ID, REF in _each(rows, "sh:qualifiedValueShape", "ID", "REF")
                if ID in counted and REF not in malformed}
    return {**{row: (ID, f"node-level {KEY} not evaluated")
               for KEY in ("sh:minCount", "sh:maxCount", "sh:lessThan", "sh:lessThanOrEquals", "sh:uniqueLang")
               for row, ID in _each(rows, KEY, "row", "ID") if ID not in with_path},
            **{row: (ID, f"the sh:property value {_name(REF)} has no sh:path")
               for row, ID, REF in _each(rows, "sh:property", "row", "ID", "REF") if REF not in property_shapes},
            **{row: (ID, f"sh:qualifiedValueShape without a {'well-formed shape' if ID in counted else 'count'} not evaluated")
               for name in ("ValueShape", "MinCount", "MaxCount", "ValueShapesDisjoint")
               for row, ID in _each(rows, f"sh:qualified{name}", "row", "ID") if ID not in complete}}


def _targets(rows, headers):
    """(ID, target_by, target_on, unknown) of each target of a shape. ``target_by`` says how the engines pick the rows:
    ``Type`` (sh:targetClass, and a shape that is a class itself: rdfs:Class or owl:Class), ``KEY`` (sh:targetSubjectsOf:
    the IDs having that KEY), ``VALUE`` (sh:targetObjectsOf: the VALUEs under that KEY), ``ID`` (sh:targetNode),
    ``SPARQL`` (sh:target with sh:select, whatever its declared type: the IDs the query projects as ``?this``, resolved
    per run; ``target_on`` is the executable query text). ``unknown``: the compile cannot tell the kind of the focus
    nodes, a literal sh:targetNode or what a query projects. Any shape can have targets, with or without a declared type,
    and several of them (the ENTSO-E profiles do)."""
    as_class = lambda text: local_value(text, CLASS)   # noqa: E731
    # an ID as the data spells it (decoded as the report reader decodes a focus
    # node, urn:uuid: stripped); any other IRI verbatim — a targetNode need not
    # occur in the data at all
    as_id = lambda text: local_id(decode_iri(text))   # noqa: E731
    selects = _first(rows, "sh:select")
    return [*((ID, "Type", as_class(text), False) for ID, text in _each(rows, "sh:targetClass", "ID", "TEXT")),
            *((ID, "Type", as_class(_name(ID)), False) for kind in (RDFS_NS + "Class", "http://www.w3.org/2002/07/owl#Class")
              for ID, declared in _each(rows, "rdf:type", "ID", "REF") if declared == kind),
            *((ID, "KEY", local_key(text), False) for ID, text in _each(rows, "sh:targetSubjectsOf", "ID", "TEXT")),
            *((ID, "VALUE", local_key(text), False) for ID, text in _each(rows, "sh:targetObjectsOf", "ID", "TEXT")),
            *((ID, "ID", as_id(text), kind == "literal")
              for ID, text, kind in _each(rows, "sh:targetNode", "ID", "TEXT", "rdf_value_kind")),
            *((ID, "SPARQL", headers.get(query, "") + selects[query], True)
              for ID, query in _each(rows, "sh:target", "ID", "REF") if query in selects)]


def _edges(rows, value, malformed, unusable):
    """From a shape to those it refers to: ID, component, row (of the table; -1 for all sh:property of a shape: below a
    path they are one operator), child."""
    return pandas.DataFrame(
        [(ID, KEY, row, child) for KEY in (*_LISTS, "sh:not", "sh:node")
         for row, ID, REF in _each(rows, KEY, "row", "ID", "REF") if ID not in malformed
         for child in (_rdf_list(value, REF) if KEY in _LISTS else [REF])]
        + [(ID, "sh:property", -1, REF) for row, ID, REF in _each(rows, "sh:property", "row", "ID", "REF")
           if row not in unusable],
        columns=["ID", "component", "row", "child"], dtype=object)


def _shape_reader(rows, value, malformed, messages):
    """The function ID → what the rules of the shape have in common (``_SHAPE``), read once for each shape. ``stop``: why
    its rules are not read, else None; ``mixed``: its path is one of MIXED_KEYS."""
    paths = _first(rows, "sh:path", "REF")
    flags, severities = _first(rows, "sh:flags"), _first(rows, "sh:severity")
    names, descriptions = _first(rows, "sh:name"), _first(rows, "sh:description")

    @cache
    def shape(ID):
        fault, stop = malformed.get(ID), None
        path, steps = (None, ()) if fault else _resolve_path(value, paths.get(ID))
        if path is None and ID in paths:   # no fixed number of steps (* + ?) or malformed
            stop = "unsupported sh:path form"
        elif set(flags.get(ID, "")) - set("imsq"):
            stop = f'sh:flags "{flags[ID]}" not supported'
        return (path, steps, path is not None and last_step(path, steps) is None, fault or stop,
                split_iri(severities.get(ID, "Violation"))[1], messages.get(ID), names.get(ID), descriptions.get(ID))

    return shape


_SHAPE = ["path", "steps", "mixed", "stop", "severity", "message", "name", "description"]
CYCLE = "shape reference cycle, the reference back is not evaluated"


def _visits(targets, edges, shape):
    """Every shape as the targets reach it, one row for each way to it: the *targets*, then what they refer to by the
    *edges*, one join for each step. A visit has the target, what *shape* says of its ID, and

    - ``shapes``, the lineage: the enclosing shapes, outermost first, then this one. One that is already in it stops (CYCLE);
    - ``judged``: it is judged for conformance — a sh:node target, a logical member, or a shape below one. A property
      shape's own sh:property then makes one sh:node row per value node; reached from the targeted shape through
      sh:property only, it is a sh:property row whose property shapes report their own findings on the value nodes;
    - ``focus_path``: the (path, steps) of the nearest shape around it with a path, whose value nodes are its focus nodes;
    - ``into``: the visit whose rows its rules are among, a member of an operator: itself, or for the property shape of
      a shape without a path that of this shape; -1 below no operator;
    - ``name``, ``description``: a property shape without its own takes those of the shape around it
      (authors commonly title the node shape)."""
    level = pandas.DataFrame(
        [(ID, *target, root, root, (_name(ID),), _name(ID), False, -1, *repeat(None, 6))
         for root, (ID, *target) in enumerate(targets)],
        columns=["ID", "target_by", "target_on", "unknown", "root", "visit", "shapes", "shape_id", "judged", "into",
                 "focus_path", "component", "row", "up", "name_around", "description_around"], dtype=object)
    visits, first = [], 0
    while len(level) or not visits:
        level = level.join(pandas.DataFrame([*map(shape, level["ID"])], columns=_SHAPE, dtype=object))
        level["stop"] = pandas.Series([CYCLE if lineage[-1] in lineage[:-1] else stop
                                       for lineage, stop in zip(level["shapes"], level["stop"])], dtype=object)
        for text in ("name", "description"):
            level[text] = pandas.Series([own or around if component == "sh:property" else own for own, around, component
                                         in zip(level[text], level[text + "_around"], level["component"])], dtype=object)
        visits.append(level)
        first += len(level)

        up = _join(level[level["stop"].isna()], edges, "_up")
        visit, own, on_path = pandas.RangeIndex(first, first + len(up)), up["component"] == "sh:property", up["path"].notna()
        level = pandas.DataFrame({
            "ID": up["child"], "target_by": up["target_by"], "target_on": up["target_on"], "unknown": up["unknown"] & ~on_path,
            "root": up["root"], "visit": visit,
            "shapes": [(*lineage, _name(ID)) for lineage, ID in zip(up["shapes"], up["child"])],
            "shape_id": [*map(_name, up["child"])],
            "judged": up["judged"] | ~own, "into": up["into"].where(own & ~on_path, visit.to_numpy()),
            "focus_path": [around if path is None else (path, steps)
                           for around, path, steps in zip(up["focus_path"], up["path"], up["steps"])],
            "component": up["component"], "row": up["row"], "up": up["visit"],
            "name_around": up["name"], "description_around": up["description"]}, dtype=object)
    return pandas.concat(visits, ignore_index=True).astype({"unknown": bool, "into": int})


def _rules(rows, value, shapes, unusable, headers, messages, namespaces):
    """What each of the *shapes* states, in the order of the IR: ID, component and params of a rule; with a ``reason``, a
    part that is not evaluated instead, and with a ``drop`` (a row of the table) one that pyshacl loses too. ``query``,
    ``message``: the ID and the sh:message of a sh:sparql. *shapes*: ID → whether it has a path, one of ``MIXED_KEYS``."""
    from ..parser.python_rdflib import texts

    beside = {KEY: _first(rows, other) for KEY, other in _BESIDE.items()}
    members = dict(reversed([*zip(rows["rdf:first"]["ID"], _terms(rows["rdf:first"]))]))
    items = lambda head: [members[ID] for ID in _list_nodes(value, _ref(*texts(head)))]   # noqa: E731

    @cache   # equal parameters are read once
    def rule(KEY, other, on_path, mixed, *stated):
        term = _as_term(*stated)
        if not on_path and KEY not in NODE_LEVEL:
            return KEY, None, f"node-level {KEY} not evaluated"
        params = _PARAMETERS[KEY](term, other, items)
        if params is None:   # valid SHACL the engines cannot compare with (a string or xsd:time bound); pyshacl evaluates it
            return KEY, None, f"{KEY} {term.n3(namespaces)} not evaluated"
        return (KEY, None, KEY + MIXED_KEYS) if mixed and KEY not in _OF_ANY_KEYS else (KEY, params, None)

    found = [  # one rule for each value of a parameter: each is a constraint of its own
        *((ID, *rule(KEY, beside.get(KEY, {}).get(ID), *shapes[ID], *stated)) for KEY in _PARAMETERS
          for row, ID, *stated in _each(rows, KEY, "row", "ID", "VALUE", *CONTEXT_FIELDS)
          if ID in shapes and row not in unusable and not _always_conforms(KEY, stated[0])),
        # a component no engine implements stays visible as a row: the run metadata names it, and
        # a logical operator over such a member is not evaluated
        *((ID, KEY, None, None) for KEY in _UNKNOWN_TERMS for ID in dict.fromkeys(rows[KEY]["ID"])),
        *((ID, "sh:closed", KEYs, None) for ID, KEYs in _closed(rows, value).items()),
        *_sparql_rules(rows, value, shapes, headers, messages),
        *((ID, None, None, reason) for ID, reason in _only_pyshacl(rows)),
        *((ID, None, None, reason, row) for row, (ID, reason) in unusable.items())]
    return pandas.DataFrame([(*rule, None, None, None)[:7] for rule in found if rule[0] in shapes], dtype=object,
                            columns=["ID", "component", "params", "reason", "drop", "query", "message"])


def _only_pyshacl(rows):
    """(ID, reason) of the constraints that only pyshacl evaluates: sh:expression, and each sh:ConstraintComponent the
    shapes graph adds to those of SHACL, on every shape that has its parameters (all but the sh:optional ones)."""
    paths, required = _first(rows, "sh:path", "REF"), defaultdict(list)
    optional = {ID for ID, *stated in _each(rows, "sh:optional", "ID", "VALUE", "rdf_datatype")
                if stated == ["true", XSD_NS + "boolean"]}
    for component, parameter in _each(rows, "sh:parameter", "ID", "REF"):
        if parameter not in optional and not component.startswith(SH_NS):
            required[component].append({*rows[_key(paths.get(parameter, ""))]["ID"]})
    return [*((ID, "sh:expression not evaluated") for ID in rows["sh:expression"]["ID"]),
            *((ID, f"constraint component {_name(component)} not evaluated")
              for component in _typed(rows, "ConstraintComponent") if component in required
              for ID in set.intersection(*required[component]))]


def _closed(rows, value):
    """ID → the KEYs a sh:closed shape allows, resolved at compile time: every
    sh:ignoredProperties list (pyshacl unions them) + every sh:path value
    of THIS shape's sh:property shapes that is an IRI: a property shape skipped
    for two sh:path values keeps both declared. It judges the value nodes of the shape (the focus node without a path): the
    ID of a finding is the focus node, KEY and VALUE are those of the value node's property that is not allowed."""
    allowed = {ID: [] for ID, term in zip(rows["sh:closed"]["ID"], _terms(rows["sh:closed"])) if term.toPython() is True}
    for ID, head in _each(rows, "sh:ignoredProperties", "ID", "REF"):
        if ID in allowed:
            allowed[ID] += [local_key(_name(item)) for item in _rdf_list(value, head)]
    paths = defaultdict(list)
    for ID, path, kind in _each(rows, "sh:path", "ID", "TEXT", "rdf_value_kind"):
        paths[ID] += [local_key(path)] if kind == "iri" else []
    for ID, property_shape in _each(rows, "sh:property", "ID", "REF"):
        if ID in allowed:
            allowed[ID] += paths[property_shape]
    return allowed


def _sparql_rules(rows, value, shapes, headers, messages):
    """sh:sparql constraints, as in ``_rules``. params carries everything an engine needs to run
    the query without rdflib:

        {"select":   SELECT text ($this kept, $PATH filled in as the shape's sh:path),
         "prefixes": resolved "PREFIX ..." header lines (sh:prefixes → sh:declare)}

    The sparql node's own sh:message overrides the shape's, and the node joins the lineage: its sh:deactivated switches it
    off. A constraint whose query reads a variable that has no value here is not evaluated: $currentShape, $shapesGraph
    (pyshacl has only the first), $PATH without a sh:path."""
    selects, paths = _first(rows, "sh:select"), _first(rows, "sh:path", "REF")
    for row, ID, query in _each(rows, "sh:sparql", "row", "ID", "REF"):
        if ID not in shapes or query not in selects:
            continue
        select = selects[query]
        if ID in paths:
            select = re.sub(r"[$?]PATH\b", lambda _: _sparql_path(value, paths[ID]), select)
        about = _name(query), messages.get(query)
        unbound = sorted(set(re.findall(r"[$?](currentShape|shapesGraph|PATH)\b", NOT_CODE.sub("", select))))
        for name in unbound:
            drop = None if name == "currentShape" else row
            yield ID, "sh:sparql", None, f"sh:sparql with ${name} not evaluated", drop, *about
        if not unbound:
            yield ID, "sh:sparql", {"select": select, "prefixes": headers.get(query, "")}, None, None, *about


NOT_CODE = re.compile(r"""<[^<>\s]*>|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|#.*""")   # the IRIs, texts and comments of a query


def _sparql_path(value, path):
    """A sh:path that ``_resolve_path`` reads as the SPARQL property path $PATH stands for: an IRI, or any other
    form in brackets."""
    if not path.startswith("_:"):
        return f"<{path}>"
    if (step := value(path, "sh:inversePath")) is not None:
        return f"(^{_sparql_path(value, step)})"
    alternative = value(path, "sh:alternativePath")
    steps = [_sparql_path(value, step) for step in _rdf_list(value, path if alternative is None else alternative)]
    return f"({('/' if alternative is None else '|').join(steps)})"


def _messages(rows):
    """ID → every sh:message of it, sorted and joined by a newline (pyshacl reports each one)."""
    found = defaultdict(list)
    for ID, text in sorted(_each(rows, "sh:message", "ID", "TEXT")):
        found[ID].append(text)
    return {ID: "\n".join(texts) for ID, texts in found.items()}


def _headers(rows):
    """ID → the ``PREFIX`` header of a SPARQL-based node (a sh:sparql constraint or a
    SPARQL target): the sh:declare entries of its sh:prefixes, sorted by prefix —
    the declarations are blank nodes, and the header must not change between
    compiles of the same files."""
    prefixes, iris = _first(rows, "sh:prefix"), _first(rows, "sh:namespace")
    declared, found = defaultdict(set), defaultdict(set)
    for ID, declaration in _each(rows, "sh:declare", "ID", "REF"):
        declared[ID].add(f"PREFIX {prefixes.get(declaration)}: <{iris.get(declaration)}>\n")
    for ID, ontology in _each(rows, "sh:prefixes", "ID", "REF"):
        found[ID] |= declared[ontology]
    return {ID: "".join(sorted(lines)) for ID, lines in found.items()}


def _operators(visits, rules, skipped, IDs):
    """The rows of the operators: sh:or / sh:and / sh:xone / sh:not, sh:node, and the own property shapes of a shape
    with a path. Their params are the *rules* of the members, as nested row dicts. → (visit, first member, row) of those that
    are a rule of their own; *skipped* gets the operators that are left out.

    A logical member the IR cannot express (not one of the *IDs* of the table, a component no engine implements anywhere in
    it, or a part of it already skipped) makes the operator undecidable: the row is dropped and named — never judged on a
    partial member, which would fire on every focus node. So is a sh:node target with nothing left but skipped parts, which
    would conform on every node. Decided at compile time, whatever is switched off later."""
    members = visits[visits["into"] == visits["visit"]]
    if members.empty:
        return []
    around = {visit["visit"]: visit for visit in visits[visits["visit"].isin(members["up"])].to_dict("records")}
    operators = defaultdict(list)   # (visit, row of the table) → its members
    for member in members.to_dict("records"):
        operators[member["up"], member["row"]].append(member)
    held, lost = defaultdict(list), defaultdict(list)   # by ``into``: its rows, the drops of its skipped parts
    for rule in rules.to_dict("records"):
        held[rule["into"]].append((rule["visit"], rule["visit"], _row(rule, rule["component"], rule["params"])))
    for into, *_, drop in skipped:
        lost[into].append(drop)

    for (up, row), members in reversed(operators.items()):   # the innermost first
        shape, component, name = around[up], members[0]["component"], members[0]["shape_id"]
        nested = [[rule for *_, rule in sorted(held[member["visit"]], key=lambda rule: rule[:2])] for member in members]
        drops = [drop for member in members for drop in lost[member["visit"]]]
        lost[shape["into"]] += drops
        reasons, stops = [], False
        if component == "sh:property":
            component, name, nested = "sh:node" if shape["judged"] else "sh:property", shape["shape_id"], [sum(nested, [])]
            if not nested[0]:
                continue
        elif component != "sh:node":
            reasons = [f"{component} member {member['shape_id']} {reason}" for member, rows in zip(members, nested)
                       if (reason := _inexpressible(member["ID"] in IDs, rows, lost[member["visit"]]))]
            # a malformed part in any member, or a reference back: pyshacl's graph loses the operator too
            stops = any(drop is not None for drop in drops) or any(member["stop"] == CYCLE for member in members)
        elif drops and not nested[0]:
            # pyshacl drops it too when nothing is left for it either (only malformed parts)
            reasons, stops = [f"sh:node target {name} not evaluated"], None not in drops
        if not reasons and shape["mixed"]:
            reasons = [component + MIXED_KEYS]
        for reason in reasons:
            skipped.append((shape["into"], shape["shapes"], f"{shape['shape_id']}: {reason}", row if stops else None))
            lost[shape["into"]].append(row if stops else None)
        if not reasons:
            params = _NESTED[component][1]({"shape": split_iri(name)[1]}, nested)
            held[shape["into"]].append((up, members[0]["visit"], _row(shape, component, params)))
    return held[-1]


def _row(rule, component, params):
    """An IR row as a dict: *component* and *params* of the visit or *rule*."""
    row = {column: rule[column] for column in ("shape_id", "shapes", "target_on", "target_by", "path", "steps",
                                               "severity", "message", "name", "description")}
    if rule["path"] is None and rule["focus_path"] is not None:
        row["focus_path"] = rule["focus_path"]
    return {**row, "component": component, "params": params}


def _inexpressible(is_shape, rows, left_out):
    """Why a logical member cannot be judged: it has no shape triples (a bare
    IRI in the list), a component no engine implements sits anywhere in its *rows*, or
    a part of it was *left_out*."""
    if not is_shape:
        return "has no shape — not evaluated"
    if unknown := sorted(_components_in(rows) - KNOWN_COMPONENTS):
        return f"uses {', '.join(unknown)} — not evaluated"
    return "holds a part that was not evaluated" if left_out else None


# the components that run on alternatives of different KEYs: they do not compare a VALUE
_OF_ANY_KEYS = {"sh:minCount", "sh:maxCount", "sh:sparql", "sh:closed"}
MIXED_KEYS = " on alternatives of different KEYs not evaluated"


def _resolve_path(value, path):
    """sh:path → (KEY, steps). The KEY is the one its findings name: the first of the path, which is a
    KEY of the object in ID (of several alternatives the first that is not inverse). *steps* is ``()``
    when the path is this KEY and nothing more, else its ``_alternatives``. Without any → (None, ()).
    *path* is the REF of the sh:path, *value* gives the REF of the first VALUE: (ID, KEY) → REF or None."""
    alternatives = _alternatives(value, path)
    if not alternatives:
        return None, ()
    key, _ = min((steps[0] for steps in alternatives), key=lambda step: step[1])
    return key, () if alternatives == (((key, False),),) else alternatives


def _alternatives(value, path, around=()):
    """A sh:path as the ways it leads from an object to its values, each a tuple of ``(KEY, inverse)``
    steps: ``( assoc rdf:type )`` → ``(((assoc, False), ("Type", False)),)``. An inverse step goes from a
    VALUE to the IDs that have it. Alternatives that are one KEY in several namespaces are one way.
    ``()``: no path, one without a fixed number of steps, or a malformed one, such as a path that is
    also one of those *around* it."""
    if path is None or path.startswith('"') or path in around:
        return ()
    if not path.startswith("_:"):
        return (((local_key(path), False),),)
    walk = lambda step: _alternatives(value, step, (*around, path))  # noqa: E731
    if (inverse := value(path, "sh:inversePath")) is not None:
        return tuple(tuple((key, not back) for key, back in reversed(steps)) for steps in walk(inverse))
    if (members := value(path, "sh:alternativePath")) is not None:
        ways = [walk(way) for way in _rdf_list(value, members)]
        return tuple(dict.fromkeys(sum(ways, ()))) if all(ways) else ()
    if value(path, "rdf:first") is not None:   # a sequence, of two or more
        steps = [walk(step) for step in _rdf_list(value, path)]
        return tuple(sum(ways, ()) for ways in product(*steps)) if len(steps) > 1 else ()
    return ()


def _rdf_list(value, head):
    """The REFs of the members of the RDF list *head*."""
    return [value(ID, "rdf:first") for ID in _list_nodes(value, head)]


def _list_nodes(value, head):
    """The IDs of the RDF list *head* that hold a member, of an endless one each once."""
    IDs = {}
    while head and head not in IDs:
        IDs[head] = value(head, "rdf:first") is not None
        head = value(head, "rdf:rest")
    return [ID for ID, holds in IDs.items() if holds]


def path_key(rule):
    """The KEY the engines keep the values of *rule*'s path under: its ``path``, or the whole path as
    text when it has steps: ``Model.DependentOn/Model.profile``, ``^Terminal.ConductingEquipment``, ``A|B``."""
    if not rule.steps:
        return rule.path
    return "|".join("/".join("^" * inverse + key for key, inverse in steps) for steps in rule.steps)


def target_class(rule):
    """The class whose instances are *rule*'s focus nodes: its target class, or for any other target the name
    (no IRI of a class has a space) an engine gives its focus nodes."""
    return rule.target_on if rule.target_by == "Type" else f"{rule.target_by} {rule.target_on}"


def path_steps(rules):
    """The paths with steps among *rules*, each once, as rows (PATH: its ``path_key``, WAY: a number for each
    alternative, STEP, LAST: whether it is the last step, KEY, INVERSE). An engine follows all of them
    together, one join per step, and keeps the values as rows under the KEY PATH: every rule then
    reads one KEY."""
    ways = [(path, steps) for path, alternatives in {path_key(rule): rule.steps for rule in rules if rule.steps}.items()
            for steps in alternatives]
    return [(path, way, step, step == len(steps) - 1, key, inverse)
            for way, (path, steps) in enumerate(ways) for step, (key, inverse) in enumerate(steps)]


# KEY of a shape → its params in the IR, from the VALUE (an rdflib term), the value of the KEY it depends on
# (``_BESIDE``) and the terms of a list by its head. The KEYs are the component names of the IR: they match the
# VIOLATION_TYPE values in shacl_report._COMPONENT_MAP so IR rows, engine
# output and pyshacl output all speak the same vocabulary. None for a value
# the IR cannot express: that one constraint is skipped.
_PARAMETERS = {
    "sh:minCount": lambda value, other, items: int(value),
    "sh:maxCount": lambda value, other, items: int(value),
    "sh:datatype": lambda value, other, items: f"xsd:{split_iri(value)[1]}",
    "sh:class": lambda value, other, items: local_value(value, CLASS),
    "sh:minInclusive": lambda value, other, items: _bound(value),
    "sh:maxInclusive": lambda value, other, items: _bound(value),
    "sh:minExclusive": lambda value, other, items: _bound(value),
    "sh:maxExclusive": lambda value, other, items: _bound(value),
    "sh:pattern": lambda value, flags, items: _regex(value, flags),
    "sh:minLength": lambda value, other, items: int(value),
    "sh:maxLength": lambda value, other, items: int(value),
    "sh:nodeKind": lambda value, other, items: _NODE_KINDS.get(split_iri(value)[1]),
    "sh:hasValue": lambda value, other, items: value,
    "sh:in": lambda value, other, items: items(value),
    "sh:equals": lambda value, other, items: local_key(value),
    "sh:disjoint": lambda value, other, items: local_key(value),
    # the path operand's value space when the shape declares a sh:datatype beside the pair
    "sh:lessThan": lambda value, datatype, items: pair_params(local_key(value), datatype),
    "sh:lessThanOrEquals": lambda value, datatype, items: pair_params(local_key(value), datatype),
}
_BESIDE = {"sh:pattern": "sh:flags", "sh:lessThan": "sh:datatype", "sh:lessThanOrEquals": "sh:datatype"}


# sh:nodeKind → the kind of VALUE that has it. No VALUE is a blank node (the N-Quads parser reads one as
# an ID), so sh:BlankNode is not evaluated
_NODE_KINDS = {"IRI": "IRI", "BlankNodeOrIRI": "IRI", "Literal": "Literal", "BlankNodeOrLiteral": "Literal"}


def _always_conforms(KEY, VALUE):
    """sh:nodeKind sh:IRIOrLiteral: every VALUE is one of the two, so the constraint gives no row."""
    return KEY == "sh:nodeKind" and VALUE == SH_NS + "IRIOrLiteral"


# components that judge each value node on its own: on a shape without a path the value
# node is the focus node; the counts and the property pairs need a path
NODE_LEVEL = {"sh:datatype", "sh:class", "sh:minInclusive", "sh:maxInclusive", "sh:minExclusive", "sh:maxExclusive",
              "sh:pattern", "sh:minLength", "sh:maxLength", "sh:nodeKind", "sh:hasValue", "sh:in"}


def _bound(value):
    """A range bound as the engines compare it: the float of a number (INF beyond its range), the (space,
    lexical form) pair of a date or dateTime, else None — a string, an xsd:time or
    a bound value_space.bound_space rejects."""
    typed = bound_space(value)
    return float(typed[1]) if typed and typed[0] == "number" else typed


def _regex(pattern, flags):
    """sh:pattern + sh:flags → one regex text: q quotes the pattern, i m s become
    an inline (?ims) prefix (Python re, Rust regex and RE2 all read it)."""
    flags = str(flags or "")
    pattern = re.escape(str(pattern)) if "q" in flags else str(pattern)
    inline = "".join(flag for flag in "ims" if flag in flags)
    return f"(?{inline}){pattern}" if inline else pattern


_LISTS = ("sh:or", "sh:and", "sh:xone")   # their value is a list of shapes
_LINKS = ("rdf:first", "rdf:rest", "sh:inversePath", "sh:alternativePath", "sh:zeroOrMorePath", "sh:oneOrMorePath",
          "sh:zeroOrOnePath")   # what lists and paths are made of

# parameters a shape declares at most once (pyshacl refuses a second), with what one
# value is called in the skip reason — every other parameter is one constraint per value
_SINGLE = {**dict.fromkeys(("sh:path", "sh:minCount", "sh:maxCount", "sh:datatype", "sh:nodeKind", "sh:minLength",
                            "sh:maxLength", "sh:closed", "sh:deactivated", "sh:uniqueLang", "sh:qualifiedMinCount",
                            "sh:qualifiedMaxCount"), "values"),
           "sh:in": "lists", "sh:languageIn": "lists"}


def is_literal(term):
    """An rdflib ``Literal``, a sh:in / sh:hasValue member among them; a schema enumeration
    value is a plain name or IRI."""
    return type(term).__name__ == "Literal"


def _count(value):
    return (is_literal(value) and str(value.datatype) == XSD_NS + "integer"
            and type(value.value) is int and value.value >= 0)


# parameter → (what each of its values must be, what the skip reason calls it), the
# SHACL rule: pyshacl refuses the whole shapes graph for a non-literal sh:deactivated
# or a count or length of another kind, and fails its run on a non-literal range bound
_VALUES = {"sh:deactivated": (is_literal, "a literal"),
           **dict.fromkeys(("sh:minInclusive", "sh:maxInclusive", "sh:minExclusive", "sh:maxExclusive", "sh:pattern"),
                           (is_literal, "a literal")),
           **dict.fromkeys(("sh:minCount", "sh:maxCount", "sh:minLength", "sh:maxLength"),
                           (_count, "a non-negative xsd:integer"))}


# SHACL terms no engine implements — kept as rows (params None) so the run
# metadata names them; pyshacl covers them
_UNKNOWN_TERMS = ["sh:qualifiedValueShape", "sh:qualifiedMinCount", "sh:qualifiedMaxCount", "sh:uniqueLang", "sh:languageIn"]


KNOWN_COMPONENTS = {
    "sh:minCount", "sh:maxCount", "sh:datatype", "sh:class", "sh:minInclusive",
    "sh:maxInclusive", "sh:minExclusive", "sh:maxExclusive", "sh:pattern",
    "sh:minLength", "sh:maxLength", "sh:nodeKind", "sh:hasValue", "sh:in",
    "sh:equals", "sh:disjoint", "sh:lessThan", "sh:lessThanOrEquals", "sh:node",
    "sh:closed", "sh:sparql", "sh:or", "sh:and", "sh:xone", "sh:not",
    "sh:property",      # a property shape's own property shapes, reported on its value nodes
    "triplets:range",   # schema references: the target's ANY type in the allowed
                        # set; a target without a Type row is left to
                        # triplets:missing, one typed with no known class is not judged
    "triplets:missing",  # schema references: the target has no Type row in the data
}


def focus_kind(rule, value_types):
    """The :data:`~triplets.iri.TERM_KINDS` kind of *rule*'s focus nodes in the form the
    engines' ``focus`` gives them: a ``sh:targetObjectsOf`` VALUE that is not a name
    (``holds_names``) of its KEY's kind, any other focus a ``reference`` — an ID, or the
    IRI a name stands for. A literal sh:targetNode and a SPARQL target give no rule
    without a path (``_targets`` *unknown*)."""
    if rule.target_by == "VALUE" and not holds_names(rule.target_on, value_types):
        return value_types.get(rule.target_on)
    return REFERENCE


# the engines' message of a finding whose shape has no sh:message
MESSAGES = {
    "sh:minCount": "{path} occurs fewer than {params} time(s)",
    "sh:maxCount": "{path} occurs more than {params} time(s)",
    "sh:datatype": "value is not a valid {params}",
    "triplets:lexicalForm": "lexical form is narrower than the declared {params} (e.g. integer form for a float)",
    "sh:pattern": "value does not match pattern '{params}'",
    "sh:minLength": "value is shorter than {params} characters",
    "sh:maxLength": "value is longer than {params} characters",
    "sh:minInclusive": "value is less than the minimum {bound}",
    "sh:maxInclusive": "value is greater than the maximum {bound}",
    "sh:minExclusive": "value is not greater than the exclusive minimum {bound}",
    "sh:maxExclusive": "value is not less than the exclusive maximum {bound}",
    "sh:in": "value is not one of {params}",
    "sh:hasValue": "{path} does not have required value '{params}'",
    "sh:class": "referenced object is not of class {params}",
    "sh:nodeKind": "value is not of node kind sh:{params}",
    "sh:equals": "{path} does not equal {params}",
    "sh:disjoint": "{path} shares a value with {params}",
    "sh:lessThan": "{path} is not less than {other}",
    "sh:lessThanOrEquals": "{path} is not less than or equal to {other}",
    "sh:closed": "property of an object at {path} is not allowed on a closed shape",
    "sh:or": "no sh:or alternative is satisfied",
    "sh:and": "not every sh:and member is satisfied",
    "sh:xone": "not exactly one sh:xone alternative is satisfied",
    "sh:not": "value conforms to the negated shape",
    "sh:node": "value does not conform to shape {params[shape]}",
    "sh:sparql": "sparql constraint violated",
    "triplets:range": "reference target is not one of {params}",
    "triplets:missing": "referenced object not found in the data",
}
# … of a rule without a path, where it judges the focus node itself
_NODE_MESSAGES = {
    "sh:closed": "property is not allowed on a closed shape",
    "sh:hasValue": "node is not '{params}'",
    "sh:not": "node conforms to the negated shape",
    "sh:node": "node does not conform to shape {params[shape]}",
}


def message(rule, component=None, **words):
    """The MESSAGE of *rule*'s findings: its shape's own sh:message, else the engines'
    (``MESSAGES``); a *component* other than the rule's is always worded by the engines.
    *words* replace the rule's own (sh:in: its members as the VALUEs they are on the path)."""
    if rule.message and component is None:
        return rule.message
    texts = MESSAGES if rule.path is not None else {**MESSAGES, **_NODE_MESSAGES}
    return texts[component or rule.component].format(
        **{"path": path_key(rule), "params": rule.params, "bound": range_bound(rule.params)[1],
           "other": pair_operands(rule.params)[0], **words})


def _on_focus_path(rule):
    """*rule* as a rule on its ``focus_path`` (a row without a path below a property shape's
    sh:node or logical operator judges each value node of that path, read as that path
    reads it), else *rule*."""
    focus_path = getattr(rule, "focus_path", None) if rule.path is None else None
    if focus_path is None:
        return rule
    path, steps = focus_path
    return SimpleNamespace(**{**vars(rule), "path": path, "steps": steps})


def _last_steps(path, steps):
    """The (KEY, inverse) of each step that gives value nodes of a path (``_resolve_path``)."""
    return {alternative[-1] for alternative in steps} or {(path, False)}


def last_step(path, steps):
    """The (KEY, inverse) of the step that gives the value nodes of a path (``_resolve_path``),
    None when its alternatives end in different ones."""
    last = _last_steps(path, steps)
    return last.pop() if len(last) == 1 else None


def path_kind(rule, value_types):
    """The :data:`~triplets.iri.TERM_KINDS` kind of *rule*'s value nodes, by the ``last_step`` of its path:
    ``class`` under ``rdf:type``, ``reference`` for an inverse step (the subjects), else the KEY's
    schema entry type; None for a KEY the schema lacks.
    Without a path the value node is the focus node (``focus_kind``), or a value node of
    the enclosing property shape's path (``focus_path``)."""
    rule = _on_focus_path(rule)
    if rule.path is None:
        return focus_kind(rule, value_types)
    key, inverse = last_step(rule.path, rule.steps)
    return REFERENCE if inverse else CLASS if key == TYPE_KEY else value_types.get(key)


def judges_texts(rule, value_types):
    """Whether the schema makes every value node of *rule* a text (the VALUE of an Attribute KEY, for
    each alternative of its path). A text has no properties: it conforms to sh:closed, also when it
    is equal to the ID of an object."""
    rule = _on_focus_path(rule)
    if rule.path is None:
        return focus_kind(rule, value_types) == LITERAL
    return all(not inverse and value_types.get(key) == LITERAL for key, inverse in _last_steps(rule.path, rule.steps))


def path_prefix(rule, value_prefixes):
    """The ``iri.value_prefixes`` entry of the KEY whose VALUEs *rule*'s value nodes are (the
    ``last_step`` of its path, None for an inverse or ``rdf:type`` step); without a path, that of a
    ``sh:targetObjectsOf`` KEY (the IRI of a name passes it unchanged); None otherwise.
    Below a property shape, that of its path (``focus_path``)."""
    rule = _on_focus_path(rule)
    if rule.path is None:
        return value_prefixes.get(rule.target_on) if rule.target_by == "VALUE" else None
    key, inverse = last_step(rule.path, rule.steps)
    return None if inverse or key == TYPE_KEY else value_prefixes.get(key)


def value_text(rule, value_types, value_prefixes):
    """How sh:pattern, sh:minLength and sh:maxLength read *rule*'s value nodes: as SHACL
    ``str($value)``, the term the N-Quads export writes (``iri.absolute_value``'s branch
    order) → ``(kind, prefix)``. With a *prefix*: the prefix + the text, an absolute text
    as is, escaped (``iri.encode_iri``). Else by *kind*: ``literal`` — the stored text;
    ``class`` / ``enum`` — ``iri.absolute_name``; ``reference`` — ``iri.absolute_id``;
    None (a KEY the schema lacks) — ``iri.absolute_id`` of an absolute IRI or a canonical
    UUID (``iri.UUID_RE``), any other text as it is. A parsed ``rdf:ID="_x"`` and
    ``rdf:about="urn:uuid:x"`` are the same ID, so both read as ``urn:uuid:x``."""
    prefix = path_prefix(rule, value_prefixes)
    kind = value_kind(path_kind(rule, value_types), prefix)
    return kind, (prefix if prefix and kind in (ENUM, REFERENCE) else None)


def name_key(rule):
    """The KEY whose VALUEs *rule*'s value nodes are, when they are no objects:
    that of the ``last_step`` of the path, without a path the ``sh:targetObjectsOf`` KEY; below a
    property shape, that of its path (``focus_path``)."""
    rule = _on_focus_path(rule)
    return rule.target_on if rule.path is None else last_step(rule.path, rule.steps)[0]


def value_node_kind(rule, value_types):
    """sh:nodeKind: ``"iri"`` or ``"literal"`` for every value node of *rule* when its
    ``path_kind`` decides it, else None (a KEY the schema lacks: the value form decides).
    Only a ``literal`` kind is a literal: the types under ``rdf:type``, the subjects of an inverse
    step and the values of an Association or Enumeration KEY are IRIs."""
    kind = path_kind(rule, value_types)
    return None if kind is None else LITERAL if kind == LITERAL else "iri"


NO_TEXT = "a^"   # a pattern no text matches, in Python re, Rust regex and RE2 alike


def datatype_spec(rule, value_types, lexical=True):
    """sh:datatype's :func:`~triplets.validation.value_space.datatype_patterns` for *rule*;
    on IRI focus nodes of a rule without a path (``value_node_kind``) a valid pattern no
    text matches — an IRI is no literal, no datatype holds for it. Below a property shape,
    as on its path (``focus_path``)."""
    rule = _on_focus_path(rule)
    if rule.path is None and value_node_kind(rule, value_types) == "iri":
        return NO_TEXT, None
    return datatype_patterns(rule.params, lexical)


def member_values(members, kind, namespaces, undefined_namespace, value_prefix=None):
    """sh:in / sh:hasValue members → the VALUE texts they are on a path of *kind*
    (``path_kind``): an IRI member on a class path is its name, whatever its namespace,
    as ``sh:targetClass`` / ``sh:class`` match classes (pyshacl compares the IRIs);
    an enumeration value or node is the local VALUE of that kind
    (:func:`~triplets.iri.local_value`) when that VALUE stands for exactly this IRI
    (:func:`~triplets.iri.absolute_value` — an enumeration value in its schema
    namespace, a ``urn:uuid:`` node), else the whole IRI, which only a VALUE holding
    the IRI matches; a literal member (:func:`is_literal`, also when its text reads as
    an IRI), and every member on a literal path, is its text.
    Without a kind (an undefined KEY) an IRI member is its guessed local VALUE
    and the engines compare the values' local forms. *value_prefix* is the path KEY's
    (:func:`path_prefix`): a namespace stands for its values; ``""`` means the values
    are schema names, so an IRI member is its local name, whatever its namespace (the
    NC ``PropertyReference`` lists spell one property in several CIM namespaces)."""
    kind = value_kind(kind, value_prefix)

    def value(member):
        iri = str(member)
        if is_literal(member) or not is_iri(iri) or kind == LITERAL:
            return iri
        if kind is None:
            return local_value(iri)
        if kind == CLASS or value_prefix == "":    # a name, whatever its namespace
            return local_value(iri, kind)
        text = local_value(iri, kind)
        if value_prefix and kind in (ENUM, REFERENCE):
            same = absolute_name(text, undefined_namespace=value_prefix) == iri
        else:
            same = absolute_value(None, text, namespaces, kind=kind, undefined_namespace=undefined_namespace)[1] == iri
        return text if same else iri
    return [value(member) for member in members]


def rule_members(rule, context, members):
    """(path kind, the *members* as the VALUE texts they are on *rule*'s path) —
    :func:`member_values` with the schema lookups of an engine's *context*."""
    kind = path_kind(rule, context.value_types)
    return kind, member_values(members, kind, context.namespaces, context.undefined_namespace,
                               path_prefix(rule, context.value_prefixes))


def number_members(rule, context, members):
    """The numbers among the sh:in / sh:hasValue *members*, as floats, when the schema gives the KEY
    of *rule*'s value nodes a number type (``value_space.key_space``), else []. A VALUE conforms when
    its text is a member (``rule_members``) or its number is one of these. NaN equals no number, and a member beyond the
    range of a float is not INF: only its own text is equal to it."""
    if (path_kind(rule, context.value_types) != LITERAL
            or key_space(name_key(rule), context.entries, context.prefixes) != "number"):
        return []
    bounds = [(_bound(member), member.value) for member in members if is_literal(member)]
    return [bound for bound, number in bounds if isinstance(bound, float) and (isfinite(bound) or bound == number)]
