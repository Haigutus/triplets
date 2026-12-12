"""N-Quads export using pandas — vectorized over the ``triplets.iri`` pandas flavor."""

from io import BytesIO

import pandas

from .._engine_detect import to_pandas
from ..iri import (DESCRIPTION_TYPE, TRIPLETS_NS, TYPE_KEY, UUID_PREFIX, _reference_prefixes, datatypes, iri_pandas,
                   languages, load_rdf_map, namespaces, subject_prefixes, value_prefixes, value_types)


def _escape(series):
    return (series.str.replace("\\", "\\\\", regex=False)
            .str.replace('"', '\\"', regex=False)
            .str.replace("\n", "\\n", regex=False)
            .str.replace("\r", "\\r", regex=False))


def _subject_prefixes(data, prefixes):
    """ID → subject prefix, a Series indexed by the IDs: the prefix of the first ``Type`` row
    of the ID in *data* that names a class in *prefixes* (:func:`~triplets.iri.subject_prefixes`)
    — one class per ID across instances, as the references to it are written. An ID
    without such a row is left out."""
    types = data[(data["KEY"] == TYPE_KEY).fillna(False).astype(bool).to_numpy()]
    by_id = pandas.Series(types["VALUE"].astype(str).map(prefixes).to_numpy(), index=types["ID"].astype(str).to_numpy())
    by_id = by_id[by_id.notna()]
    return by_id[~by_id.index.duplicated()]


def _first_ids(prefixes, ids):
    """IRI (prefix + ID) → ID of the bare *ids*: of several IDs that concatenate to one IRI,
    the first row's."""
    bare = ~iri_pandas.is_iri(ids)
    return dict(zip((prefixes + ids)[bare][::-1], ids[bare][::-1]))


def _subject_ids(data, rdf_map):
    """IRI → bare ID of the subjects the export writes under a class prefix
    (:func:`~triplets.iri.subject_prefixes`, prefix + ID as the readers decode it). The
    subject IRIs only — what a SHACL value node or ``sh:targetNode`` that is a subject is
    looked up in. Of distinct IDs that concatenate to one IRI (one node), the first row's."""
    prefixes = subject_prefixes(load_rdf_map(rdf_map))
    if not prefixes:
        return {}
    typed = _subject_prefixes(to_pandas(data), prefixes)
    return _first_ids(pandas.Series(typed.to_numpy()), pandas.Series(typed.index))


def _node_ids(data, rdf_map):
    """IRI → bare ID for every node the export writes under a schema prefix: an ID of a class in
    :func:`~triplets.iri.subject_prefixes` (:func:`_subject_ids`) and a VALUE of an Association
    with an absolute ``value_prefix``, the IRI as the readers decode it (prefix + ID). The
    inverse the SHACL report and SPARQL result readers and the SHACL path values look up: an
    ID or VALUE that is an absolute IRI in the data is not in it, so it reads back as it is.
    Distinct IDs that concatenate to one IRI are one node, read back as one ID: a subject ID
    over a reference VALUE, the first row's within each. Empty when the schema has no such
    prefix — no bundled schema has one."""
    rdf_map = load_rdf_map(rdf_map)
    references = _reference_prefixes(rdf_map)
    if not references and not subject_prefixes(rdf_map):
        return {}
    data = to_pandas(data)
    referenced = data.loc[(data["KEY"].astype(str).isin(list(references)) & data["VALUE"].notna()).to_numpy()]
    nodes = _first_ids(referenced["KEY"].astype(str).map(references), referenced["VALUE"].astype(str))
    return {**nodes, **_subject_ids(data, rdf_map)}


