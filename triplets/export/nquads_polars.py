"""N-Quads export using polars — lazy expression plan, fully vectorized."""

import logging
from io import BytesIO

import polars as pl

from .. import iri
from ..iri import (DESCRIPTION_TYPE, TRIPLETS_NS, TYPE_KEY, UUID_PREFIX, datatypes, iri_polars, languages, load_rdf_map,
                   namespaces, value_prefixes, value_types)

logger = logging.getLogger(__name__)


ID_PREFIX = "ID_PREFIX"
"""Column a streamed reader carries for a schema with :func:`~triplets.iri.class_id_prefixes`:
the ID prefix of the row's ID (:func:`_id_prefixes`), null for ``urn:uuid:`` — the class's
absolute ID prefix, not one of the CIM XML forms in ``iri.ID_PREFIXES``."""
VALUE_ID_PREFIX = "VALUE_ID_PREFIX"
"""Its twin for the row's VALUE: the ID prefix of the ID a reference VALUE names, null for
``urn:uuid:``."""


def _id_prefixes(data, class_id_prefixes):
    """[ID, ID_PREFIX] (lazy) of the IDs with a ``Type`` row naming a class in *class_id_prefixes*
    (:func:`~triplets.iri.class_id_prefixes`): the prefix of the first such row of the ID — one
    class per ID across instances, as the references to it are written."""
    return (data.lazy().filter(pl.col("KEY").cast(pl.Utf8) == TYPE_KEY)
            .select(pl.col("ID").cast(pl.Utf8), pl.col("VALUE").cast(pl.Utf8).replace_strict(
                class_id_prefixes, default=None, return_dtype=pl.Utf8).alias(ID_PREFIX))
            .drop_nulls(ID_PREFIX).unique("ID", keep="first", maintain_order=True))


def _first_ids(rows):
    """IRI (ID_PREFIX + ID) → ID of the bare IDs of the collected [ID, ID_PREFIX] *rows*: of
    several IDs that concatenate to one IRI, the first row's."""
    return dict(zip((rows[ID_PREFIX] + rows["ID"]).to_list()[::-1], rows["ID"].to_list()[::-1]))


def _iri_maps(data, rdf_map):
    """``triplets.export._iri_maps`` of a polars DataFrame or LazyFrame (*rdf_map* a dict)."""
    class_id_prefixes = iri.class_id_prefixes(rdf_map)
    reference_value_prefixes = iri._reference_value_prefixes(rdf_map)
    id_prefixes = (_id_prefixes(data, class_id_prefixes) if class_id_prefixes else pl.LazyFrame(
        schema={"ID": pl.Utf8, ID_PREFIX: pl.Utf8})).filter(~iri_polars.is_iri("ID"))
    reference_rows = data.lazy().select(pl.col("KEY", "VALUE").cast(pl.Utf8)).filter(
        pl.col("KEY").is_in(list(reference_value_prefixes)) & pl.col("VALUE").is_not_null()
        & ~iri_polars.is_iri("VALUE")).select(
        pl.col("VALUE").alias("ID"),
        pl.col("KEY").replace_strict(reference_value_prefixes, default=None, return_dtype=pl.Utf8).alias(ID_PREFIX))
    id_prefixes, reference_rows = pl.collect_all([id_prefixes, reference_rows])
    bare = (UUID_PREFIX + id_prefixes["ID"]).to_list()
    iri_to_id = {**dict(zip(bare, bare)), **_first_ids(id_prefixes)}
    return iri_to_id, {**_first_ids(reference_rows), **iri_to_id}


def _quads(data, maps, tags, export_undefined=True, undefined_namespace=TRIPLETS_NS):
    """Triplets frame → collected quads frame [s, p, o, g, end].

    The shared formatting core: the whole-frame export and the per-batch
    streaming writer run the same expression plan. Every output line depends
    only on its own row plus the static schema metadata, which is what makes
    N-Quads chunkable. Term rules come from ``triplets.iri``; only the
    ``<>`` / literal quoting happens here."""
    escaped = (pl.col("VALUE")
               .str.replace_all("\\", "\\\\", literal=True)
               .str.replace_all('"', '\\"', literal=True)
               .str.replace_all("\n", "\\n", literal=True)
               .str.replace_all("\r", "\\r", literal=True))
    plain_literal = pl.format('"{}"', escaped)
    if tags:                                             # a tagged KEY has no datatype: only plain literals carry @tag
        tag = pl.col("KEY").replace_strict(tags, default=None, return_dtype=pl.Utf8)
        plain_literal = pl.when(tag.is_not_null()).then(pl.format('"{}"@{}', escaped, tag)).otherwise(plain_literal)

    # an ID of a class with an ID prefix (the ID_PREFIX / VALUE_ID_PREFIX column) is prefix + ID,
    # as ID and as reference VALUE
    columns = data.collect_schema().names()
    id_prefix, value_id_prefix = (pl.col(column).fill_null(UUID_PREFIX) if column in columns else UUID_PREFIX
                                  for column in (ID_PREFIX, VALUE_ID_PREFIX))
    kind, payload = iri_polars.absolute_value("KEY", "VALUE", undefined_namespace=undefined_namespace,
                                              value_id_prefix=value_id_prefix, **maps)
    subject = pl.format("<{}>", iri_polars.absolute_id("ID", id_prefix))
    predicate = pl.format("<{}>", iri_polars.absolute_key("KEY", maps["namespaces"], undefined_namespace))
    objects = (pl.when(pl.col("_kind") == "iri").then(pl.format("<{}>", pl.col("_payload")))
               .when(pl.col("_payload").is_not_null())
               .then(pl.format('"{}"^^<{}>', escaped, pl.col("_payload")))
               .otherwise(plain_literal))
    # a null INSTANCE_ID writes no graph term (an N-Triples line), same as the pandas writer
    graph = (pl.when(pl.col("INSTANCE_ID").is_null()).then(pl.lit("."))
             .otherwise(pl.format("<{}> .", iri_polars.absolute_id("INSTANCE_ID"))))

    # one lazy plan: stringify (KEY/INSTANCE_ID may be Categorical), filter
    # null VALUE rows, materialize the value classification once (its
    # conditions would otherwise be re-evaluated per when-branch), build the
    # four quad terms (the graph column carries the "." terminator) as
    # separate columns, collect once.
    # The aliases are required (not cosmetic): several terms auto-name to
    # "literal" and collide in select otherwise.
    return (data.lazy()
            .with_columns(pl.col("ID", "KEY", "VALUE", "INSTANCE_ID").cast(pl.Utf8))
            .filter(pl.col("VALUE").is_not_null())
            # Type "Description" is an rdf:Description element — not a class, so no rdf:type
            .filter(~((pl.col("KEY") == TYPE_KEY) & (pl.col("VALUE") == DESCRIPTION_TYPE)))
            .filter(pl.lit(True) if export_undefined
                    else iri_polars.defined("KEY", "VALUE", maps["namespaces"], maps["value_types"], maps["value_prefixes"]))
            .with_columns(kind.alias("_kind"), payload.alias("_payload"))
            .select(subject.alias("s"), predicate.alias("p"), objects.alias("o"),
                    graph.alias("g"))
            .collect())


