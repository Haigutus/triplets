"""Compile SHACL shapes once into an engine-agnostic IR (constraint table).

rdflib is the definitive shapes parser: shapes are parsed exactly once into
``CompiledShapes`` — the shapes graph (consumed by the pyshacl reference
engine) plus a flat constraint table (consumed by the pandas/polars/duckdb
executors; only their SPARQL can need rdflib). Compilation is cached by content hash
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

from dataclasses import dataclass, field, replace
from functools import cache, partial
from itertools import product
from math import isfinite
from types import SimpleNamespace

import pandas

from .._caches import register_cache
from .._registry import require
from ..iri import (CLASS, ENUM, LITERAL, REFERENCE, SH_NS, TYPE_KEY, XSD_NS, absolute_name, absolute_value, decode_iri,
                   is_absolute, is_iri, local_id, local_key, local_value, split_iri, value_kind)
from .value_space import bound_space, datatype_patterns, key_space, pair_operands, pair_params, range_bound

logger = logging.getLogger(__name__)

IR_COLUMNS = ["shape_id", "shapes", "target_on", "target_by", "path", "steps",
              "component", "params", "severity", "message", "name", "description"]


class _Terms:
    """The terms of the SHACL namespace, each made once: ``SH.path``, ``SH["in"]``."""

    def __getattr__(self, name):   # only for a term that is not made yet
        if name.startswith("__"):
            raise AttributeError(name)
        import rdflib

        setattr(self, name, rdflib.URIRef(SH_NS + name))
        return getattr(self, name)

    def __getitem__(self, name):
        return getattr(self, name)

    def __contains__(self, term):
        return term.startswith(SH_NS)


SH = _Terms()

_SHAPE_FORMATS = {".ttl": "turtle", ".rdf": "xml", ".xml": "xml", ".nt": "nt", ".jsonld": "json-ld"}


@dataclass
class CompiledShapes:
    """Shapes compiled once, shared by all validation engines."""

    graph: object                 # rdflib.Graph — what pyshacl consumes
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
        if base.graph is None:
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
        if base.graph is None:
            return self
        if engine_name not in base._runnable:
            unusable = _unusable_patterns(base, engine_name, pattern_error)
            base._runnable[engine_name] = (_compiled(base.graph, base.hash, base.sources, unusable) if unusable
                                           else base)
        return base._runnable[engine_name].active(self.deactivated)


_COMPILE_CACHE: dict = register_cache({})  # (content hash, file names) → CompiledShapes
_GRAPH_CACHE: dict = register_cache({})    # file content digest → parsed rdflib.Graph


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


def _compiled(graph, content, sources, unusable=None):
    """The compile of a shapes *graph*; *unusable*: ``parse_ir``'s."""
    skipped = set()
    ir = parse_ir(graph, skipped, unusable)
    stats = _shape_stats(graph, ir, skipped)
    logger.debug("compiled %d constraint rows from %d shape triples", len(ir), len(graph))
    if stats["unknown_components"]:
        logger.info("IR contains components no vectorized engine implements yet: %s", ", ".join(stats["unknown_components"]))
    return CompiledShapes(graph=graph, ir=ir, hash=content, sources=sources, stats=stats,
                          deactivated=_declared_deactivated(graph), _skipped=frozenset(skipped))


def _unusable_patterns(compiled, engine_name, pattern_error):
    """{sh:pattern triple of the shapes graph: the skip reason} for each one the engine cannot run
    (``CompiledShapes.runnable``)."""
    nested = {inner["params"] for row in compiled.ir.to_dict("records") for member in _nested(row["component"], row["params"])
              for inner in every_row(member) if inner["component"] == "sh:pattern"}
    errors, unusable = {}, {}
    for shape, pattern in compiled.graph.subject_objects(SH.pattern):
        flags = str(compiled.graph.value(shape, SH.flags) or "")
        regex = _regex(pattern, flags)
        if (regex, flags) not in errors:
            errors[regex, flags] = pattern_error(regex, regex in nested, flags)
        if errors[regex, flags]:
            unusable[shape, SH.pattern, pattern] = (f"{shape}: the sh:pattern value {pattern} is not a regular expression "
                                                    f"the {engine_name} engine can run ({errors[regex, flags]})")
    return unusable


def regex_error(run, *args):
    """Why ``run(*args)`` rejects a regex (the first line of its error), None when it takes it."""
    try:
        run(*args)
    except Exception as error:                            # noqa: BLE001 — every regex engine has its own type
        return str(error).splitlines()[0]
    return None


def _shape_stats(graph, ir, skipped, off=frozenset()):
    """Coverage facts for the report metadata: shape/constraint counts plus
    what the vectorized engines skip (parse_ir's *skipped* entries as data —
    the pyshacl reference engine covers everything but the malformed shapes, so
    shacl.validate() reports for it only ``malformed_shapes``: the entries of
    what its graph loses). *off*: the shapes switched off."""
    import rdflib

    return {
        "node_shapes": sum(1 for shape in graph.subjects(rdflib.RDF.type, SH.NodeShape) if str(shape) not in off),
        "constraints": len(_distinct(ir)),
        "skipped_shapes": sorted({text for _, text, _ in skipped}),
        "malformed_shapes": sorted({text for _, text, drop in skipped if drop is not None}),
        "unknown_components": _unknown_components(ir),
    }


def _unknown_components(ir):
    nested = ir.loc[ir["component"].isin(_NESTED)]
    return sorted({*ir["component"], *_components_in(nested.to_dict("records"))} - KNOWN_COMPONENTS)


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


