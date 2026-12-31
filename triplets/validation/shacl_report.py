"""Map a pyshacl/SHACL ValidationReport graph to the canonical violations DataFrame,
and the inverse: export a violations DataFrame as a standard sh:ValidationReport.

Canonical violations schema (the same for every engine)::

    [ID, KEY, VALUE, VIOLATION_TYPE, MESSAGE, SEVERITY, SOURCE_SHAPE]
"""
import functools
import io
import logging
import re
import os
from datetime import datetime, timezone

import numpy
import pandas

from .._engine_detect import to_pandas
from .._registry import require
from .locations import check_source_root, locate_missing, relative_sources
from ..iri import (DCTERMS_NS, PROV_NS, RDFS_NS, SCHEMA_ORG_NS, SH_NS, TRIPLETS_NS, TYPE_KEY,
                   XSD_NS, CIM_NS, CLASS, ENUM, LITERAL, REFERENCE, absolute_key, absolute_name, absolute_value, decode_iri,
                   is_iri, load_rdf_map, local_id, local_key, local_value, name_kind, namespaces, rdf_map_entries,
                   split_iri, value_kind, value_prefixes, value_types)

logger = logging.getLogger(__name__)

VIOLATION_COLUMNS = ["ID", "KEY", "VALUE", "VIOLATION_TYPE", "MESSAGE", "SEVERITY", "SOURCE_SHAPE"]
# SOURCE_SHAPE of a schema finding: ``urn:triplets:schema[:<profile>…]#<Class>[.<KEY>]`` —
# ``:`` and ``#`` separate, so a profile name is percent-encoded (schema_ir._shape_prefix)
SCHEMA_SHAPES = "urn:triplets:schema"
SCHEMA_SHAPE_STARTS = (SCHEMA_SHAPES + ":", SCHEMA_SHAPES + "#")   # with a scope, without one


VALIDATION_FAILURE = "triplets:validationFailure"   # the run stopped: the pyshacl engine's ValidationFailure
# VIOLATION_TYPEs of rows about a shape the run could not evaluate, never about the data
SHAPE_NOTES = ("triplets:invalidSparql", VALIDATION_FAILURE)
# a rule the pandas engine left out because of the data (shacl_ir.evaluable_rows): shacl.validate moves
# these rows to skipped_shapes, no frame that it returns has them
NOT_EVALUATED = "triplets:notEvaluated"


def run_language(violations):
    """The constraint language of a violations frame (``"shacl"`` / ``"rdfs"``): the run
    metadata's (``attrs["validation"]["language"]``); for a frame without it (``pandas.concat``
    drops the attrs) ``"rdfs"`` when every SOURCE_SHAPE is a schema shape, else ``"shacl"``."""
    language = violations.attrs.get("validation", {}).get("language")
    if language:
        return language
    if "SOURCE_SHAPE" not in violations.columns:     # a hand-made frame: nothing says rdfs
        return "shacl"
    shapes = violations["SOURCE_SHAPE"].dropna().astype(str)
    return "rdfs" if len(shapes) and shapes.str.startswith(SCHEMA_SHAPE_STARTS).all() else "shacl"


def has_violation(violations):
    """Whether *violations* holds a data Violation — the ``abort_on_first`` stop.
    A ``triplets:invalidSparql`` or ``triplets:validationFailure`` row flags a
    defective shape, not the data."""
    violations = to_pandas(violations, plain=True)
    return bool(len(violations)) and bool(((violations["SEVERITY"] == "Violation")
                                           & ~violations["VIOLATION_TYPE"].isin(SHAPE_NOTES)).any())


# path suffix → rdflib serialize format (traversed in order for the reverse,
# so .xml — the suffix the docs push for RDF/XML — is the default before .rdf)
_EXT = {".ttl": "turtle", ".xml": "xml", ".rdf": "xml",
        ".nt": "nt", ".n3": "n3", ".jsonld": "json-ld", ".json-ld": "json-ld"}

