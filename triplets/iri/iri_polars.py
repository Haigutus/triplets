"""polars flavor of :mod:`triplets.iri` — column name or Expr in, Expr out, same names.

Pure expressions, no Python UDFs. Columns are expected as Utf8 (cast
Categorical first, as the N-Quads exporter does).
"""
import polars

from . import (CLASS, ENUM, LITERAL, REFERENCE, GUESS_NAME_RE, ID_PREFIX_RE, IRI_ESCAPES, RDF_TYPE, SPLIT_RE, TRIPLETS_NS, TYPE_KEY,
               URI_PREFIX_RE, UUID_PREFIX, UUID_RE)


def _col(column):
    return polars.col(column) if isinstance(column, str) else column


def _local(expr):
    """split_iri's local name only — one regex replace (the hot path of local_key / local_value)."""
    return expr.str.replace(SPLIT_RE.pattern, "")


def split_iri(column):
    """→ (namespace, local) Exprs; namespace "" where there is no delimiter."""
    expr = _col(column)
    return expr.str.extract(f"({SPLIT_RE.pattern})", 1).fill_null(""), _local(expr)


def local_id(column):
    return _col(column).str.replace(ID_PREFIX_RE.pattern, "${1}")     # ID_REPLACEMENT in polars syntax


def local_key(column, type_key=TYPE_KEY):
    expr = _col(column)
    return polars.when(expr == RDF_TYPE).then(polars.lit(type_key)).otherwise(_local(expr))


def local_value(column, kind=None):
    """*kind*: None (guess), one of ``VALUE_KINDS`` for every row, or an Expr of them per row."""
    expr = _col(column)
    if isinstance(kind, str):
        return _local(expr) if kind in (CLASS, ENUM) else local_id(expr)
    node = local_id(expr)
    name = node.str.replace(GUESS_NAME_RE.pattern, "")
    guessed = polars.when(name == "").then(node).otherwise(name)   # a namespace IRI ("...#") has no name
    if kind is None:
        return guessed
    return (polars.when(kind.is_in([CLASS, ENUM])).then(_local(expr))
            .when(kind == REFERENCE).then(local_id(expr))
            .otherwise(guessed))


def is_iri(column):
    return _col(column).str.contains(URI_PREFIX_RE.pattern).fill_null(False)   # null → False, as the scalar


def encode_iri(column):
    return _col(column).str.replace_many(list(IRI_ESCAPES), list(IRI_ESCAPES.values()))   # one Aho-Corasick pass


def decode_iri(column):
    return _col(column).str.replace_many(list(IRI_ESCAPES.values()), list(IRI_ESCAPES))


def absolute_id(column):
    expr = _col(column)
    return encode_iri(polars.when(is_iri(expr)).then(expr).otherwise(polars.lit(UUID_PREFIX) + expr))


def _lookup(expr, mapping, default=None):
    """Expr → mapped Utf8 Expr; an empty mapping is the default for every row."""
    if not mapping:
        return polars.lit(default, dtype=polars.Utf8)
    return expr.replace_strict(mapping, default=default, return_dtype=polars.Utf8)


def absolute_name(column, namespaces=None, undefined_namespace=TRIPLETS_NS):
    expr = _col(column)
    return encode_iri(polars.when(is_iri(expr)).then(expr)
                      .otherwise(_lookup(expr, namespaces, undefined_namespace) + expr))


def absolute_key(column, namespaces=None, undefined_namespace=TRIPLETS_NS):
    expr = _col(column)
    return (polars.when(expr == TYPE_KEY).then(polars.lit(RDF_TYPE))
            .otherwise(absolute_name(expr, namespaces, undefined_namespace)))


def _kinds(key, value_types, value_prefixes):
    """(term rule, value prefix) Exprs: the KEY's kind after :func:`triplets.iri.value_kind`."""
    schema, prefix = _lookup(key, value_types), _lookup(key, value_prefixes)
    named = (schema == REFERENCE) & (prefix == "")
    return polars.when(named.fill_null(False)).then(polars.lit(ENUM)).otherwise(schema), prefix