def export_to_nquads(data, path=None, rdf_map=None, export_to_memory=False, export_undefined=True,
                     undefined_namespace=TRIPLETS_NS):
    """Export triplet DataFrame to N-Quads file.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset with columns [ID, KEY, VALUE, INSTANCE_ID].
    path : str, optional
        Output file path (.nq). Ignored when export_to_memory=True.
    rdf_map : dict or str, optional
        Export schema for proper enum/association detection and literal
        datatype annotations ("400"^^<...XMLSchema#float>) and language tags
        ("text"@en). If None, enumerations won't get namespace and literals stay untyped.
    export_to_memory : bool, default False
        If True, return an in-memory BytesIO (with .name) instead of writing to disk.
    export_undefined : bool, default True
        Keep rows the schema does not account for (unknown class, KEY or enum
        value — every row without a schema); False drops them.
    undefined_namespace : str, default "http://triplets#"
        Namespace those names are written in.
    """
    rdf_map = load_rdf_map(rdf_map)
    maps = dict(namespaces=namespaces(rdf_map), value_types=value_types(rdf_map), datatypes=datatypes(rdf_map),
                value_prefixes=value_prefixes(rdf_map))
    tags = languages(rdf_map)

    unfiltered = data                   # its Type rows decide the subject prefixes
    data = data[data["VALUE"].notna()]  # no object to state (parity with the polars engine)
    # Type "Description" is an rdf:Description element — not a class, so no rdf:type
    data = data[~((data["KEY"] == TYPE_KEY) & (data["VALUE"] == DESCRIPTION_TYPE)).fillna(False).astype(bool)]
    if not export_undefined:
        data = data[iri_pandas.defined(data["KEY"].astype(str), data["VALUE"].astype(str),
                                       maps["namespaces"], maps["value_types"], maps["value_prefixes"])]

    ids = data["ID"].astype(str)
    keys = data["KEY"].astype(str)
    values = data["VALUE"].astype(str)
    instances = data["INSTANCE_ID"].astype(str).where(data["INSTANCE_ID"].notna(), None)
    prefixes = subject_prefixes(rdf_map)
    subjects = iri_pandas.absolute_id(ids, ids.map(_subject_prefixes(unfiltered, prefixes)).fillna(UUID_PREFIX).astype(object)
                                      if prefixes else UUID_PREFIX)

    kind, payload = iri_pandas.absolute_value(keys, values, undefined_namespace=undefined_namespace, **maps)
    is_iri = (kind == "iri").to_numpy()
    typed = payload.notna().to_numpy() & ~is_iri
    objects = '"' + _escape(values) + '"'                     # plain literal by default
    objects[typed] = objects[typed] + "^^<" + payload[typed] + ">"
    if tags:                                                  # a tagged KEY has no datatype: disjoint from typed
        tag = keys.map(tags)
        tagged = tag.notna().to_numpy() & ~is_iri
        objects[tagged] = objects[tagged] + "@" + tag[tagged]
    objects[is_iri] = "<" + payload[is_iri] + ">"

    graphs = ("<" + iri_pandas.by_distinct(instances, iri_pandas.absolute_id) + ">").where(instances.notna(), ".")
    content = _lines("<" + subjects + ">",
                     "<" + iri_pandas.by_distinct(keys, lambda distinct: iri_pandas.absolute_key(
                         distinct, maps["namespaces"], undefined_namespace)) + ">",
                     objects,
                     graphs)

    if export_to_memory:
        buffer = BytesIO(content)
        buffer.name = "export.nq"
        return buffer

    with open(path, "wb") as f:
        f.write(content)


def _lines(subjects, predicates, objects, graphs):
    """Term columns → ``s p o g .\n`` lines as UTF-8 bytes. A row with no graph carries
    ``.`` in *graphs* and comes out as an N-Triples line. Joined in Arrow (one C++ pass);
    in pandas on an install without pyarrow."""
    try:
        import pyarrow
        import pyarrow.compute
    except ImportError:                                   # core install: pandas and lxml only
        quads = subjects + " " + predicates + " " + objects + " " + graphs
        quads = quads.where((graphs == ".").to_numpy(), quads + " .")
        return ("\n".join(quads) + "\n").encode()

    arrays = [pyarrow.array(column, type=pyarrow.string()) for column in (subjects, predicates, objects, graphs)]
    arrays = [array.combine_chunks() if isinstance(array, pyarrow.ChunkedArray) else array
              for array in arrays]
    quads = pyarrow.compute.binary_join_element_wise(*arrays, " ")
    quads = pyarrow.compute.if_else(pyarrow.compute.ends_with(quads, " ."), quads,
                                    pyarrow.compute.binary_join_element_wise(quads, ".", " "))
    offsets = pyarrow.array([0, len(quads)], type=pyarrow.int32())
    joined = pyarrow.compute.binary_join(pyarrow.ListArray.from_arrays(offsets, quads), "\n")
    return joined[0].as_buffer().to_pybytes() + b"\n"