def _declared_deactivated(graph):
    """Shape ids the graph marks sh:deactivated, as pyshacl reads the flag:
    bool(literal.value) — true, a non-empty plain literal (so a plain "false")
    or a non-zero number deactivates; "false"^^xsd:boolean and an ill-typed
    literal (no value) do not. A non-literal or a second value makes the shape
    malformed: the compile skips it (_malformed)."""
    import rdflib

    off = set()
    for shape in set(graph.subjects(SH.deactivated)):
        flags = set(graph.objects(shape, SH.deactivated))
        if len(flags) == 1 and isinstance(flag := flags.pop(), rdflib.Literal) and bool(flag.value):
            off.add(str(shape))
    return frozenset(off)


def _term(shape_id):
    """A shape id (``shape_id`` / ``shapes`` string form) → its rdflib term."""
    import rdflib
    return rdflib.URIRef(shape_id) if is_absolute(shape_id) else rdflib.BNode(shape_id)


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
    unknown = sorted(shape for shape in off if (_term(shape), None, None) not in base.graph)
    if unknown:
        logger.warning("deactivated_shapes names no shape in the shapes graph: %s", ", ".join(unknown))
    ir = base.ir.loc[base.ir["shapes"].map(off.isdisjoint)].reset_index(drop=True)
    ir["params"] = pandas.Series([_prune(component, params, off) for component, params in zip(ir["component"], ir["params"])],
                                 index=ir.index, dtype=object)   # object: the members keep their term kind
    skipped = frozenset(entry for entry in base._skipped if off.isdisjoint(entry[0]))
    return CompiledShapes(graph=base.graph, ir=ir, hash=base.hash,
                          sources=base.sources, language=base.language,
                          stats=_shape_stats(base.graph, ir, skipped, off), deactivated=off, base=base,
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
    at compile time (``_logical_rows``). The same object when there is none. What only the data can
    tell is left out in the run (``evaluable_rows`` in the pandas engine, which runs every sh:sparql)."""
    schema = (frozenset(value_types.items()), frozenset(value_prefixes.items()))
    if schema not in compiled._evaluable:
        ir, skipped = evaluable_rows(compiled.ir, value_types, value_prefixes)
        if skipped:
            skipped |= compiled._skipped
            compiled._evaluable[schema] = replace(
                compiled, ir=ir, stats=_shape_stats(compiled.graph, ir, skipped, compiled.deactivated),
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
        _skip(skipped, row["shapes"], f"{row['shape_id']}: sh:path step {step} not evaluated")
        return None
    if component == "sh:sparql":
        if not _on_values(row, focus, value_types, value_prefixes, gives_texts):
            return row
        _skip(skipped, row["shapes"], f"{row['shape_id']}: {SPARQL_ON_VALUES}")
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
    for reason in reasons:
        _skip(skipped, row["shapes"], reason)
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
    """str/path | list of paths | rdflib.Graph → one rdflib.Graph of shapes.

    Each file is parsed once per content (cached) — different shape unions
    sharing member files (the NC per-area unions) reuse the parsed graphs.
    The union is always a FRESH graph: cached graphs are never handed out,
    because pyshacl (advanced=True) may mutate the shapes graph it receives.
    Cached bnode labels shared across unions are a feature — sh:sourceShape
    labels stay stable for the same shape file everywhere."""
    import rdflib

    if isinstance(shapes, rdflib.Graph):
        return shapes

    graph = rdflib.Graph()
    for path in _paths(shapes):
        cached = _parsed_graph(path)
        for triple in cached:
            graph.add(triple)
        for prefix, namespace in cached.namespaces():
            graph.bind(prefix, namespace)
    return graph


def _parsed_graph(path):
    """The file's parsed graph, cached by content digest (path-independent)."""
    import rdflib

    key = _file_digest(path)
    if key not in _GRAPH_CACHE:
        suffix = str(path)[str(path).rfind("."):].lower()
        graph = rdflib.Graph()
        graph.parse(str(path), format=_SHAPE_FORMATS.get(suffix, "turtle"))
        _GRAPH_CACHE[key] = graph
    return _GRAPH_CACHE[key]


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


# ── shapes graph → constraint table ──────────────────────────────────────────

class _ShapeIndex:
    """The triples of a shapes *graph* in two dicts, with the lookups of ``rdflib.Graph`` that the
    compile uses: it makes many of them for each triple, and one in the dicts is much faster than in the graph."""

    def __init__(self, graph):
        self.namespace_manager = graph.namespace_manager
        self.values = {}      # ID → KEY → VALUEs
        self.ids = {}         # KEY → VALUE → IDs
        self.malformed = cache(partial(_malformed, self, SH))   # a shape is asked for several times
        # ID by ID and KEY by KEY, as the compile would ask the graph: the same VALUE and the same ID come first
        for ID in set(graph.subjects()):
            for KEY, VALUE in graph.predicate_objects(ID):
                self.values.setdefault(ID, {}).setdefault(KEY, []).append(VALUE)
        for KEY in set(graph.predicates()):
            for ID, VALUE in graph.subject_objects(KEY):
                self.ids.setdefault(KEY, {}).setdefault(VALUE, []).append(ID)

    def __contains__(self, triple):
        ID, KEY, VALUE = triple
        return VALUE in self.objects(ID, KEY)

    def objects(self, ID, KEY):
        return self.values.get(ID, {}).get(KEY, ())

    def value(self, ID, KEY):
        return next(iter(self.objects(ID, KEY)), None)

    def predicates(self, ID):
        return self.values.get(ID, ())

    def triples(self, triple):
        ID, wanted, _ = triple   # no VALUE is asked for
        return [(ID, KEY, VALUE) for KEY in ([wanted] if wanted else self.predicates(ID)) for VALUE in self.objects(ID, KEY)]

    def subjects(self, KEY, VALUE=None):
        found = self.ids.get(KEY, {})
        return found.get(VALUE, ()) if VALUE is not None else [ID for IDs in found.values() for ID in IDs]

    def subject_objects(self, KEY):
        return [(ID, VALUE) for VALUE, IDs in self.ids.get(KEY, {}).items() for ID in IDs]

    def subject_predicates(self):
        return [(ID, KEY) for ID, KEYs in self.values.items() for KEY in KEYs]

    def items(self, head):
        """The members of an RDF list."""
        import rdflib
        return rdflib.Graph.items(self, head)


def parse_ir(graph, skipped=None, unusable=None) -> pandas.DataFrame:
    """Walk the targeted shapes → one IR row per constraint component.

    A targeted shape is any node with a target, a node shape or a property shape, with or
    without a declared type. It may have several targets (the ENTSO-E profiles do); every
    constraint row is emitted once per target, ``target_by`` saying how the
    engines pick the rows: ``Type`` (sh:targetClass, and a shape that is a class
    itself: rdfs:Class or owl:Class), ``KEY`` (sh:targetSubjectsOf:
    the IDs having that KEY), ``VALUE`` (sh:targetObjectsOf: the VALUEs under
    that KEY), ``ID`` (sh:targetNode), ``SPARQL`` (sh:target with sh:select: the
    IDs the query projects as ``?this``, resolved per run; ``target_on`` is the
    executable query text). *skipped* collects what the IR cannot express as
    (lineage, text, drop) entries, for the run metadata (see CompiledShapes._skipped).
    *unusable*: the sh:pattern triples to leave out, each with its reason (``_unusable_patterns``);
    what lacks a sh:path (``_without_path``) or a part of its sh:qualifiedValueShape
    (``_incomplete_qualified``) is left out in the same way.
    """
    import rdflib

    graph = _ShapeIndex(graph)
    skipped = set() if skipped is None else skipped
    unusable = {**_without_path(graph, SH), **_incomplete_qualified(graph, SH), **(unusable or {})}
    classes = [(shape, shape) for kind in (rdflib.RDFS.Class, rdflib.OWL.Class)
               for shape in graph.subjects(rdflib.RDF.type, kind)]
    targets = (("Type", [*graph.subject_objects(SH.targetClass), *classes], lambda node: local_value(node, CLASS)),
               ("KEY", graph.subject_objects(SH.targetSubjectsOf), local_key),
               ("VALUE", graph.subject_objects(SH.targetObjectsOf), local_key),
               # the ID as the data spells it (decoded as the report reader decodes a focus
               # node, urn:uuid: stripped); any other IRI verbatim — a targetNode need not
               # occur in the data at all
               ("ID", graph.subject_objects(SH.targetNode), lambda node: local_id(decode_iri(str(node)))))
    rows = []
    for target_by, declared, name in targets:
        for shape, target in declared:
            # a literal sh:targetNode reads like an ID: the rows cannot tell its term kind
            rows.extend(_shape_rows(graph, SH, shape, name(target), target_by=target_by, skipped=skipped, unusable=unusable,
                                    unknown_focus=is_literal(target), literal_focus=is_literal(target)))
    # sh:select makes a SPARQL target whatever the declared type (pyshacl's rule)
    for shape, target in graph.subject_objects(SH.target):
        select = graph.value(target, SH.select)
        if select is None:   # a SPARQLTargetType instance, a JS or custom target — pyshacl only
            logger.warning("%s: sh:target without sh:select — shape skipped by the vectorized engines; "
                           "use engine=\"pyshacl\"", shape)
            skipped.add(((str(shape),), f"{shape}: sh:target not walked (no sh:select)", None))
            continue
        # a SPARQL target projects nodes and literals alike
        rows.extend(_shape_rows(graph, SH, shape, _prefixes(graph, SH, target) + str(select),
                                target_by="SPARQL", skipped=skipped, unusable=unusable, unknown_focus=True))
    # pyshacl (advanced=True) applies SPARQLRule inference; the IR does not
    skipped |= {((str(subject),), f"{subject}: sh:rule not applied", None) for subject, _ in graph.subject_objects(SH.rule)}
    # a malformed shape the walk never reaches still makes pyshacl refuse the whole graph
    walked = {drop for _, _, drop in skipped}
    for shape in {subject for subject, predicate in graph.subject_predicates() if predicate in SH} - walked:
        if reason := graph.malformed(shape):
            skipped.add(((str(shape),), f"{shape}: {reason}", shape))
            walked.add(shape)
    skipped |= {((str(triple[0]),), reason, triple) for triple, reason in unusable.items()
                if walked.isdisjoint((triple, triple[0]))}

    ir = pandas.DataFrame(rows, columns=IR_COLUMNS)
    # object dtype: the str dtype would turn an all-text params column into plain text and lose
    # the term kind of the rdflib Literal / URIRef sh:in / sh:hasValue members
    ir["params"] = pandas.Series([row["params"] for row in rows], index=ir.index, dtype=object)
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


def _shape_rows(graph, SH, shape_uri, target_on, visited=frozenset(), parent=None,
                target_by="Type", skipped=None, shapes=(), judged=False, unknown_focus=False, focus_path=None,
                literal_focus=False, unusable=None):
    """One shape → IR rows (one per constraint component present): the targeted
    shape, each of its property shapes, a shape referenced through sh:node,
    a member of sh:or / sh:and / sh:xone / sh:not — one walker for all of them.

    *visited* tracks shapes already expanded through sh:node and the logical
    operators, so shape graphs that reference each other cannot recurse forever: the
    reference back gives no rows and an entry in *skipped*.
    *parent* is the owning shape's meta — a property shape without its own
    sh:name / sh:description inherits them (authors commonly title the node shape).
    *skipped* collects what the IR cannot express, as (lineage, text, drop) entries;
    a malformed shape (_malformed) compiles to no rows and one such entry.
    *shapes* is the lineage of the shapes enclosing this one.
    *judged*: the shape is judged for conformance — a sh:node target, a logical
    member, or a shape below one. A property shape's own sh:property then makes
    one sh:node row per value node; reached from the targeted shape through
    sh:property only, it is a sh:property row whose property shapes report their
    own findings on the value nodes.
    A component of NODE_LEVEL without a path judges the focus node itself, in the
    term kind ``focus_kind`` gives it. *focus_path*: the (path, steps) of
    the enclosing shape whose value nodes are the focus nodes here (below its sh:node
    or in its logical operators); a row without a path records it as ``focus_path`` and
    is judged as on that path.
    *unknown_focus*: without a *focus_path*, the rows cannot tell the focus node's
    kind — a literal sh:targetNode or a SPARQL target — so it is skipped.
    *literal_focus*: the focus nodes are a literal sh:targetNode, which a sh:sparql would
    bind as an object IRI: its sh:sparql is skipped (``SPARQL_ON_VALUES``).
    *unusable*: ``parse_ir``'s constraint triples to leave out, with their reasons.
    """
    if str(shape_uri) in visited:
        _skip(skipped, (*shapes, str(shape_uri)), f"{shape_uri}: shape reference cycle, the reference back is not evaluated")
        return []
    visited = visited | {str(shape_uri)}
    reason = graph.malformed(shape_uri)
    if reason:
        logger.warning("%s: %s — shape skipped", shape_uri, reason)
        skipped.add(((*shapes, str(shape_uri)), f"{shape_uri}: {reason}", shape_uri))
        return []
    path_node = graph.value(shape_uri, SH.path)
    path, steps = _resolve_path(graph, SH, path_node)
    if path_node is not None and path is None:
        logger.warning(
            "sh:path at %s has no fixed number of steps (* + ?) or is malformed — property shape skipped by the vectorized engines; "
            "use engine=\"pyshacl\" for coverage",
            shape_uri)
        skipped.add(((*shapes, str(shape_uri)), f"{shape_uri}: unsupported sh:path form", None))
        return []
    flags = graph.value(shape_uri, SH.flags)
    if flags is not None and set(str(flags)) - set("imsq"):
        logger.warning("%s: sh:flags \"%s\" beyond i m s q — shape skipped", shape_uri, flags)
        skipped.add(((*shapes, str(shape_uri)), f'{shape_uri}: sh:flags "{flags}" not supported', None))
        return []
    meta = _shape_meta(graph, SH, shape_uri, target_on, path, steps, target_by=target_by, shapes=shapes)
    if parent is not None:
        meta["name"] = meta["name"] or parent["name"]
        meta["description"] = meta["description"] or parent["description"]
    if path is None and focus_path is not None:
        meta["focus_path"] = focus_path
    walk = {"target_on": target_on, "visited": visited, "target_by": target_by, "skipped": skipped,
            "shapes": meta["shapes"], "judged": judged, "unknown_focus": unknown_focus,
            # below this shape's path, its value nodes are the focus nodes
            "focus_path": (path, steps) if path is not None else focus_path,
            "literal_focus": literal_focus and path is None, "unusable": unusable}
    rows = [*_component_rows(graph, SH, shape_uri, meta, unknown_focus and focus_path is None, skipped, unusable),
            *_closed_rows(graph, SH, shape_uri, meta),
            *_sparql_rows(graph, SH, shape_uri, meta, literal_focus, skipped),
            *_logical_rows(graph, SH, shape_uri, meta, **walk),
            *_node_rows(graph, SH, shape_uri, meta, **walk)]

    # the shape's own property shapes: a NodeShape — targeted, referenced or a logical
    # member — judges its focus with them; a shape with a path runs them on its value
    # nodes (see *judged*)
    own = []
    for property_shape in graph.objects(shape_uri, SH.property):
        if (shape_uri, SH.property, property_shape) in unusable:
            continue
        own.extend(_shape_rows(graph, SH, property_shape, parent=meta, **{**walk, "focus_path": None}))
    if path is None:
        rows.extend(own)
    elif own:
        rows.append({**meta, "component": "sh:node" if judged else "sh:property",
                     "params": {"shape": split_iri(shape_uri)[1], "rows": own}})
    if path is not None and last_step(path, steps) is None:   # the VALUEs of different KEYs: no one kind to read them by
        for component in sorted({row["component"] for row in rows} & KNOWN_COMPONENTS - _OF_ANY_KEYS):
            _skip(skipped, meta["shapes"], f"{shape_uri}: {component} on alternatives of different KEYs not evaluated")
        rows = [row for row in rows if row["component"] not in KNOWN_COMPONENTS - _OF_ANY_KEYS]
    return rows


# the components that run on alternatives of different KEYs: they do not compare a VALUE
_OF_ANY_KEYS = {"sh:minCount", "sh:maxCount", "sh:sparql", "sh:closed"}


def _component_rows(graph, SH, shape, meta, unknown_focus, skipped, unusable):
    """One row per value of each ``_components`` parameter: each is a constraint of its own.
    A component no engine implements stays visible as a row: the run metadata names it, and
    a logical operator over such a member is not evaluated. The *unusable* triples and the
    constraints only pyshacl evaluates (``_only_pyshacl``) are named in *skipped*."""
    rows = []
    stated = set(graph.predicates(shape))
    for triple in graph.triples((shape, None, None)):
        if triple in unusable:
            _skip(skipped, meta["shapes"], unusable[triple], triple)
    for term, component, transform in _components(SH, shape):
        for value in sorted(graph.objects(shape, term), key=str) if term in stated else ():
            if (shape, term, value) in unusable or _always_conforms(SH, term, value):
                continue
            if meta["path"] is None and (component not in NODE_LEVEL or unknown_focus):
                skipped.add((meta["shapes"], f"{shape}: node-level {component} not evaluated", None))
            elif (params := transform(graph, value)) is None:
                # valid SHACL the engines cannot compare with (a string or xsd:time bound); pyshacl evaluates it
                _skip(skipped, meta["shapes"], f"{shape}: {component} {value.n3(graph.namespace_manager)} not evaluated")
            else:
                rows.append({**meta, "component": component, "params": params})
    for constraint in _only_pyshacl(graph, SH, stated):
        _skip(skipped, meta["shapes"], f"{shape}: {constraint} not evaluated")
    return rows + [{**meta, "component": f"sh:{name}", "params": None} for name in _UNKNOWN_TERMS if SH[name] in stated]


def _only_pyshacl(graph, SH, stated):
    """The constraints of a shape with the predicates *stated* that only pyshacl evaluates:
    sh:expression, and each sh:ConstraintComponent the shapes graph adds to those of SHACL
    whose parameters the shape has (all but the sh:optional ones)."""
    import rdflib

    found = ["sh:expression"] if SH.expression in stated else []
    for component in sorted(set(graph.subjects(rdflib.RDF.type, SH.ConstraintComponent))):
        needed = {graph.value(parameter, SH.path) for parameter in graph.objects(component, SH.parameter)
                  if (parameter, SH.optional, rdflib.Literal(True)) not in graph}
        if component not in SH and needed and needed <= stated:
            found.append(f"constraint component {component}")
    return found


def _node_rows(graph, SH, shape, meta, **walk):
    """sh:node: the referenced shape expanded at compile time; the engines run its rows
    against the value nodes (the focus node on a node shape)."""
    rows = []
    for node_shape in sorted(graph.objects(shape, SH.node), key=str):
        target = _shape_rows(graph, SH, node_shape, **{**walk, "judged": True})
        under = _under(walk["skipped"], (*meta["shapes"], str(node_shape)))
        if target or not under:
            rows.append({**meta, "component": "sh:node", "params": {"shape": split_iri(node_shape)[1], "rows": target}})
            continue
        # a target with nothing left but skipped parts would conform on every
        # node: the row is not evaluated, as a logical operator over a skipped
        # part (decided at compile time); pyshacl drops it too when nothing is
        # left for it either (only malformed parts)
        _skip(walk["skipped"], meta["shapes"], f"{shape}: sh:node target {node_shape} not evaluated",
              (shape, SH.node, node_shape) if all(entry[2] is not None for entry in under) else None)
    return rows


def _closed_rows(graph, SH, shape, meta):
    """sh:closed on the value nodes of the shape (the focus node without a path): the ID of a finding
    is the focus node, KEY and VALUE are those of the value node's property that is not allowed.
    params = the complete allowed list, resolved at compile time:
    every sh:ignoredProperties list (pyshacl unions them) + every sh:path value
    of THIS shape's sh:property shapes that is an IRI: a property shape skipped
    for two sh:path values keeps both declared."""
    import rdflib

    closed = graph.value(shape, SH.closed)
    if closed is None or closed.toPython() is not True:
        return []
    allowed = [key for ignored in graph.objects(shape, SH.ignoredProperties) for key in _rdf_list(graph, ignored, local_key)]
    allowed += [local_key(path) for property_shape in graph.objects(shape, SH.property)
                for path in graph.objects(property_shape, SH.path) if isinstance(path, rdflib.URIRef)]
    return [{**meta, "component": "sh:closed", "params": allowed}]


def _logical_rows(graph, SH, shape, meta, **walk):
    """sh:or / sh:and / sh:xone / sh:not: params are nested row-dict lists, recursion via
    RDF lists. A member the IR cannot express (no shape triples at all, a
    component no engine implements anywhere in it, or a part of it already
    skipped) makes the operator undecidable: the row is dropped and named in
    *skipped* — never judged on a partial member, which would fire on every
    focus node. Decided at compile time, whatever is switched off later. A
    shape with an empty member list never gets here (_malformed). A member is
    judged like a sh:node target: on a property shape, each value node is its
    focus node (*walk*'s focus_path)."""
    rows = []
    for term, component in ((SH["or"], "sh:or"), (SH["and"], "sh:and"), (SH.xone, "sh:xone"),
                            (SH["not"], "sh:not")):
        for head in sorted(graph.objects(shape, term), key=str):   # one operator row per value
            items = [head] if component == "sh:not" else _rdf_list(graph, head)
            members = [(item, _shape_rows(graph, SH, item, **{**walk, "judged": True})) for item in items]
            reasons = [f"{shape}: {component} member {item} {reason}"
                       for item, member in members
                       if (reason := _inexpressible(graph, item, member, (*meta["shapes"], str(item)), walk["skipped"]))]
            if reasons:
                # a malformed part in any member, or a reference back: pyshacl's graph loses the operator too
                stops = any(str(item) in walk["visited"] or entry[2] is not None for item, _ in members
                            for entry in _under(walk["skipped"], (*meta["shapes"], str(item))))
                drop = (shape, term, head) if stops else None
                for reason in reasons:
                    _skip(walk["skipped"], meta["shapes"], reason, drop)
                continue
            nested = [member for _, member in members]
            rows.append({**meta, "component": component, "params": nested[0] if component == "sh:not" else nested})
    return rows


def _inexpressible(graph, item, rows, lineage, skipped):
    """Why a logical member cannot be judged: it has no shape triples (a bare
    IRI in the list), a component no engine implements sits anywhere in it, or
    a part of it was already skipped (an entry under its *lineage*)."""
    if not graph.predicates(item):
        return "has no shape — not evaluated"
    unknown = sorted(_components_in(rows) - KNOWN_COMPONENTS)
    if unknown:
        return f"uses {', '.join(unknown)} — not evaluated"
    if _under(skipped, lineage):
        return "holds a part that was not evaluated"
    return None


def _under(skipped, lineage):
    """*skipped*'s entries at or below the shape *lineage*."""
    return [entry for entry in skipped if entry[0][:len(lineage)] == lineage]


def _skip(skipped, lineage, reason, drop=None):
    """One *skipped* entry (see CompiledShapes._skipped), logged."""
    skipped.add((lineage, reason, drop))
    logger.warning("%s%s", reason, "" if drop else '; use engine="pyshacl" for coverage')


def _sparql_rows(graph, SH, shape_uri, meta, literal_focus, skipped):
    """sh:sparql constraints. params carries everything an engine needs to run
    the query without rdflib:

        {"select":   SELECT text ($this kept, $PATH filled in as the shape's sh:path),
         "prefixes": resolved "PREFIX ..." header lines (sh:prefixes → sh:declare)}

    The sparql node's own sh:message overrides the shape's. A constraint on a literal
    sh:targetNode (*literal_focus*) is skipped, and one whose query reads a variable that has no
    value here: $currentShape, $shapesGraph (pyshacl has only the first), $PATH without a sh:path.
    """
    rows = []
    path = graph.value(shape_uri, SH.path)
    for sparql in graph.objects(shape_uri, SH.sparql):
        select = graph.value(sparql, SH.select)
        if select is None:
            continue
        select = str(select) if path is None else re.sub(r"[$?]PATH\b", lambda _: _sparql_path(graph, SH, path), select)
        unbound = sorted(set(re.findall(r"[$?](currentShape|shapesGraph|PATH)\b", NOT_CODE.sub("", select))))
        message = _message(graph, SH, sparql)
        # the constraint node joins the lineage: its sh:deactivated switches it off
        row = {**meta, "shapes": (*meta["shapes"], str(sparql)), "component": "sh:sparql",
               "params": {"select": select, "prefixes": _prefixes(graph, SH, sparql)}}
        if message is not None:
            row["message"] = message
        for name in unbound:
            _skip(skipped, row["shapes"], f"{shape_uri}: sh:sparql with ${name} not evaluated",
                  None if name == "currentShape" else (shape_uri, SH.sparql, sparql))
        if literal_focus:
            _skip(skipped, row["shapes"], f"{shape_uri}: {SPARQL_ON_VALUES}")
        elif not unbound:
            rows.append(row)
    return rows


NOT_CODE = re.compile(r"""<[^<>\s]*>|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|#.*""")   # the IRIs, texts and comments of a query


def _sparql_path(graph, SH, path_node):
    """A sh:path that ``_resolve_path`` reads as the SPARQL property path $PATH stands for: an IRI, or any other
    form in brackets."""
    import rdflib

    if isinstance(path_node, rdflib.URIRef):
        return f"<{path_node}>"
    if (step := graph.value(path_node, SH.inversePath)) is not None:
        return f"(^{_sparql_path(graph, SH, step)})"
    alternative = graph.value(path_node, SH.alternativePath)
    steps = [_sparql_path(graph, SH, step) for step in _rdf_list(graph, path_node if alternative is None else alternative)]
    return f"({('/' if alternative is None else '|').join(steps)})"


def _message(graph, SH, node):
    """Every sh:message of *node*, sorted and joined by a newline (pyshacl reports
    each one); None when it has none."""
    texts = sorted(map(str, graph.objects(node, SH.message)))
    return "\n".join(texts) if texts else None


def _prefixes(graph, SH, node):
    """The ``PREFIX`` header of a SPARQL-based *node* (a sh:sparql constraint or a
    SPARQL target): the sh:declare entries of its sh:prefixes, sorted by prefix —
    the declarations are blank nodes, and the header must not change between
    compiles of the same files."""
    return "".join(sorted({
        f"PREFIX {graph.value(declaration, SH.prefix)}: <{graph.value(declaration, SH.namespace)}>\n"
        for ontology in graph.objects(node, SH.prefixes)
        for declaration in graph.objects(ontology, SH.declare)}))


def _shape_meta(graph, SH, shape_uri, target_on, path, steps, target_by="Type", shapes=()):
    severity = graph.value(shape_uri, SH.severity)
    message = _message(graph, SH, shape_uri)
    name = graph.value(shape_uri, SH.name)
    description = graph.value(shape_uri, SH.description)
    return {
        "shape_id": str(shape_uri),
        # lineage: the enclosing shapes, outermost first, then this one
        "shapes": (*shapes, str(shape_uri)),
        # target_on names what the shape applies to, read by target_by: a Type
        # name, a KEY (targetSubjectsOf / targetObjectsOf), an ID (targetNode)
        # or a SPARQL target's query text
        "target_on": target_on,
        "target_by": target_by,
        # the KEY of the findings; steps: the whole path when it is more than this KEY (_resolve_path)
        "path": path,
        "steps": steps,
        "severity": split_iri(severity)[1] if severity is not None else "Violation",
        "message": message,
        "name": str(name) if name is not None else None,
        "description": str(description) if description is not None else None,
    }


def _resolve_path(graph, SH, path_node):
    """sh:path → (KEY, steps). The KEY is the one its findings name: the first of the path, which is a
    KEY of the object in ID (of several alternatives the first that is not inverse). *steps* is ``()``
    when the path is this KEY and nothing more, else its ``_alternatives``. Without any → (None, ())."""
    alternatives = _alternatives(graph, SH, path_node)
    if not alternatives:
        return None, ()
    key, _ = min((steps[0] for steps in alternatives), key=lambda step: step[1])
    return key, () if alternatives == (((key, False),),) else alternatives


def _alternatives(graph, SH, path_node, around=()):
    """A sh:path as the ways it leads from an object to its values, each a tuple of ``(KEY, inverse)``
    steps: ``( assoc rdf:type )`` → ``(((assoc, False), ("Type", False)),)``. An inverse step goes from a
    VALUE to the IDs that have it. Alternatives that are one KEY in several namespaces are one way.
    ``()``: no path, one without a fixed number of steps, or a malformed one, such as a path that is
    also one of those *around* it."""
    import rdflib

    if isinstance(path_node, rdflib.URIRef):
        return (((local_key(path_node), False),),)
    if path_node in around:
        return ()
    walk = lambda node: _alternatives(graph, SH, node, (*around, path_node))  # noqa: E731
    if (inverse := graph.value(path_node, SH.inversePath)) is not None:
        return tuple(tuple((key, not back) for key, back in reversed(steps)) for steps in walk(inverse))
    if (members := graph.value(path_node, SH.alternativePath)) is not None:
        ways = _rdf_list(graph, members, walk)
        return tuple(dict.fromkeys(sum(ways, ()))) if all(ways) else ()
    if path_node is not None and graph.value(path_node, rdflib.RDF.first) is not None:   # a sequence, of two or more
        steps = _rdf_list(graph, path_node, walk)
        return tuple(sum(ways, ()) for ways in product(*steps)) if len(steps) > 1 else ()
    return ()


def path_key(rule):
    """The KEY the engines keep the values of *rule*'s path under: its ``path``, or the whole path as
    text when it has steps: ``Model.DependentOn/Model.profile``, ``^Terminal.ConductingEquipment``, ``A|B``."""
    if not rule.steps:
        return rule.path
    return "|".join("/".join("^" * inverse + key for key, inverse in steps) for steps in rule.steps)


def path_steps(rules):
    """The paths with steps among *rules*, each once, as rows (PATH: its ``path_key``, WAY: a number for each
    alternative, STEP, LAST: whether it is the last step, KEY, INVERSE). An engine follows all of them
    together, one join per step, and keeps the values as rows under the KEY PATH: every rule then
    reads one KEY."""
    ways = [(path, steps) for path, alternatives in {path_key(rule): rule.steps for rule in rules if rule.steps}.items()
            for steps in alternatives]
    return [(path, way, step, step == len(steps) - 1, key, inverse)
            for way, (path, steps) in enumerate(ways) for step, (key, inverse) in enumerate(steps)]


# SHACL term → (component short name, params transform). Short names match the
# VIOLATION_TYPE values in shacl_report._COMPONENT_MAP so IR rows, engine
# output and pyshacl output all speak the same vocabulary. A transform gives
# None for a value the IR cannot express: that one constraint is skipped.
def _components(SH, shape):
    return [
        (SH.minCount, "sh:minCount", lambda g, v: int(v)),
        (SH.maxCount, "sh:maxCount", lambda g, v: int(v)),
        (SH.datatype, "sh:datatype", lambda g, v: f"xsd:{split_iri(v)[1]}"),
        (SH["class"], "sh:class", lambda g, v: local_value(v, CLASS)),
        (SH.minInclusive, "sh:minInclusive", lambda g, v: _bound(v)),
        (SH.maxInclusive, "sh:maxInclusive", lambda g, v: _bound(v)),
        (SH.minExclusive, "sh:minExclusive", lambda g, v: _bound(v)),
        (SH.maxExclusive, "sh:maxExclusive", lambda g, v: _bound(v)),
        (SH.pattern, "sh:pattern", lambda g, v: _regex(v, g.value(shape, SH.flags))),
        (SH.minLength, "sh:minLength", lambda g, v: int(v)),
        (SH.maxLength, "sh:maxLength", lambda g, v: int(v)),
        (SH.nodeKind, "sh:nodeKind", lambda g, v: _NODE_KINDS.get(split_iri(v)[1])),
        (SH.hasValue, "sh:hasValue", lambda g, v: v),
        (SH["in"], "sh:in", lambda g, v: _rdf_list(g, v)),
        (SH.equals, "sh:equals", lambda g, v: local_key(v)),
        (SH.disjoint, "sh:disjoint", lambda g, v: local_key(v)),
        # the path operand's value space when the shape declares a sh:datatype beside the pair
        (SH.lessThan, "sh:lessThan", lambda g, v: pair_params(local_key(v), g.value(shape, SH.datatype))),
        (SH.lessThanOrEquals, "sh:lessThanOrEquals", lambda g, v: pair_params(local_key(v), g.value(shape, SH.datatype))),
    ]


# sh:nodeKind → the kind of VALUE that has it. No VALUE is a blank node (the N-Quads parser reads one as
# an ID), so sh:BlankNode is not evaluated
_NODE_KINDS = {"IRI": "IRI", "BlankNodeOrIRI": "IRI", "Literal": "Literal", "BlankNodeOrLiteral": "Literal"}


def _always_conforms(SH, term, value):
    """sh:nodeKind sh:IRIOrLiteral: every VALUE is one of the two, so the constraint gives no row."""
    return (term, value) == (SH.nodeKind, SH.IRIOrLiteral)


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


def _malformed(graph, SH, shape):
    """Why *shape* is malformed, or None: a parameter taken once (_SINGLE) given twice, an
    empty sh:or / sh:and / sh:xone list, a parameter value of the wrong kind (_VALUES),
    sh:ignoredProperties without sh:closed, a declared sh:PropertyShape without sh:path, a
    declared sh:NodeShape with sh:path. The compile skips such a shape; pyshacl would stop
    the whole run for it."""
    import rdflib

    for name, kind in _SINGLE.items():
        if len(set(graph.objects(shape, SH[name]))) > 1:
            return f"two sh:{name} {kind}"
    for name in ("or", "and", "xone"):
        if any(not _rdf_list(graph, head) for head in graph.objects(shape, SH[name])):
            return f"empty sh:{name} list"
    for name, (valid, kind) in _VALUES.items():
        for value in graph.objects(shape, SH[name]):
            if not valid(value):
                return f"the sh:{name} value {value} is not {kind}"
    if graph.value(shape, SH.ignoredProperties) is not None and graph.value(shape, SH.closed) is None:
        return "sh:ignoredProperties without sh:closed"
    with_path = graph.value(shape, SH.path) is not None
    if not with_path and (shape, rdflib.RDF.type, SH.PropertyShape) in graph:
        return "sh:PropertyShape without sh:path"
    if with_path and (shape, rdflib.RDF.type, SH.NodeShape) in graph:
        return "sh:NodeShape with sh:path"
    return None


def _without_path(graph, SH):
    """{triple: the skip reason} of what needs a sh:path and has none, for which pyshacl stops
    its run: the constraints on the values of a path (the counts, sh:lessThan*, sh:uniqueLang),
    and each sh:property whose value is no property shape (a declared one is ``_malformed``)."""
    import rdflib

    with_path = set(graph.subjects(SH.path))
    property_shapes = with_path | set(graph.subjects(rdflib.RDF.type, SH.PropertyShape))
    counts = {(shape, SH[name], value): f"{shape}: node-level sh:{name} not evaluated"
              for name in ("minCount", "maxCount", "lessThan", "lessThanOrEquals", "uniqueLang")
              for shape, value in graph.subject_objects(SH[name]) if shape not in with_path}
    return counts | {(shape, SH.property, value): f"{shape}: the sh:property value {value} has no sh:path"
                     for shape, value in graph.subject_objects(SH.property) if value not in property_shapes}


def _incomplete_qualified(graph, SH):
    """{triple: the skip reason} of the sh:qualified* triples of each shape that has some, but no
    count or no well-formed sh:qualifiedValueShape: pyshacl stops its run for them."""
    unusable = {}
    terms = (SH.qualifiedValueShape, SH.qualifiedMinCount, SH.qualifiedMaxCount, SH.qualifiedValueShapesDisjoint)
    for shape in {shape for term in terms for shape in graph.subjects(term)}:
        values, *counts, _ = stated = [list(graph.triples((shape, term, None))) for term in terms]
        if not any(counts) or all(graph.malformed(value) for _, _, value in values):
            missing = "well-formed shape" if any(counts) else "count"
            unusable |= dict.fromkeys(sum(stated, []), f"{shape}: sh:qualifiedValueShape without a {missing} not evaluated")
    return unusable


# parameters a shape declares at most once (pyshacl refuses a second), with what one
# value is called in the skip reason — every other parameter is one constraint per value
_SINGLE = {**dict.fromkeys(("path", "minCount", "maxCount", "datatype", "nodeKind", "minLength", "maxLength", "closed",
                            "deactivated", "uniqueLang", "qualifiedMinCount", "qualifiedMaxCount"), "values"),
           "in": "lists", "languageIn": "lists"}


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
_VALUES = {"deactivated": (is_literal, "a literal"),
           **dict.fromkeys(("minInclusive", "maxInclusive", "minExclusive", "maxExclusive", "pattern"),
                           (is_literal, "a literal")),
           **dict.fromkeys(("minCount", "maxCount", "minLength", "maxLength"), (_count, "a non-negative xsd:integer"))}


# SHACL terms no engine implements — kept as rows (params None) so the run
# metadata names them; pyshacl covers them
_UNKNOWN_TERMS = ("qualifiedValueShape", "qualifiedMinCount", "qualifiedMaxCount", "uniqueLang", "languageIn")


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


def _rdf_list(graph, head, transform=lambda term: term):
    from rdflib.collection import Collection
    return [transform(item) for item in Collection(graph, head)]


def focus_kind(rule, value_types):
    """The :data:`~triplets.iri.TERM_KINDS` kind of *rule*'s focus nodes in the form the
    engines' ``focus`` gives them: a ``sh:targetObjectsOf`` VALUE that is not a name
    (``holds_names``) of its KEY's kind, any other focus a ``reference`` — an ID, or the
    IRI a name stands for. A literal sh:targetNode and a SPARQL target give no rule
    without a path (``_shape_rows`` *unknown_focus*)."""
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
