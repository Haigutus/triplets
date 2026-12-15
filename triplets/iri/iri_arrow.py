"""pyarrow flavor of :func:`triplets.iri.absolute_ids` — a Table in, a Table out, through
``pyarrow.compute`` (no other flavor)."""
import pyarrow
import pyarrow.compute as compute

from . import TYPE_KEY, URI_PREFIX_RE


def _strings(table, name):
    column = table[name]
    return compute.cast(column.combine_chunks() if isinstance(column, pyarrow.ChunkedArray) else column, pyarrow.string())


def _lookup(column, mapping):
    """*mapping* of *column*; null where absent."""
    return compute.take(pyarrow.array(list(mapping.values()), pyarrow.string()),
                        compute.index_in(column, pyarrow.array(list(mapping), pyarrow.string())))


def _prefixed(column, prefix):
    """*prefix* + text where *prefix* is set and the text is not an absolute IRI, else the text."""
    keep = compute.or_kleene(compute.is_null(prefix), compute.match_substring_regex(column, URI_PREFIX_RE.pattern))
    return compute.if_else(compute.fill_null(keep, True), column, compute.binary_join_element_wise(prefix, column, ""))


def absolute_ids(table, class_id_prefixes, reference_value_prefixes):
    """:func:`triplets.iri.absolute_ids` of a Table, with its flat maps."""
    ids, keys, values = (_strings(table, name) for name in ("ID", "KEY", "VALUE"))
    named = _lookup(values, class_id_prefixes)
    typed = compute.and_(compute.and_(compute.equal(keys, TYPE_KEY), compute.is_valid(named)), compute.is_valid(ids))
    smallest = pyarrow.table({"ID": ids.filter(typed), "prefix": named.filter(typed)}).group_by("ID").aggregate(
        [("prefix", "min")])
    id_prefix = compute.take(smallest["prefix_min"], compute.index_in(ids, smallest["ID"].combine_chunks()))
    for name, column in (("ID", _prefixed(ids, id_prefix)), ("VALUE", _prefixed(values, _lookup(keys, reference_value_prefixes)))):
        table = table.set_column(table.schema.get_field_index(name), name, column.cast(table.schema.field(name).type))
    return table
