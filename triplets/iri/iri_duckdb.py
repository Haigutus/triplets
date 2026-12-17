"""duckdb flavor of :mod:`triplets.iri` — SQL expression text in, SQL expression text out, same names.

Only the names the duckdb SHACL engine and :func:`triplets.iri.absolute_ids` use; each is held to ``tests/test_iri.py``
like the other flavors.
"""


from . import (CLASS, ENUM, REFERENCE, GUESS_NAME_RE, ID_PREFIX_RE, ID_REPLACEMENT, IRI_ESCAPES, IRI_UNSAFE_RE, SPLIT_RE,
               TYPE_KEY, URI_PREFIX_RE, UUID_PREFIX)


def _local(column):
    return f"regexp_replace({column}, '{SPLIT_RE.pattern}', '')"


def local_value(column, kind=None):
    """The scalar ``local_value`` rule as SQL; *kind*: None (guess) or one of ``VALUE_KINDS``."""
    if kind in (CLASS, ENUM):
        return _local(column)
    node = f"regexp_replace({column}, '{ID_PREFIX_RE.pattern}', '{ID_REPLACEMENT}')"
    # a namespace IRI ("...#") has no name: keep it whole
    return node if kind == REFERENCE else f"COALESCE(NULLIF(regexp_replace({node}, '{GUESS_NAME_RE.pattern}', ''), ''), {node})"


def is_iri(column):
    """Absolute IRI already; NULL → false, as the scalar."""
    return f"COALESCE(regexp_matches({column}, '{URI_PREFIX_RE.pattern}'), false)"


def encode_iri(column):
    """Percent-encode the characters an IRI may not hold; a text without them as it is."""
    encoded = column
    for char, escape in IRI_ESCAPES.items():
        encoded = f"replace({encoded}, chr({ord(char)}), '{escape}')"
    return f"CASE WHEN regexp_matches({column}, {_text(IRI_UNSAFE_RE.pattern)}) THEN {encoded} ELSE {column} END"


def absolute_id(column):
    """Bare ID → ``urn:uuid:…``, an absolute IRI as it is; then :func:`encode_iri`."""
    return encode_iri(f"CASE WHEN {is_iri(column)} THEN {column} ELSE '{UUID_PREFIX}' || {column} END")


_ORDINAL = "triplets_row_number"


def _text(text):
    return "'" + text.replace("'", "''") + "'"


def _lookup(column, mapping):
    """*mapping* of *column* as a CASE; NULL where absent."""
    if not mapping:
        return "NULL"
    return f"CASE {column} " + " ".join(f"WHEN {_text(name)} THEN {_text(value)}" for name, value in mapping.items()) + " END"


def absolute_ids(relation, class_id_prefixes, reference_value_prefixes, ordered=True):
    """:func:`triplets.iri.absolute_ids` of the SQL *relation*, with its flat maps: a SELECT over
    it, every other column as it is. The smallest ID prefix of each ID is joined from a
    GROUP BY of the Type rows — a small aggregate, nothing registered or written. The join
    keeps no row order: *ordered* numbers the rows of *relation* and sorts by that number."""
    source = f"(SELECT *, row_number() OVER () AS {_ORDINAL} FROM {relation})" if ordered else relation
    value_prefix = _lookup("t.KEY", reference_value_prefixes)
    select = (f"SELECT t.* REPLACE ("
              f"CASE WHEN p.prefix IS NULL OR {is_iri('t.ID')} THEN t.ID ELSE p.prefix || t.ID END AS ID, "
              f"CASE WHEN {value_prefix} IS NULL OR t.VALUE IS NULL OR {is_iri('t.VALUE')} THEN t.VALUE "
              f"ELSE {value_prefix} || t.VALUE END AS VALUE) "
              f"FROM {source} t LEFT JOIN (SELECT ID, min({_lookup('VALUE', class_id_prefixes)}) AS prefix "
              f"FROM {relation} WHERE KEY = {_text(TYPE_KEY)} GROUP BY ID) p ON t.ID = p.ID")
    return f"SELECT * EXCLUDE ({_ORDINAL}) FROM ({select}) ORDER BY {_ORDINAL}" if ordered else select