# sh:sourceConstraintComponent URI suffix → short violation type
_COMPONENT_MAP = {
    "MinCountConstraintComponent": "sh:minCount",
    "MaxCountConstraintComponent": "sh:maxCount",
    "DatatypeConstraintComponent": "sh:datatype",
    "MinLengthConstraintComponent": "sh:minLength",
    "MaxLengthConstraintComponent": "sh:maxLength",
    "PatternConstraintComponent": "sh:pattern",
    "MinInclusiveConstraintComponent": "sh:minInclusive",
    "MaxInclusiveConstraintComponent": "sh:maxInclusive",
    "MinExclusiveConstraintComponent": "sh:minExclusive",
    "MaxExclusiveConstraintComponent": "sh:maxExclusive",
    "LessThanOrEqualsConstraintComponent": "sh:lessThanOrEquals",
    "ClassConstraintComponent": "sh:class",
    "NodeConstraintComponent": "sh:node",
    "NodeKindConstraintComponent": "sh:nodeKind",
    "InConstraintComponent": "sh:in",
    "HasValueConstraintComponent": "sh:hasValue",
    "EqualsConstraintComponent": "sh:equals",
    "DisjointConstraintComponent": "sh:disjoint",
    "LessThanConstraintComponent": "sh:lessThan",
    "ClosedConstraintComponent": "sh:closed",
    "OrConstraintComponent": "sh:or",
    "AndConstraintComponent": "sh:and",
    "XoneConstraintComponent": "sh:xone",
    "NotConstraintComponent": "sh:not",
    "SPARQLConstraintComponent": "sh:sparql",
    "QualifiedMinCountConstraintComponent": "sh:qualifiedMinCount",
    "QualifiedMaxCountConstraintComponent": "sh:qualifiedMaxCount",
    "QualifiedValueShapeConstraintComponent": "sh:qualifiedValueShape",
    "UniqueLangConstraintComponent": "sh:uniqueLang",
    "LanguageInConstraintComponent": "sh:languageIn",
}


# a blank-node label in N-Triples text (rdflib's serializer: at the start of a line or after a space)
_BLANK_NODE = re.compile(r"(?:^|\s)_:(\S+)", re.MULTILINE)


def shape_triples(text, graph=None):
    """A shape definition of the run metadata (``source_shapes``: N-Triples text) →
    its triples in *graph* (a new one by default), the blank-node labels kept:
    they are the ones SOURCE_SHAPE names."""
    import rdflib

    graph = rdflib.Graph() if graph is None else graph
    # bnode_context (rdflib's N-Triples parser): label → the BNode it is read as; a label
    # that is no node (inside a literal) is an entry nothing asks for
    labels = {label: rdflib.BNode(label) for label in _BLANK_NODE.findall(text)}
    return graph.parse(data=text, format="nt", bnode_context=labels)


def _graph_path(graph, path):
    """``shacl_ir._resolve_path`` of a sh:path term in an rdflib *graph*."""
    from ..parser.python_rdflib import texts
    from .shacl_ir import _as_term, _iri, _ref, _resolve_path
    ref = lambda term: None if term is None else _ref(*texts(term))   # noqa: E731
    return _resolve_path(lambda ID, KEY: ref(graph.value(_as_term(ID), _as_term(_iri(KEY)))), ref(path))


