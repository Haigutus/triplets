"""pyarrow flavor of :func:`triplets.iri.absolute_ids` — a Table in, a Table out, through
``pyarrow.compute`` (no other flavor)."""
import pyarrow
import pyarrow.compute as compute

from . import TYPE_KEY, URI_PREFIX_RE


def _lookup(column, mapping):
    """*mapping* of *column*; null where absent."""
    return compute.take(pyarrow.array(list(mapping.values()), column.type),
                        compute.index_in(column, pyarrow.array(list(mapping), column.type)))


def _prefixed(column, prefix):
    """*prefix* + text where *prefix* is set and the text is not an absolute IRI, else the text;
    None when no row changes."""
    keep = compute.fill_null(compute.or_kleene(compute.is_null(prefix),
                                               compute.match_substring_regex(column, URI_PREFIX_RE.pattern)), True)
    if compute.all(keep, min_count=0).as_py():   # an empty column changes nothing
        return None
    joined = compute.binary_join_element_wise(prefix, column, pyarrow.scalar("", column.type))
    return compute.if_else(keep, column, joined)


def absolute_ids(table, class_id_prefixes, reference_value_prefixes):
    """:func:`triplets.iri.absolute_ids` of a Table, with its flat maps; *table* itself when no
    row changes. A changed column keeps its type (a ``null`` column never changes)."""
    # chunk by chunk, never combined: a column over 2 GiB has no 32-bit offsets in one array;
    # large_string only when the table has it (string groups and joins faster)
    text = (pyarrow.large_string() if any(pyarrow.types.is_large_string(table.schema.field(name).type)
                                          for name in ("ID", "KEY", "VALUE")) else pyarrow.string())
    ids, keys, values = (compute.cast(table[name], text) for name in ("ID", "KEY", "VALUE"))
    named = _lookup(values, class_id_prefixes)
    typed = compute.and_(compute.and_(compute.equal(keys, TYPE_KEY), compute.is_valid(named)), compute.is_valid(ids))
    smallest = pyarrow.table({"ID": ids.filter(typed), "prefix": named.filter(typed)}).group_by("ID").aggregate(
        [("prefix", "min")])
    id_prefix = compute.take(smallest["prefix_min"], compute.index_in(ids, smallest["ID"]))
    for name, column in (("ID", _prefixed(ids, id_prefix)), ("VALUE", _prefixed(values, _lookup(keys, reference_value_prefixes)))):
        if column is not None:
            table = table.set_column(table.schema.get_field_index(name), name, column.cast(table.schema.field(name).type))
    return table
