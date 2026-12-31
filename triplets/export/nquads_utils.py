"""N-Quads serialization — term quoting on top of the :mod:`triplets.iri` absolute rules.

The IRI rules (what becomes a subject IRI, which namespace a KEY or enum
takes, what is a literal) live in ``triplets.iri``; this module only wraps the
results in ``<>`` / ``"..."^^<datatype>`` / ``"..."@tag``. ``nquads_pandas`` / ``nquads_polars``
do the same vectorized through ``iri_pandas`` / ``iri_polars``.
"""
from ..iri import (absolute_id, absolute_value, datatypes, languages, namespaces, rdf_map_entries,
                   value_prefixes, value_types)


def escape_literal(text):
    """N-Triples string escaping (backslash, quote, newline, carriage return)."""
    return text.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n').replace('\r', '\\r')


def make_subject(id_val):
    """ID → ``<urn:uuid:…>`` (an absolute IRI passes through)."""
    return f"<{absolute_id(id_val)}>"


def make_object(key, value, namespaces=None, value_types=None, datatypes=None, languages=None, value_prefixes=None):
    """VALUE → ``<iri>`` or ``"literal"[^^<datatype> | @tag]`` per :func:`triplets.iri.absolute_value`
    and :func:`triplets.iri.languages`."""
    kind, payload = absolute_value(key, value, namespaces, value_types, datatypes, value_prefixes=value_prefixes)
    if kind == "iri":
        return f"<{payload}>"
    escaped = escape_literal(value)
    if payload:
        return f'"{escaped}"^^<{payload}>'
    tag = (languages or {}).get(key)
    return f'"{escaped}"@{tag}' if tag else f'"{escaped}"'


def term_maps(rdf_map):
    """What an N-Quads writer and the qlever loader read of the schema: the maps of the term rules
    (:func:`triplets.iri.absolute_value`) by parameter name, and the language tags."""
    entries = rdf_map_entries(rdf_map)
    return (dict(namespaces=namespaces(entries), value_types=value_types(entries), datatypes=datatypes(rdf_map),
                 value_prefixes=value_prefixes(entries)),
            languages(rdf_map))


def flatten_schema(rdf_map):
    """Flatten the export schema across profiles for human-context lookups.

    The same class/property key repeats per profile with essentially the same
    definition — the first occurrence wins. Complements the ``triplets.iri``
    flat maps (the machine fields); this pulls the human ones.

    Returns
    -------
    key_info : dict
        "Class.attr" → {"description", "multiplicity"} for property entries
        (Attribute / Association / Enumeration).
    class_info : dict
        "Class" → description for class entries.
    """
    entries = rdf_map_entries(rdf_map)
    key_info = {name: {"description": entry.get("description"), "multiplicity": entry.get("multiplicity")}
                for name, entry in entries if entry.get("type") in ("Attribute", "Association", "Enumeration")}
    class_info = {name: entry.get("description") for name, entry in entries if entry.get("type") == "Class"}
    return key_info, class_info