def report_to_violations(report_graph, shapes_graph=None, rdf_map=None, undefined_namespace=CIM_NS):
    """ValidationReport rdflib graph → violations DataFrame (single columnar pass).

    Nested ``sh:detail`` results (the cause of a ``sh:node`` result) are not
    listed: the parent result is the finding. A blank-node ``sh:resultPath``
    (inverse / sequence / alternative path) is the KEY that the engines' findings have
    (``shacl_ir._resolve_path``), read in the ``shapes_graph`` the report was made from, else in the
    report graph itself (pyshacl and :func:`violations_to_report_graph` write the path's triples
    there; pyshacl leaves out the inner parts of a deeply nested one). A path neither graph
    describes, or one that repeats a step (``sh:zeroOrMorePath``), keeps the blank-node label as KEY.

    An IRI ``sh:value`` becomes the VALUE the data holds. With the *rdf_map* (and
    *undefined_namespace*) the report was written with, exactly: the local name when
    the IRI is the one that name stands for (a class under ``rdf:type``, an
    enumeration value, a schema name), else :func:`~triplets.iri.local_id` — a
    reference or a class in another namespace stays whole, with a ``#`` too.
    Without *rdf_map* the form is guessed (:func:`~triplets.iri.local_value`): an
    ``http`` IRI with a ``#`` is taken as a name and loses its namespace. A
    ``sh:sparql`` result keeps the term kind (:data:`~triplets.iri.TERM_KINDS`) of its
    ``sh:value`` in VALUE_KIND, as the engines write it; a report with a literal
    ``sh:focusNode`` has ID_KIND (``literal``, ``reference`` on the other rows)."""
    from .shacl_ir import last_step

    rdflib = require("rdflib", "validation")
    sh = rdflib.Namespace(SH_NS)
    entries = rdf_map_entries(rdf_map)
    names = (namespaces(entries), value_types(entries), value_prefixes(entries), undefined_namespace) if rdf_map else None
    details = set(report_graph.objects(None, sh.detail))
    # collect into per-column lists, build the DataFrame once (no per-row concat)
    columns = {name: [] for name in [*VIOLATION_COLUMNS, "VALUE_KIND", "ID_KIND"]}

    for result in report_graph.subjects(rdflib.RDF.type, sh.ValidationResult):
        if result in details:
            continue
        path = report_graph.value(result, sh.resultPath)
        key, steps = local_key(decode_iri(path)), ()
        if path is not None and not isinstance(path, rdflib.URIRef):
            described = shapes_graph is not None and (path, None, None) in shapes_graph
            resolved, steps = _graph_path(shapes_graph if described else report_graph, path)
            key = resolved or key
        value_key, inverse = last_step(key, steps) or (key, False)
        focus = report_graph.value(result, sh.focusNode)
        value = report_graph.value(result, sh.value)
        if path is None and value == focus:     # pyshacl echoes the focus node on path-less results; ID holds it
            value = None
        component = report_graph.value(result, sh.sourceConstraintComponent)
        severity = report_graph.value(result, sh.resultSeverity)
        shape = report_graph.value(result, sh.sourceShape)
        message = _constraint_message(report_graph.objects(result, sh.resultMessage))

        columns["ID"].append(local_id(decode_iri(focus)))
        columns["ID_KIND"].append(_term_kind(focus, columns["ID"][-1]))
        columns["KEY"].append(key)
        columns["VALUE"].append(local_value(decode_iri(value), REFERENCE)   # an inverse path's value is a subject
                                if inverse and isinstance(value, rdflib.URIRef)
                                else _term_value(value, value_key, names))
        columns["VIOLATION_TYPE"].append(_component(component))
        columns["VALUE_KIND"].append(_term_kind(value, columns["VALUE"][-1])
                                     if columns["VIOLATION_TYPE"][-1] == "sh:sparql" else None)
        columns["MESSAGE"].append(message)
        columns["SEVERITY"].append(split_iri(severity)[1] if severity is not None else "Violation")
        columns["SOURCE_SHAPE"].append(str(shape) if shape is not None else None)

    violations = pandas.DataFrame(columns)
    kinds = [name for name, present in (("VALUE_KIND", violations["VALUE_KIND"].notna().any()),
                                        ("ID_KIND", (violations["ID_KIND"] == LITERAL).any())) if present]
    return violations[VIOLATION_COLUMNS + kinds]


def _term_kind(term, text):
    """The :data:`~triplets.iri.TERM_KINDS` kind of a report term read as *text*:
    ``literal``, ``reference`` (the IRI's ``local_id``), else the kind of the local
    name it was read as (:func:`~triplets.iri.name_kind`); None without a term."""
    if term is None:
        return None
    if type(term).__name__ == "Literal":
        return LITERAL
    return REFERENCE if text == local_value(decode_iri(term), REFERENCE) else name_kind(text)


def _constraint_message(messages):
    """The constraint's own message among a result's prefixed set — the
    [shacl_message]/[engine_message] entry with the prefix stripped (inverse of _messages);
    for reports written by other tools, every message sorted and joined by a newline."""
    texts = sorted(str(message) for message in messages)
    for text in texts:
        for prefix in ("[shacl_message] ", "[rdfs_message] ", "[engine_message] "):
            if text.startswith(prefix):
                return text[len(prefix):]
    return "\n".join(texts) if texts else None


