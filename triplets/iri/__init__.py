"""The triplet ↔ IRI contract — one definition for ID, KEY and VALUE.

Instance data in a triplet frame is stored *local*: bare IDs, ``Class.attr``
KEYs, local-name VALUEs (W3C: *local name*). RDF serializations (N-Quads,
SPARQL stores, SHACL reports) are *absolute*: absolute IRIs. This package owns
both directions.

Which function for which column
-------------------------------
=====================================  ==============================  ==================
column / context                       local                           absolute
=====================================  ==============================  ==================
``ID``, ``INSTANCE_ID``, focus, graph  ``local_id``                    ``absolute_id``
``KEY``                                ``local_key``                   ``absolute_key``
``VALUE``                              ``local_value(iri, kind)``      ``absolute_value``
namespace + local name of any IRI      ``split_iri``                   —
=====================================  ==============================  ==================

One split, :func:`split_iri`, underlies every name. Two policies sit on top: a
*name* (KEY, class, enum value) always drops its namespace — the schema restores it;
a *node* (ID, reference) drops only what a convention restores (:func:`local_id`:
``urn:uuid:``, ``#_``, ``#``, ``_``) and otherwise stays whole. The local form is for people
working on imported data; where local names collide (``type`` is both
``rdf:type`` and ``dcterms:type``), only the absolute form is exact.

Local rules are schema-free (a parse has no schema). Absolute rules take the
flat maps built from the export schema — :func:`namespaces`, :func:`value_types`,
:func:`value_prefixes`, :func:`class_id_prefixes`, :func:`datatypes`, :func:`languages`,
:func:`prefixes`, one dict each, only the ones a call site needs. The schema entry type decides the serialisation form (Attribute → literal,
Association → reference, Enumeration → enum IRI); ``xsd:type`` only annotates literals —
any prefixed name or IRI, expanded by the schema's ``ProfileNamespaceMap`` — and
``language`` tags them instead (a tagged literal has no datatype annotation). A name
the schema does not declare — every name without a schema — takes
``undefined_namespace`` (``http://triplets#`` unless the caller says otherwise).

:doc:`/guides/terminology` maps these words (ID, KEY, VALUE, ID prefix, ``value_prefix``) to the
RDF and SHACL ones.

Flavors: :mod:`triplets.iri.iri_pandas`, :mod:`triplets.iri.iri_polars` and
:mod:`triplets.iri.iri_duckdb` implement the same names over Series / Expr /
SQL text (:func:`absolute_ids` also over a pyarrow Table, :mod:`triplets.iri.iri_arrow`). The cython parser and the qlever C++ ingest mirror the same rules
natively. All of them are held to one case
table in ``tests/test_iri.py`` — the scalar functions here are the readable
definition, the table is the contract.

This module imports only the standard library: the parser imports it on
every file.
"""
import importlib
import json
import re
from urllib.parse import urljoin

CIM_NS = "http://iec.ch/TC57/CIM100#"
RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
RDF_TYPE = RDF_NS + "type"
RDFS_NS = "http://www.w3.org/2000/01/rdf-schema#"
XSD_NS = "http://www.w3.org/2001/XMLSchema#"
XML_NS = "http://www.w3.org/XML/1998/namespace"
SH_NS = "http://www.w3.org/ns/shacl#"
PROV_NS = "http://www.w3.org/ns/prov#"
DCTERMS_NS = "http://purl.org/dc/terms/"
SCHEMA_ORG_NS = "https://schema.org/"
TRIPLETS_NS = "http://triplets#"

TYPE_KEY = "Type"
"""KEY of the typed-node element name — the one type CIM XML writes as the object element."""
DESCRIPTION_TYPE = "Description"
"""``Type`` VALUE of an ``rdf:Description`` element: no typed-node shorthand, so not a class —
exported as ``rdf:Description`` in CIM XML and as no ``rdf:type`` in N-Quads."""

METADATA_TYPES = ("NamespaceMap", "Distribution")
"""``Type`` VALUEs of the objects the parsers add to every file (its namespace prefixes, its
file name): not model content."""
DISTRIBUTION_KEYS = (TYPE_KEY, "label", "fileName", "belongsToContainer")
"""Every KEY of the ``Distribution`` object the parsers write (``label`` always): a
``dcat:Distribution`` of the data has other properties, or is referenced."""