def _maps(rdf_map):
    """The flat schema maps the term rules take, the language tags the literal quoting
    takes and the class ID prefixes, built once per export."""
    rdf_map = load_rdf_map(rdf_map)
    return (dict(namespaces=namespaces(rdf_map), value_types=value_types(rdf_map), datatypes=datatypes(rdf_map),
                 value_prefixes=value_prefixes(rdf_map)),
            languages(rdf_map), iri.class_id_prefixes(rdf_map))


def export_to_nquads(data, path=None, rdf_map=None, export_to_memory=False, export_undefined=True,
                     undefined_namespace=TRIPLETS_NS):
    """Export triplet DataFrame to N-Quads file.

    Parameters
    ----------
    data : polars.DataFrame
        Triplet dataset with columns [ID, KEY, VALUE, INSTANCE_ID].
    path : str, optional
        Output file path (.nq). Ignored when export_to_memory=True.
    rdf_map : dict or str, optional
        Export schema for proper enum/association detection and literal
        datatype annotations ("400"^^<...XMLSchema#float>) and language tags ("text"@en).
    export_to_memory : bool, default False
        If True, return an in-memory BytesIO (with .name) instead of writing to disk.
    export_undefined : bool, default True
        Keep rows the schema does not account for (unknown class, KEY or enum
        value — every row without a schema); False drops them.
    undefined_namespace : str, default "http://triplets#"
        Namespace those names are written in.
    """
    maps, tags, class_id_prefixes = _maps(rdf_map)
    if class_id_prefixes:
        by_id = _id_prefixes(data, class_id_prefixes)
        data = (data.lazy().with_columns(pl.col("ID", "VALUE").cast(pl.Utf8))
                .join(by_id, on="ID", how="left", maintain_order="left")
                .join(by_id.rename({"ID": "VALUE", ID_PREFIX: VALUE_ID_PREFIX}), on="VALUE", how="left",
                      maintain_order="left"))
    quads = _quads(data, maps, tags, export_undefined, undefined_namespace)

    # write straight from Rust with a space separator — the CSV writer joins
    # the columns into "<s> <p> <o> <g> ." per row. No Python string
    # materialization, no outer pl.format (~2.3x faster than collect → to_list
    # → "\n".join). quote_style="never" keeps each term verbatim (literals
    # carry their own quotes / internal spaces, no CSV escaping wanted).
    if export_to_memory:
        buffer = BytesIO()
        quads.write_csv(buffer, include_header=False, quote_style="never", separator=" ")
        buffer.name = "export.nq"
        buffer.seek(0)
        return buffer

    quads.write_csv(path, include_header=False, quote_style="never", separator=" ")


def write_nquads_batches(reader, handle, rdf_map=None, export_undefined=True, undefined_namespace=TRIPLETS_NS):
    """Stream a ``pyarrow.RecordBatchReader`` into an open binary handle.

    One batch is formatted and written at a time, so memory stays bounded by
    a single batch regardless of the total size — the out-of-core export
    counterpart of ``parse_batches``. The schema metadata is resolved once.
    An ID's prefix comes from its ``Type`` row, which any batch may hold: for a
    schema with :func:`~triplets.iri.class_id_prefixes` the reader carries it per
    row, of the ID in an :data:`ID_PREFIX` column and of the VALUE in a
    :data:`VALUE_ID_PREFIX` column (the DuckDB connection export joins both in its
    query), else the export raises ValueError.
    """
    maps, tags, class_id_prefixes = _maps(rdf_map)
    missing = [column for column in (ID_PREFIX, VALUE_ID_PREFIX) if column not in reader.schema.names]
    if class_id_prefixes and missing:
        raise ValueError(f"the schema gives classes an ID prefix (attrib value_prefix http://…): a streamed "
                         f"N-Quads export needs the {ID_PREFIX} and {VALUE_ID_PREFIX} columns of each row's "
                         f"ID and VALUE, missing {missing} — export a table or a DuckDB connection")
    for batch in reader:
        _quads(pl.from_arrow(batch), maps, tags, export_undefined, undefined_namespace).write_csv(
            handle, include_header=False, quote_style="never", separator=" ")