def _term_value(term, key=None, names=None):
    """sh:value → triplet VALUE: literals verbatim, IRIs decoded. Without *names*
    ``local_value`` guesses (a class on a type path). With the schema's
    *names* (namespaces, value types, value prefixes, undefined namespace) the inverse
    of the writer: the local name when the IRI is the one the name stands for under
    *key* (a class, an enumeration value — in the KEY's own ``value_prefix`` namespace
    when it has one — a schema name of an Association with ``value_prefix`` ``""``) or a
    declared schema name (the class a ``( association rdf:type )`` path reports), else
    ``local_id``."""
    if term is None:
        return None
    if type(term).__name__ == "Literal":
        return str(term)
    iri = decode_iri(term)
    if names is None:
        return local_value(iri, CLASS if key == TYPE_KEY else None)
    schema_namespaces, schema_value_types, schema_value_prefixes, undefined_namespace = names
    name = split_iri(iri)[1]
    prefix = schema_value_prefixes.get(key)
    enum = value_kind(schema_value_types.get(key), prefix) == ENUM
    if enum and prefix:              # the enumeration's own value namespace: the rest is the name, "/" too
        own = iri[len(prefix):] if iri.startswith(prefix) else None
        return own if own is not None and absolute_name(own, undefined_namespace=prefix) == str(term) else local_id(iri)
    named = key == TYPE_KEY or enum or name in schema_namespaces
    return name if named and absolute_name(name, schema_namespaces, undefined_namespace) == str(term) else local_id(iri)


# violation-type prefix → the vocabulary it stands for (sh: components: _COMPONENT_MAP)
_VOCABULARIES = {"triplets": TRIPLETS_NS, "rdfs": RDFS_NS, "xsd": XSD_NS, "schema": SCHEMA_ORG_NS}


def _component(term):
    if term is None:
        return "sh:unknown"
    value, suffix = str(term), split_iri(term)[1]
    short = [f"{prefix}:{value[len(namespace):]}" for prefix, namespace in _VOCABULARIES.items() if value.startswith(namespace)]
    return short[0] if short else _COMPONENT_MAP.get(suffix, f"sh:{suffix}")


# short violation type → sh:sourceConstraintComponent URI (inverse of _COMPONENT_MAP)
_COMPONENT_URI = {short: f"{SH_NS}{suffix}" for suffix, short in _COMPONENT_MAP.items()}