def defined(key, value, namespaces=None, value_types=None, value_prefixes=None):
    """Boolean Expr of rows the schema accounts for — see the scalar rule."""
    key, value = _col(key), _col(value)
    (schema, prefix), known = _kinds(key, value_types, value_prefixes), value.is_in(list(namespaces or ()))
    prefixed = (prefix.str.len_chars() > 0).fill_null(False)
    return ((key == TYPE_KEY) & known) | (schema.is_not_null() & ((schema != ENUM) | prefixed | is_iri(value) | known))


def key_rules(key, value_types=None, datatypes=None, value_prefixes=None):
    """What the schema says of a KEY, as a struct Expr (schema, prefix, datatype): one column a plan
    materializes once for :func:`absolute_value`, whose branches read it many times."""
    key = _col(key)
    schema, prefix = _kinds(key, value_types, value_prefixes)
    datatype = _lookup(key, {name: datatype for name, datatype in (datatypes or {}).items() if datatype})
    return polars.struct(schema.alias("schema"), prefix.alias("prefix"), datatype.alias("datatype"))


def absolute_value(key, value, namespaces=None, value_types=None, datatypes=None, undefined_namespace=TRIPLETS_NS,
                   value_prefixes=None, rules=None):
    """→ ``(kind, payload)`` Exprs; same branch order as the scalar rule. *rules*: the column of
    :func:`key_rules` when the plan holds it."""
    key, value = _col(key), _col(value)
    rules = _col(rules) if rules is not None else key_rules(key, value_types, datatypes, value_prefixes)
    schema, prefix, datatype = (rules.struct.field(name) for name in ("schema", "prefix", "datatype"))
    present = value.is_not_null()                        # a null VALUE is no term: ("literal", null)
    is_type = (key == TYPE_KEY) & present
    prefixed = ((schema == ENUM) | (schema == REFERENCE)) & (prefix.str.len_chars() > 0).fill_null(False) & present
    enum, reference = (schema == ENUM) & present & ~prefixed, (schema == REFERENCE) & present & ~prefixed
    typed = (schema == LITERAL) & present
    undefined_ref = schema.is_null() & (is_iri(value) | value.str.contains(UUID_RE.pattern))

    kind = (polars.when(is_type | enum | reference | prefixed | undefined_ref).then(polars.lit("iri"))
            .otherwise(polars.lit(LITERAL)))
    payload = (polars.when(prefixed).then(encode_iri(polars.when(is_iri(value)).then(value).otherwise(prefix + value)))
               .when(is_type | enum).then(absolute_name(value, namespaces, undefined_namespace))
               .when(reference | undefined_ref).then(absolute_id(value))
               .when(typed).then(datatype)
               .otherwise(polars.lit(None, dtype=polars.Utf8)))
    return kind, payload


def absolute_ids(data, class_id_prefixes, reference_value_prefixes):
    """:func:`triplets.iri.absolute_ids` of a DataFrame or LazyFrame (kept lazy), with its flat maps.
    The smallest ID prefix of an ID is a window over its rows: no join, no added column."""
    ids, keys, values = (polars.col(name).cast(polars.Utf8) for name in ("ID", "KEY", "VALUE"))
    id_prefix = polars.when(keys == TYPE_KEY).then(_lookup(values, class_id_prefixes)).min().over("ID")
    value_prefix = _lookup(keys, reference_value_prefixes)
    # an Enum cannot hold the new IRIs: its column becomes String
    dtypes = {name: polars.String if isinstance(dtype, polars.Enum) else dtype
              for name, dtype in data.collect_schema().items()}
    return data.with_columns(
        polars.when(id_prefix.is_null() | is_iri(ids)).then(ids).otherwise(id_prefix + ids).cast(dtypes["ID"]).alias("ID"),
        polars.when(value_prefix.is_null() | is_iri(values)).then(values).otherwise(value_prefix + values)
        .cast(dtypes["VALUE"]).alias("VALUE"))