UUID_PREFIX = "urn:uuid:"
ID_PREFIXES = ("urn:uuid:", "#_", "#", "_")      # longest first; exactly one is stripped ("#x" references rdf:ID="x")
ID_REPLACEMENT = r"\1"                            # what ID_PREFIX_RE is replaced with: the character after a bare "#"
URI_PREFIXES = ("http://", "https://", "urn:")

# Flavors consume ``.pattern`` — keep case and anchors inside the pattern text,
# never in flags, so pandas / polars / duckdb / C++ see the same regex.
# a bare "#" is a prefix only when something follows (group 1; "#" alone is the document itself)
ID_PREFIX_RE = re.compile("^(?:" + "|".join(re.escape(prefix) + ("(.)" if prefix == "#" else "")
                                            for prefix in ID_PREFIXES) + ")")
URI_PREFIX_RE = re.compile("^(?:" + "|".join(map(re.escape, URI_PREFIXES)) + ")")
SPLIT_RE = re.compile(r"^(?:.*[#/]|urn:.*:)")  # the namespace: up to the last "#" or "/", else a URN's last ":"
GUESS_NAME_RE = re.compile(r"^http.*#(?:.*/)?")   # local_value guess: split_iri's namespace, only for http IRIs with a "#"; an empty rest keeps the value whole
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
"""Canonical lowercase mRID — :func:`absolute_value` reads such a VALUE of a KEY the schema does not define as a reference."""
REFERENCE_LIKE = re.compile(
    r"(?:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"|\w+://\S+|urn:\S+|[A-Za-z]\w*\.\w+)$")
"""Loose "looks like a reference" heuristic for SHACL nodeKind when the schema
says nothing about a key. Not the RDF term rule — :func:`absolute_value` uses :data:`UUID_RE`."""

LANGUAGE_TAG_RE = re.compile(r"^[A-Za-z]{1,8}(?:-[A-Za-z0-9]{1,8})*$")
"""BCP 47 language tag well-formedness (``en``, ``en-GB``) — the shape :func:`languages` accepts."""

IRI_UNSAFE = "".join(map(chr, range(0x21))) + '<>"{}|^`\\'
"""Characters an N-Triples / SPARQL IRIREF may not hold (controls, space, ``<>"{}|^`\\``)."""
IRI_UNSAFE_RE = re.compile(r'[\x00-\x20<>"{}|^`\\]')
IRI_ESCAPES = {char: f"%{ord(char):02X}" for char in IRI_UNSAFE}
IRI_ESCAPE_RE = re.compile("|".join(IRI_ESCAPES.values()))


# ── local (schema-free) ──────────────────────────────────────────────────────

def local_id(text):
    """``urn:uuid:x`` / ``#_x`` / ``#x`` / ``_x`` → ``x``. One prefix, longest first; a lone
    ``#`` stays. None → None."""
    if text is None:
        return None
    text = str(text)
    for prefix in ID_PREFIXES:          # a startswith loop beats ID_PREFIX_RE.sub per call
        if text.startswith(prefix) and text != "#":
            return text[len(prefix):]
    return text


def split_iri(iri):
    """IRI → ``(namespace, local name)``, lossless (``namespace + local == iri``): cut after
    the last ``#`` or ``/``, else after a ``urn:``'s last ``:``; neither → ``("", iri)``.
    None → ``(None, None)``. The one split every name rule uses (flavors: :data:`SPLIT_RE`).

    The CIM XML parsers get KEY and ``Type`` VALUE from element tags, where XML has already
    split the QName (lxml ``{ns}local``, pugixml ``prefix:local``); this is the same split
    for an IRI string — an XML local name holds neither ``#`` nor ``/``.
    """
    if iri is None:
        return None, None
    iri = str(iri)
    cut = max(iri.rfind("#"), iri.rfind("/"))
    if cut < 0 and iri.startswith("urn:"):
        cut = iri.rfind(":")
    return iri[:cut + 1], iri[cut + 1:]


def local_key(iri, type_key=TYPE_KEY):
    """Predicate → KEY: ``rdf:type`` → *type_key*, else the :func:`split_iri` local name."""
    if iri is None:
        return None
    return type_key if str(iri) == RDF_TYPE else split_iri(iri)[1]


CLASS, ENUM, REFERENCE, LITERAL = "class", "enum", "reference", "literal"
VALUE_KINDS = (CLASS, ENUM, REFERENCE)
"""``local_value`` kinds: ``class`` (a ``Type`` VALUE) and ``enum`` are names,
``reference`` a node; ``None`` guesses without a schema."""
TERM_KINDS = (*VALUE_KINDS, LITERAL)
"""The kind of a VALUE or ID term: a :data:`VALUE_KINDS` IRI or a ``literal`` (the
``value_types`` kind of an Attribute KEY) — the VALUE_KIND / ID_KIND column values."""


def name_kind(name):
    """The kind of an IRI held as its local name, schema-free: ``enum`` for the CIM
    enumeration value form ``Enumeration.value``, else ``class``."""
    return ENUM if "." in name else CLASS


def local_value(iri, kind=None):
    """VALUE IRI → local VALUE by *kind*:

    - ``"class"`` / ``"enum"`` → a name: the :func:`split_iri` local name.
    - ``"reference"`` → a node: :func:`local_id` (other namespaces stay whole).
    - ``None`` — no schema, guess: :func:`local_id`, then an ``http(s)`` IRI with a ``#`` is
      taken as a name (enum / class: ``Kind.value``, its :func:`split_iri` local name);
      anything else stays whole (``/``-only IRIs are external references, a namespace IRI
      ending in ``#`` or ``/`` has no name). None → None.
    """
    if iri is None:
        return None
    if kind in (CLASS, ENUM):
        return split_iri(iri)[1]
    iri = local_id(iri)
    if kind is None and iri.startswith("http") and "#" in iri:
        return split_iri(iri)[1] or iri
    return iri


def is_iri(text):
    """Absolute IRI already (``http://``, ``https://``, ``urn:``)."""
    return text is not None and str(text).startswith(URI_PREFIXES)


def is_absolute(text):
    """Absolute for resolution and the RDFS tools: :func:`is_iri`, or any ``scheme://`` IRI
    (``file://`` too). A prefixed name (``cim:Foo``) or ``M:1..1`` is not."""
    return is_iri(text) or (text is not None and "://" in str(text))


def resolve_iri(reference, base):
    """RDF/XML reference → absolute IRI against *base* (``xml:base``, else the document URI),
    RFC 3986: an absolute IRI passes through, ``#frag`` / ``""`` → base without its fragment
    + reference, else a relative-path join. No *base* → unchanged. None → None."""
    if reference is None or not base or is_iri(reference):
        return reference
    if reference == "" or reference.startswith("#"):
        return base.split("#", 1)[0] + reference
    return urljoin(base, reference)


def encode_iri(text):
    """Percent-encode the characters an IRI may not hold, so a schema reference / enum
    value stays an IRI whatever its text (``a b`` → ``a%20b``). None → None."""
    if text is None or not IRI_UNSAFE_RE.search(text):
        return text
    return IRI_UNSAFE_RE.sub(lambda match: IRI_ESCAPES[match.group()], text)


def decode_iri(text):
    """Inverse of :func:`encode_iri` for IRI terms read back from RDF — only those escapes.
    None → None."""
    if text is None or "%" not in text:
        return text
    return IRI_ESCAPE_RE.sub(lambda match: chr(int(match.group()[1:], 16)), text)


# ── flat maps from the export schema ──────────────────────────────────────────

def load_rdf_map(rdf_map):
    """Export schema: dict or JSON path → dict. ``None`` → ``{}``."""
    if rdf_map is None:
        return {}
    if isinstance(rdf_map, dict):
        return rdf_map
    with open(rdf_map) as file:
        return json.load(file)


_SCHEMA_METADATA = ("ProfileMetadata", "ProfileNamespaceMap")
"""A profile's own description and prefixes, in a section or at a flat schema's root:
neither a profile section nor a schema name."""


def _is_section(value):
    """A profile section — a dict of entries; an entry is a dict with a ``type`` string
    (a section may hold an entry *named* ``type``)."""
    return isinstance(value, dict) and not isinstance(value.get("type"), str)


def _sections(rdf_map):
    """The rdf_map's profile section keys, in schema order."""
    return [name for name, value in rdf_map.items() if name not in _SCHEMA_METADATA and _is_section(value)]


def _root_entries(rdf_map):
    """The rdf_map's root entries — an unsectioned, hand-made schema (a sectioned bundle has none)."""
    return {name: entry for name, entry in rdf_map.items()
            if name not in _SCHEMA_METADATA and isinstance(entry, dict) and not _is_section(entry)}


def rdf_map_entries(rdf_map):
    """Every ``(name, entry)`` of the schema: the root entries, then each profile section's in
    schema order — reversed so a dict comprehension over it keeps the FIRST (a dict keeps the
    last write). A name both the root and a section define takes the root entry: the root is
    what validation reads by default (``rdf_map_scope=None``)."""
    rdf_map = load_rdf_map(rdf_map)
    sources = [_root_entries(rdf_map), *(rdf_map[name] for name in _sections(rdf_map))]
    return [(name, entry) for entries in sources for name, entry in entries.items()
            if isinstance(entry, dict) and name not in _SCHEMA_METADATA][::-1]


def namespaces(rdf_map):
    """name → namespace IRI, every entry (classes, keys, enum values, datatypes)."""
    return {name: entry["namespace"] for name, entry in rdf_map_entries(rdf_map) if entry.get("namespace")}


def key_types(rdf_map):
    """name → ``{"type": …, "stereotype": [...], "rdf:type": [...]}``: the entry type (Class | Attribute |
    Association | Enumeration | EnumerationValue | ExternalValue | Primitive | CIMDatatype | …) and whichever of the
    RDFS source lists (``cims:stereotype``, ``rdf:type``) the entry carries."""
    return {name: {field: entry[field] for field in ("type", "stereotype", "rdf:type") if field in entry}
            for name, entry in rdf_map_entries(rdf_map) if entry.get("type")}


def prefixes(rdf_map):
    """prefix → namespace IRI from every ``ProfileNamespaceMap`` (the root's, then each profile
    section's in schema order; first binding wins); ``xsd``, ``rdf`` and ``rdfs`` are built in
    where no map binds them — a bundle need not declare ``xsd``."""
    rdf_map = load_rdf_map(rdf_map)
    bound = {}
    for namespace_map in [rdf_map.get("ProfileNamespaceMap"), *(rdf_map[name].get("ProfileNamespaceMap")
                                                                for name in _sections(rdf_map))]:
        for prefix, namespace in (namespace_map or {}).items():
            bound.setdefault(prefix, namespace)
    return {"xsd": XSD_NS, "rdf": RDF_NS, "rdfs": RDFS_NS} | bound


def absolute_datatype(key, text, prefixes):
    """*key*'s ``xsd:type`` text → datatype IRI: an absolute IRI passes through, ``prefix:local``
    → the prefix's namespace + local. A text without a prefix, or with one *prefixes* does not
    bind, raises ValueError naming *key* — the schema is configuration, so a typo fails
    loudly instead of leaving the key untyped."""
    if is_iri(text):
        return text
    prefix, colon, local = text.partition(":")
    if not colon:
        raise ValueError(f"{key}: xsd:type {text!r} has no prefix — write a prefixed name or an absolute IRI")
    if prefix not in prefixes:
        raise ValueError(f"{key}: xsd:type {text!r} — prefix {prefix!r} is not bound in ProfileNamespaceMap")
    return prefixes[prefix] + local


def xsd_base(key, entry, entries, prefixes):
    """The datatype IRI *key*'s values are checked and compared by, from its schema *entry*: its
    expanded ``xsd:type`` when that is an XSD or plain-literal type, else the ``xsd:type`` of the
    datatype entry in *entries* it names (``dataType``, else the IRI's local name — the
    CIMDatatype entry a bundle carries); "" when that entry has none."""
    datatype = absolute_datatype(key, str(entry["xsd:type"]), prefixes)
    if datatype in _PLAIN_DATATYPES or datatype.startswith(XSD_NS):
        return datatype
    support = entries.get(entry.get("dataType")) or entries.get(split_iri(datatype)[1])
    base = support.get("xsd:type") if isinstance(support, dict) else None
    return absolute_datatype(key, str(base), prefixes) if base else ""


_PLAIN_DATATYPES = (XSD_NS + "string", RDF_NS + "langString")
"""No annotation: ``xsd:string`` is the RDF 1.1 default; ``rdf:langString`` needs a language tag."""


def datatypes(rdf_map):
    """KEY → datatype IRI for Attribute entries with an ``xsd:type`` (any prefixed name or IRI,
    expanded by :func:`prefixes`); ``None`` = plain literal (``xsd:string``, ``rdf:langString``,
    hence every KEY :func:`languages` tags — built here too, so its ValueError fires wherever this
    map is built). Annotation / validation only — it never decides whether a value is a literal or an IRI."""
    rdf_map = load_rdf_map(rdf_map)
    bound = prefixes(rdf_map)
    languages(rdf_map)
    return {name: None if datatype in _PLAIN_DATATYPES else datatype
            for name, entry in rdf_map_entries(rdf_map)
            if entry.get("type") == "Attribute" and entry.get("xsd:type")
            and (datatype := absolute_datatype(name, str(entry["xsd:type"]), bound))}


def language_tag(key, tag, declared, prefixes):
    """*key*'s ``language`` → the tag: a well-formed BCP 47 tag on a KEY whose ``xsd:type``
    *declared* is empty or a plain literal (``xsd:string``, ``rdf:langString``), else ValueError
    naming *key* — a language-tagged literal has no other datatype."""
    tag = str(tag)
    if not LANGUAGE_TAG_RE.fullmatch(tag):
        raise ValueError(f"{key}: language {tag!r} is not a BCP 47 language tag (e.g. 'en', 'en-GB')")
    if declared and absolute_datatype(key, str(declared), prefixes) not in _PLAIN_DATATYPES:
        raise ValueError(f"{key}: language {tag!r} with xsd:type {declared!r} — a language-tagged literal "
                         f"has no other datatype; drop xsd:type or use xsd:string")
    return tag


def languages(rdf_map):
    """KEY → language tag, from the first Attribute entry of the KEY that carries a ``language``;
    checked by :func:`language_tag` against the KEY's ``xsd:type`` as :func:`datatypes` resolves
    it (first entry with one). The literal is written ``"text"@tag`` (N-Quads) /
    ``xml:lang="tag"`` (CIM XML), with no datatype annotation."""
    rdf_map = load_rdf_map(rdf_map)
    entries = rdf_map_entries(rdf_map)
    tags = {name: entry["language"] for name, entry in entries
            if entry.get("type") == "Attribute" and entry.get("language")}
    declared = {name: entry["xsd:type"] for name, entry in entries
                if name in tags and entry.get("type") == "Attribute" and entry.get("xsd:type")}
    bound = prefixes(rdf_map)
    return {name: language_tag(name, tag, declared.get(name), bound) for name, tag in tags.items()}


_VALUE_TYPES = {"Attribute": LITERAL, "Association": REFERENCE, "Enumeration": ENUM}


def value_types(rdf_map):
    """KEY → ``"literal"`` | ``"reference"`` | ``"enum"`` by schema entry type; absent = undefined KEY."""
    return {name: _VALUE_TYPES[kind] for name, entry in rdf_map_entries(rdf_map)
            if (kind := entry.get("type")) in _VALUE_TYPES}


def value_prefixes(rdf_map):
    """KEY → the ``attrib.value_prefix`` of an Association or Enumeration that decides its value
    IRIs, as the CIM XML export reads it: an absolute namespace (``http://…#``: namespace +
    value), or ``""`` on an Association (the value is a schema name, resolved like an
    enumeration value). Left out: the CIM XML ID forms (``urn:uuid:``, ``#_``, ``_``) — a
    reference is :func:`absolute_id` in every serialization — and an Enumeration's ``""``,
    which is the enumeration rule already; an entry without ``value_prefix`` as well. Read from
    the first entry of each name, as the profile merge of a validation scope takes it."""
    return {name: prefix for name, entry in dict(rdf_map_entries(rdf_map)).items()
            if (kind := entry.get("type")) in ("Association", "Enumeration")
            and isinstance(attrib := entry.get("attrib"), dict)
            and (prefix := attrib.get("value_prefix")) is not None
            and ((is_iri(prefix) and prefix != UUID_PREFIX) or (prefix == "" and kind == "Association"))}


def class_id_prefixes(rdf_map):
    """Class → the ID prefix of its IDs: the keys are the ``Class`` entries whose
    ``attrib.value_prefix`` (of their ``rdf:about`` IRIs) is an absolute namespace
    (``http://example.org/``). An ID of the class is the IRI prefix + ID, in CIM XML and
    N-Quads alike. Left out: the CIM XML ID forms (``urn:uuid:``, ``#_``, ``_``) — such an ID
    is :func:`absolute_id` in every serialization. Read from the first entry of each name, as
    the profile merge of a validation scope takes it."""
    return {name: prefix for name, entry in dict(rdf_map_entries(rdf_map)).items()
            if entry.get("type") == "Class" and isinstance(attrib := entry.get("attrib"), dict)
            and is_iri(prefix := attrib.get("value_prefix")) and prefix != UUID_PREFIX}


def _reference_value_prefixes(rdf_map):
    """Association → its absolute :func:`value_prefixes` namespace, the one its reference
    VALUEs are written in. The entry types are read only when a namespace is found: no
    bundled schema has one."""
    absolute = {key: prefix for key, prefix in value_prefixes(rdf_map).items() if prefix}
    kinds = value_types(rdf_map) if absolute else {}
    return {key: prefix for key, prefix in absolute.items() if kinds.get(key) == REFERENCE}


def value_kind(kind, prefix):
    """The term rule of a KEY of *kind* with *prefix* from :func:`value_prefixes`: an Association
    whose prefix is ``""`` holds names, resolved as enumeration values; else *kind*."""
    return ENUM if prefix == "" and kind == REFERENCE else kind


# ── absolute (schema-driven) ───────────────────────────────────────────────────

def absolute_id(text):
    """Bare ID / INSTANCE_ID → ``urn:uuid:…``; an absolute IRI passes through; then
    :func:`encode_iri`. None → None."""
    if text is None:
        return None
    return encode_iri(text if is_iri(text) else UUID_PREFIX + text)


def absolute_name(name, namespaces=None, undefined_namespace=TRIPLETS_NS):
    """Local schema name (class, enum value, key) → its namespace + name; an undeclared name takes
    *undefined_namespace*; IRIs / None pass through."""
    if name is None:
        return None
    return encode_iri(name if is_iri(name) else (namespaces or {}).get(name, undefined_namespace) + name)


def absolute_key(key, namespaces=None, undefined_namespace=TRIPLETS_NS):
    """KEY → predicate IRI: ``Type`` → ``rdf:type``, else :func:`absolute_name`."""
    return RDF_TYPE if key == TYPE_KEY else absolute_name(key, namespaces, undefined_namespace)


def defined(key, value, namespaces=None, value_types=None, value_prefixes=None):
    """Does the schema account for this row? ``Type`` → the class is declared; else the KEY is
    declared and, for an enum KEY (:func:`value_kind`), so is the value — unless the KEY gives
    its values a namespace (:func:`value_prefixes`). Without a schema nothing is defined."""
    namespaces, value_types = namespaces or {}, value_types or {}
    if key == TYPE_KEY:
        return value in namespaces
    prefix = (value_prefixes or {}).get(key)
    return key in value_types and (value_kind(value_types[key], prefix) != ENUM or bool(prefix)
                                   or is_iri(value) or value in namespaces)


def absolute_value(key, value, namespaces=None, value_types=None, datatypes=None, undefined_namespace=TRIPLETS_NS,
                   kind=None, value_prefixes=None):
    """VALUE → ``("iri", iri)`` or ``("literal", datatype_iri_or_None)``.

    The term kind (:data:`TERM_KINDS`) is *kind* when given, else the KEY's: Type →
    class, otherwise the schema entry type of the KEY, never the shape of the text.
    class / enum → the name's IRI, reference → :func:`absolute_id` of the value
    (absolute passes through, else ``urn:uuid:``), literal → datatype annotation
    (an Attribute stays a literal even when its text looks like an IRI or a UUID).
    A KEY in *value_prefixes* writes its values in that namespace, or — prefix ``""``
    on an Association — as names (:func:`value_kind`).
    An undefined KEY falls to the shape heuristic: absolute IRI or canonical UUID →
    reference, else plain literal. Quoting and escaping belong to the serializer,
    not here.
    """
    if value is None:                    # no term — same answer as the flavors' null rows
        return LITERAL, None
    kind = kind or (CLASS if key == TYPE_KEY else (value_types or {}).get(key))
    prefix = (value_prefixes or {}).get(key)
    kind = value_kind(kind, prefix)
    if prefix and kind in (ENUM, REFERENCE):
        return "iri", absolute_name(value, undefined_namespace=prefix)
    if kind in (CLASS, ENUM):
        return "iri", absolute_name(value, namespaces, undefined_namespace)
    if kind == REFERENCE:
        return "iri", absolute_id(value)
    if kind == LITERAL:
        return LITERAL, (datatypes or {}).get(key)
    if is_iri(value) or UUID_RE.match(str(value)):
        return "iri", absolute_id(str(value))
    return LITERAL, None


def node_kind(key, value_types):
    """``sh:nodeKind`` by schema entry type, the same rule the exporters apply: Association /
    Enumeration → ``"iri"``, Attribute → ``"literal"``; ``None`` (undefined KEY) → check the
    value form."""
    return {REFERENCE: "iri", ENUM: "iri", LITERAL: LITERAL}.get(value_types.get(key))


_ABSOLUTE_IDS = {"pandas": "iri_pandas", "polars": "iri_polars", "pyarrow": "iri_arrow"}
"""Input flavor → the module of its :func:`absolute_ids`; a DuckDB connection gets the SQL of
:mod:`triplets.iri.iri_duckdb`."""


def absolute_ids(data, rdf_map, *, table=None, schema=None, table_name=None, ordered=True):
    """The triplets with each ID of a class with an ID prefix and each reference VALUE of a KEY
    with an absolute ``value_prefix`` written as the full IRI — the IRIs a parsed file of the
    schema holds, and the ones the N-Quads export writes for the bare text.

    - An ID (not :func:`is_iri`) whose ``Type`` rows name a class in :func:`class_id_prefixes`
      becomes ID prefix + ID in every row of the ID; of several such classes, the smallest
      prefix in text order, so the row order decides nothing. The ID → prefix map is built
      over the whole input, so run the step before any instance filter.
    - A VALUE (not :func:`is_iri`) of an Association with an absolute :func:`value_prefixes`
      namespace becomes ``value_prefix`` + VALUE.

    That is :func:`absolute_id` / :func:`absolute_value`'s prefix without the escaping, which
    the serializers add. Nothing else changes: ``Type`` VALUEs, INSTANCE_ID, nulls, literals,
    a text already absolute, and a reference under a KEY without ``value_prefix`` (it stays
    bare: ``urn:uuid:`` in N-Quads, another node than the prefixed ID). Idempotent; the input
    is never changed.

    *data*: pandas, polars (a LazyFrame stays lazy; an Enum ID / VALUE becomes String, its
    categories lack the IRIs), pyarrow → the same flavor, in the input row order; a DuckDB
    connection → a DuckDB relation over its triplets table (``table`` / ``schema`` /
    ``table_name`` as for the duckdb engine), nothing written, in the table's row order
    through a sort — ``ordered=False`` drops the sort, for a reader of single rows (the
    N-Quads stream). A schema without such a prefix — every bundled one — returns *data*
    itself, unread.
    """
    rdf_map = load_rdf_map(rdf_map)
    id_prefixes, reference_prefixes = class_id_prefixes(rdf_map), _reference_value_prefixes(rdf_map)
    if not id_prefixes and not reference_prefixes:
        return data
    from .._engine_detect import _duckdb_ref, flavor
    kind = flavor(data)
    if kind == "duckdb":
        from . import iri_duckdb
        return data.sql(iri_duckdb.absolute_ids(_duckdb_ref(data, table, schema, table_name), id_prefixes,
                                                reference_prefixes, ordered))
    module = importlib.import_module(f".{_ABSOLUTE_IDS[kind]}", __name__)
    return module.absolute_ids(data, id_prefixes, reference_prefixes)