def violations_to_report_graph(violations, report_source=None, report_references=None,
                               rdf_map=None, undefined_namespace=CIM_NS, source_root=None):
    r"""Violations DataFrame → sh:ValidationReport rdflib graph (inverse of
    report_to_violations).

    ``sh:resultPath`` is the ``sh:path`` of the result's shape in the run metadata
    (``source_shapes``, embedded in the report): an IRI, or the blank node of a
    sequence, inverse, alternative, … path with its triples. Without that
    definition (a node shape, a frame without the metadata), and when the KEY is
    another property (``sh:closed`` on a property shape), it is the KEY,
    expanded through the export schema namespaces — ``rdf_map`` —
    ``undefined_namespace`` for names it lacks, unless already an IRI.

    ``sh:focusNode`` and ``sh:value`` are the terms :func:`~triplets.iri.absolute_value`
    gives for their kind. The ID_KIND column states the focus node's (a literal: an
    object of a sh:targetObjectsOf KEY the export writes as a literal); without it a focus
    node is a reference. ``sh:value`` of a ``sh:sparql`` result has the VALUE_KIND the engines
    write, the term kind of the query's ``?value``. Any other
    ``sh:value`` has the term kind the schema entry type of the KEY gives it
    (:func:`~triplets.iri.absolute_value`): the IRI of the referenced object for
    an Association, the enumeration value IRI for an Enumeration, the class IRI
    for ``Type`` (the name's schema namespace; ``undefined_namespace`` — CIM100 by
    default — for a class the schema lacks and for every class without ``rdf_map``,
    whatever the data's CIM version), a plain literal with the VALUE text
    for an Attribute and for a KEY the schema does not define — the same terms
    ``export_to_nquads`` writes for the row: a VALUE of a KEY with a ``value_prefix``
    (:func:`~triplets.iri.value_prefixes`) is in that namespace, any other reference VALUE
    is :func:`~triplets.iri.absolute_id` of its text (``urn:uuid:…``, an absolute
    IRI whole), whatever the text reads like. The shape's path decides first: the
    VALUE of a ``( association rdf:type )`` path is the object's class, written as
    the class IRI, and the VALUE of an inverse path is a node (the subject),
    written as a reference. A KEY may be its IRI: the entry of its local name decides.

    A result carries several plain-text ``sh:resultMessage``\ s when the frame
    has the context/location columns: the engine message, the shape and
    schema descriptions (context.enrich) and the source position
    (locations.locate) — SHACL has no location vocabulary, so a
    message is the interoperable carrier.

    Every row is one result: the same triple wrong in two files is two, each with its
    own location, where a SHACL processor gives one for the merged graph.

    Report-level metadata (always): ``prov:generatedAtTime``,
    ``dcterms:creator`` (tool + version). Optional: ``dcterms:source`` /
    ``dcterms:references`` from ``report_source`` / ``report_references``
    (str or sequence — validated file name(s) / shape file name(s)), and an
    ``rdfs:comment`` for each entry of ``skipped_shapes`` / ``skipped_components``
    (``[skipped_shapes] …``): ``sh:conforms`` is true when there is no finding, also
    when a shape was not evaluated.

    Defaults come from ``violations.attrs["validation"]`` — the metadata
    the validation functions stamp on the frame (timestamp of the validation run, tool
    version, data/shape file names). Explicit arguments override it. With
    ``source_root``, a file name that is an absolute path under it is written
    relative to it — SOURCE_URI, ``dcterms:source``, ``dcterms:references``
    (locations.relative_sources).
    """
    import triplets
    rdflib = require("rdflib", "validation")
    from .shacl_ir import _term as _shape_term, last_step

    meta = violations.attrs.get("validation", {})
    if report_source is None:
        report_source = meta.get("source")
    if report_references is None:
        report_references = meta.get("references")
    generated_at = (meta.get("generated_at")
                    or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
    creator = meta.get("creator") or f"triplets {triplets.__version__}"
    if meta.get("engine"):
        creator = f"{creator} (engine: {meta['engine']})"

    entries = rdf_map_entries(rdf_map)
    schema_namespaces, schema_value_types, schema_value_prefixes = namespaces(entries), value_types(entries), value_prefixes(entries)
    expand = lambda value: _expand(value, schema_namespaces, undefined_namespace)  # noqa: E731

    @functools.cache
    def rule(shape, key):
        """What the findings of one shape and KEY share: the ``sh:resultPath`` node, the term kind
        of the VALUE and the KEY whose ``value_prefix`` spells it. The shape's own path decides
        when the KEY is that path (``sh:closed`` reports another property), else the schema entry."""
        path = None if shape is None else graph.value(_shape_term(str(shape)), sh.path)
        own_key, steps = _graph_path(graph, path)
        name = local_key(key)                         # a KEY given as an IRI has the entry of its name
        if path is None or own_key not in (None, name):
            path, steps = key and rdflib.URIRef(expand(key)), ()
        value_key, inverse = last_step(name, steps) or (name, False)   # alternatives of different KEYs: the first
        kind = (REFERENCE if inverse                  # the values of an inverse step are subjects: nodes
                else CLASS if value_key == TYPE_KEY   # ( association rdf:type ): the object's class
                else schema_value_types.get(value_key, LITERAL))
        return path, kind, None if inverse or value_key == TYPE_KEY else value_key

    def term(value, kind, key=None):
        if value is None:
            return None
        form, iri = absolute_value(key, str(value), schema_namespaces, schema_value_types,
                                   undefined_namespace=undefined_namespace, kind=kind,
                                   value_prefixes=schema_value_prefixes)
        return rdflib.URIRef(iri) if form == "iri" else rdflib.Literal(value)

    sh = rdflib.Namespace(SH_NS)
    prov = rdflib.Namespace(PROV_NS)
    dcterms = rdflib.Namespace(DCTERMS_NS)
    graph = rdflib.Graph()
    graph.bind("sh", sh)
    graph.bind("prov", prov)
    graph.bind("dcterms", dcterms)

    # embed the violated shapes' definitions (CBD, stamped by shacl.validate())
    # so sh:sourceShape is never an empty blank node — the constraint
    # parameters (sh:in list, sh:minCount, ...) are IN the report
    for text in meta.get("source_shapes", {}).values():
        shape_triples(text, graph)

    language = run_language(violations)

    report = rdflib.BNode()
    graph.add((report, rdflib.RDF.type, sh.ValidationReport))
    graph.add((report, sh.conforms, rdflib.Literal(violations.empty)))
    graph.add((report, prov.generatedAtTime,
               rdflib.Literal(generated_at, datatype=rdflib.URIRef(f"{XSD_NS}dateTime"))))
    graph.add((report, dcterms.creator, rdflib.Literal(creator)))
    violations, names = relative_sources(violations, {"source": _as_list(report_source),
                                                      "references": _as_list(report_references)}, source_root)
    for value in names["source"]:
        graph.add((report, dcterms.source, rdflib.Literal(value)))
    for value in names["references"]:
        graph.add((report, dcterms.references, rdflib.Literal(value)))
    for name in ("skipped_shapes", "skipped_components"):
        for text in meta.get(name, ()):
            graph.add((report, rdflib.RDFS.comment, rdflib.Literal(f"[{name}] {text}")))

    def add(subject, predicate, value):
        if value is not None:
            graph.add((subject, predicate, value))

    for row in records(violations):
        path, value_kind, value_key = rule(row["SOURCE_SHAPE"], row["KEY"])
        own_kind = row.get("VALUE_KIND")              # a sh:sparql term
        result = rdflib.BNode()
        add(report, sh.result, result)
        add(result, rdflib.RDF.type, sh.ValidationResult)
        add(result, sh.resultSeverity, sh[row["SEVERITY"] or "Violation"])
        add(result, sh.focusNode, term(row["ID"], row.get("ID_KIND") or REFERENCE))
        add(result, sh.resultPath, row["KEY"] and path)
        add(result, sh.value, term(row["VALUE"], own_kind or value_kind, None if own_kind else value_key))
        add(result, sh.sourceConstraintComponent, row["VIOLATION_TYPE"] and rdflib.URIRef(expand(row["VIOLATION_TYPE"])))
        add(result, sh.sourceShape, row["SOURCE_SHAPE"] and _shape_term(str(row["SOURCE_SHAPE"])))
        for tag, text in message_lines(row, language).items():
            if not tag.endswith("_path"):
                add(result, sh.resultMessage, rdflib.Literal(f"[{tag}] {text}"))

    return graph


def _as_list(value):
    """None / single name / sequence of names → tuple of str (paths/bytes coerced)."""
    if value is None:
        return ()
    single = isinstance(value, (str, bytes)) or hasattr(value, "__fspath__")
    values = (value,) if single else tuple(value)
    return tuple(v.decode() if isinstance(v, bytes) else os.fspath(v) for v in values)


def records(violations):
    """The rows as dicts, None for every missing cell."""
    return violations.astype(object).where(violations.notna(), None).to_dict("records")


def message_lines(record, language="shacl"):
    """{tag: text} — a finding's facts in report order, the ones it has: the constraint message
    verbatim ([shacl_message] when authored, [engine_message] when the engine worded it — exactly
    one of the two), what the constraint requires ([shacl_expected]), the referenced object's state
    ([context_message]), the validated object ([context_object] — context.enrich), the shape
    and schema descriptions ([shacl_description]/[schema_property]), the source position
    and line text ([context_location]/[context_snippet] — locations.locate)."""
    fact = record.get

    def joined(*parts):
        return " ".join(str(part) for part in parts if part is not None) or None

    lines = {
        message_tag(fact("VIOLATION_TYPE"), fact("MESSAGE_SOURCE"), language): fact("MESSAGE"),
        f"{language}_profile": profile_text(fact("PROFILE")),
        f"{language}_path": fact("KEY"),
        "context_value": fact("VALUE"),
        f"{language}_expected": fact("EXPECTED"),
        "context_message": fact("TARGET"),
        "context_object": joined(fact("OBJECT_TYPE"), fact("OBJECT_NAME")),
        f"{language}_description": fact("SHAPE_DESCRIPTION"),
        "schema_property": fact("SCHEMA_DESCRIPTION") and joined(
            fact("SCHEMA_DESCRIPTION"), fact("SCHEMA_MULTIPLICITY") and f"[{fact('SCHEMA_MULTIPLICITY')}]"),
        "schema_class": fact("CLASS_DESCRIPTION"),
        "context_location": fact("SOURCE_URI") and joined(
            fact("SOURCE_URI"), fact("SOURCE_LINE") and f"line {int(fact('SOURCE_LINE'))}"),
        "context_snippet": fact("SOURCE_SNIPPET"),
    }
    return {tag: text for tag, text in lines.items() if text is not None}


def message_tag(violation_type, source=None, language="shacl"):
    """[<language>_message] = the text is the shape's/schema's own message;
    [engine_message] = the engine worded it. The validation functions stamp MESSAGE_SOURCE
    on every row; frames without it fall back to the violation-type namespace
    (triplets:* → engine). The constraint language ("shacl"; "rdfs" for
    schema-compiled runs) names the whole tag family in both report formats."""
    engine = source != "shacl" if source is not None else str(violation_type).startswith("triplets:")
    return "engine_message" if engine else f"{language}_message"


def _expand(value, namespaces=None, undefined_namespace=CIM_NS):
    """Short KEY / violation type → URI (inverse of local_key / _component).

    Vocabulary prefixes (sh:, rdfs:, xsd:, schema:, triplets:) are report
    terms; anything else is a data KEY and expands through the schema
    namespaces (``undefined_namespace`` for a KEY they lack)."""
    value = str(value)
    if is_iri(value):
        return value
    if value in _COMPONENT_URI:
        return _COMPONENT_URI[value]
    prefix, _, name = value.partition(":")
    if name and prefix in {**_VOCABULARIES, "sh": SH_NS}:
        return {**_VOCABULARIES, "sh": SH_NS}[prefix] + name
    return absolute_key(value, namespaces, undefined_namespace)


def _resolve_format(path, format):
    """Explicit rdflib format wins; else path suffix via ``_EXT``; else turtle."""
    if format is not None:
        return format
    if path is not None:
        return _EXT.get(os.path.splitext(os.fspath(path))[1].lower(), "turtle")
    return "turtle"


def _default_path(fmt):
    """First suffix in ``_EXT`` that maps to ``fmt``, else ``.ttl``."""
    for suffix, name in _EXT.items():
        if name == fmt:
            return f"report{suffix}"
    return "report.ttl"


def to_shacl_report(violations, sources=None, path=None, export_to_memory=False,
                    format=None, report_source=None, report_references=None,
                    *, rdf_map=None, undefined_namespace=CIM_NS, source_root=None):
    r"""Violations frame → standard sh:ValidationReport (any rdflib format).

    Parameters
    ----------
    violations : DataFrame in VIOLATION_COLUMNS (any engine's output).
        A polars or arrow frame is read as pandas; it has no run metadata (``attrs``).
        Enrichment/location columns, when present, become additional
        ``sh:resultMessage``\ s, each with its tag: ``[shacl_description]``,
        ``[schema_property]``, ``[context_location]``, … (``message_lines``).
    sources : optional
        The original CIM/XML files — runs the locate pass so each result
        carries a ``[context_location] <file> line N`` message. The sources are read only
        when the frame lacks one of the three SOURCE_* columns; all three on
        the frame are kept (see locations.locate_missing).
    path : str or Path, optional
        Output file. Default ``report.<ext>`` from the resolved format.
        Suffix selects format when ``format`` is None (``.xml``/``.rdf`` →
        RDF/XML, ``.ttl`` → turtle, …).
    export_to_memory : bool, default False
        Return a BytesIO (with .name) instead of writing to disk.
    format : str or None, default None
        rdflib serialize format. When None, derived from ``path`` suffix
        (unknown/missing → turtle). Explicit value always wins.
    report_source : str or sequence, optional
        ``dcterms:source`` on the ValidationReport (validated file name(s)).
        Metadata only — ``sources`` is the one that runs the locate pass.
        Default: the data file names the validation functions stamped in
        ``violations.attrs["validation"]``.
    report_references : str or sequence, optional
        ``dcterms:references`` on the ValidationReport (shape file name(s)).
        Plain labels — not the shapes object ``to_sarif(shapes=)`` takes.
        Default: the shape file names from ``violations.attrs["validation"]``.
    rdf_map : dict or str, optional
        Export schema — ``sh:resultPath`` KEYs expand to their profile namespace,
        and ``sh:value`` of an Association / Enumeration KEY is an IRI (the
        referenced object, the enumeration value); without it every value but
        a ``Type`` is a plain literal (see violations_to_report_graph).
    undefined_namespace : str, default CIM100
        Namespace for KEYs the schema does not declare (every KEY without one).
    source_root : str or Path, optional
        A file name that is an absolute path under this directory is
        written relative to it (forward slashes); every other name is
        written as given. One rule for every name in the report: SOURCE_URI
        (the "[context_location]" message; located by *sources* here or
        already on the frame), ``dcterms:source`` and ``dcterms:references``.
        ``references`` of a validation run are file names without
        directories, so they stay as they are. Absolute names outside the
        directory are named in one logged warning (see
        locations.relative_sources).
    """
    check_source_root(source_root)
    violations = to_pandas(violations, plain=True)
    if sources is not None:
        violations = locate_missing(violations, sources, targets=False)
    fmt = _resolve_format(path, format)
    path = _default_path(fmt) if path is None else os.fspath(path)
    payload = (violations_to_report_graph(violations, report_source=report_source,
                                          report_references=report_references,
                                          rdf_map=load_rdf_map(rdf_map),
                                          undefined_namespace=undefined_namespace,
                                          source_root=source_root)
               .serialize(format=fmt).encode("utf-8"))
    return save(payload, path, export_to_memory)


# ── tabular exports (csv / excel) — same metadata as the RDF/SARIF reports ───

# run metadata the SARIF run properties and the csv / excel sidecars leave out:
# the violated shapes' triples (the SHACL report embeds them), the per-rule-set
# counts concat_violations keeps (the totals are node_shapes / constraints) and
# the stable names of anonymous shapes the SARIF ruleIds are made of
UNEXPORTED = ("source_shapes", "rule_sets", "anonymous_shapes")


def _meta_rows(meta):
    """The attrs["validation"] dict as (KEY, VALUE) rows — lists fan out; an
    empty list keeps one blank row so "none" is stated, not implied. Without
    the UNEXPORTED keys."""
    return [(key, item) for key, value in meta.items() if key not in UNEXPORTED
            for item in ((value or ("",)) if isinstance(value, (list, tuple)) else (value,))]


def save(payload, path, export_to_memory):
    """The one tail of every report export: a BytesIO with .name, or *path* after writing it."""
    if export_to_memory:
        buffer = io.BytesIO(payload)
        buffer.name = os.path.basename(path)
        return buffer
    with open(path, "wb") as file:
        file.write(payload)
    logger.info("Saved %s", path)
    return path


def profile_names(value):
    """The profiles of a PROFILE cell — a list, tuple or numpy array of
    section keys, or text: the keys separated by commas, spaces around a key
    left out (a cell read back from a csv / Excel export, where profile_text
    wrote it); nulls and empty strings dropped."""
    values = (value if isinstance(value, (list, tuple, numpy.ndarray))
              else [name.strip() for name in value.split(",")] if isinstance(value, str) else (value,))
    return [str(name) for name in values if not pandas.isna(name) and str(name)]


def profile_text(value):
    """A PROFILE cell as text: the scoped section keys joined with ", " (display only)."""
    return ", ".join(profile_names(value)) or None


def _with_profile_text(violations):
    return (violations.assign(PROFILE=violations["PROFILE"].map(profile_text))
            if "PROFILE" in violations.columns else violations)


def _meta_frame(meta):
    return pandas.DataFrame(_meta_rows(meta), columns=["KEY", "VALUE"])


def to_csv(violations, path="violations.csv", export_to_memory=False):
    """Violations frame → CSV, plus a ``<name>_meta.<ext>`` sidecar carrying
    the validation metadata (``violations.attrs["validation"]``) as KEY,VALUE
    rows (no sidecar when the frame carries none). ``export_to_memory=True``
    returns the BytesIO objects (with .name) instead of writing to disk —
    same convention as the other exports."""
    violations = to_pandas(violations, plain=True)
    path = os.fspath(path)
    stem, suffix = os.path.splitext(path)
    files = {path: _with_profile_text(violations)}
    if violations.attrs.get("validation"):
        files[f"{stem}_meta{suffix}"] = _meta_frame(violations.attrs["validation"])
    saved = [save(frame.to_csv(index=False).encode("utf-8"), target, export_to_memory) for target, frame in files.items()]
    return saved if export_to_memory else path


def to_excel(violations, path="violations.xlsx", export_to_memory=False):
    """Violations frame → Excel; the validation metadata
    (``violations.attrs["validation"]``) goes to a second "metadata" sheet.
    ``export_to_memory=True`` returns a BytesIO (with .name)."""
    violations = to_pandas(violations, plain=True)
    path = os.fspath(path)
    meta = violations.attrs.get("validation")
    require("openpyxl", "excel")
    buffer = io.BytesIO()
    with pandas.ExcelWriter(buffer, engine="openpyxl") as writer:
        _with_profile_text(violations).to_excel(writer, sheet_name="violations", index=False)
        if meta:
            _meta_frame(meta).to_excel(writer, sheet_name="metadata", index=False)
    return save(buffer.getvalue(), path, export_to_memory)
