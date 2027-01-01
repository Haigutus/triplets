"""CIM difference models (IEC 61970-552 ``dm:DifferenceModel``, ``dcatcim:DifferenceSet`` of the network codes).

The parsers read a difference model as three instances: the header, the removed statements and the added statements. The
header refers to the other two with ``reverseDifferences`` and ``forwardDifferences``. The functions here find the model of
a difference model by its header, ``tools.apply_triplets_diff`` changes the triplets.

One implementation for every input: headers and differences are pandas tables, the tools functions change the model in its
own engine.
"""
import logging
import uuid

import pandas

from .. import tools
from .._engine_detect import as_frame, collected, flavor, instance_text, match_flavor, to_pandas
from .._header import (DIFFERENCE_HEADERS, DIFFERENCE_KEYS, GRAPH_TYPE, HEADER_TYPES, PROFILE_KEYS, SUPERSEDES_KEYS,
                       distribution_labels, get_graph_relations, of_instances, without_metadata)
from ..export import export_to_cimxml
from ..iri import DESCRIPTION_TYPE, TYPE_KEY

logger = logging.getLogger(__name__)

COLUMNS = ["ID", "KEY", "VALUE", "INSTANCE_ID"]


def generate_difference_model(old_data, new_data, metadata=None):
    """The difference model of each model that differs between two versions.

    A model of *new_data* is compared with the model of *old_data* that has the same INSTANCE_ID (a changed copy), else
    with the one that its header refers to: a profile in common, and the same header ID or the superseded one. A model
    with the same objects and header ID gives no difference model, one without its old version is logged as a warning. A
    model that only *old_data* has gives none.

    Parameters
    ----------
    old_data, new_data : pandas.DataFrame, polars.DataFrame, pyarrow.Table or duckdb connection
        The two versions, each model with a ``FullModel`` or ``Dataset`` header.
    metadata : dict, optional
        KEY → VALUE to set in the header, for example ``{"Model.version": "2"}``. The other values are those of the new
        header. The difference model has the ID of the new header, or a new ID when it is the ID of the old header. It
        supersedes the ID of the old header.

    Returns
    -------
    same type as *new_data* (pandas for duckdb)
        Triplets of the difference models, as the parsers read them: three instances for each. The first has the header.
        Its ``reverseDifferences`` (the removed statements) and ``forwardDifferences`` (the added ones) are the IDs of the
        ``Statements`` objects of the other two. An object that has no ``Type`` statement in an instance has the ``Type``
        ``Description``. :func:`export_difference_model` writes the three instances to one file.

    Examples
    --------
    >>> changed = data.copy().set_value_at_key_and_id("ACLineSegment.r", "0.5", line_id)
    >>> difference = generate_difference_model(data, changed)
    """
    old, new = as_frame(collected(old_data)), as_frame(collected(new_data))
    if flavor(old) != flavor(new):
        old, new = to_pandas(old), to_pandas(new)
    old_models, new_models, graphs = _full_models(old), _full_models(new), []
    if not new_models:
        logger.warning("No difference model: the new data has no full model header")
    for ID, INSTANCE_ID, header in new_models:
        found = [model for model in old_models if model[1] == INSTANCE_ID] or _find(old_models, header, {ID, *_superseded(header)})
        if len(found) != 1:
            logger.warning("No difference model for the header %s: the old data has %d models with one of its profiles and with "
                           "this header ID or the one that it supersedes", ID, len(found))
            continue
        old_ID, old_INSTANCE_ID, old_header = found[0]
        if not _same_profile(header, old_header):
            logger.warning("The versions %s and %s have no profile in common: apply_difference_model does not find the model of "
                           "this difference model", old_ID, ID)
        diff = _pandas(tools.diff_triplets(without_metadata(of_instances(old, [old_INSTANCE_ID])),
                                           without_metadata(of_instances(new, [INSTANCE_ID]))))
        diff = diff[~diff["ID"].isin([old_ID, ID])]
        if not diff.empty or ID != old_ID:                # a new header is a version, the next one can refer to it
            graphs += _difference_model(diff, old_ID, header, metadata or {})
    difference = pandas.concat(graphs, ignore_index=True) if graphs else pandas.DataFrame(columns=COLUMNS, dtype="str")
    return match_flavor(difference, new_data)


def apply_difference_model(data, difference):
    """Apply difference models to the full models that they supersede.

    The model of a difference model is the one with the header ID that its header supersedes (``Model.Supersedes``,
    ``previousVersion``) and with one of its profiles. Its triplets change by :func:`triplets.tools.apply_triplets_diff`, its
    header gets the ID and the values of the difference model, and keeps its own profiles. So *difference* can hold a chain, in any order: a
    difference model comes after those that it supersedes. ``preconditions`` are not checked.

    Parameters
    ----------
    data : pandas.DataFrame, polars.DataFrame, pyarrow.Table or duckdb connection
        Triplets of the full models.
    difference : pandas.DataFrame, polars.DataFrame or pyarrow.Table
        Triplets of the difference models, as the parsers or :func:`generate_difference_model` give them.

    Returns
    -------
    same type as *data*
        Changed triplets. A duckdb table is changed in place. A difference model is left out, with a warning in the log,
        when *data* does not have exactly one model for it.

    Examples
    --------
    >>> data = apply_difference_model(pandas.read_RDF("EQ.xml"), pandas.read_RDF("EQ_diff.xml"))
    """
    data = collected(data)
    models = _full_models(data)
    for ID, header, diff in _read_difference_models(difference):
        superseded = _superseded(header)
        model = _only_model(models, header, superseded, ID)
        if model is None:
            continue
        _, INSTANCE_ID, old_header = model
        values = header[header["KEY"] != TYPE_KEY]
        # a difference model can name fewer profiles than the model has objects of: the model keeps its own
        kept = ~old_header["KEY"].isin(values["KEY"]) | old_header["KEY"].isin(PROFILE_KEYS)
        new_header = pandas.concat([old_header[kept].assign(ID=ID), values]).drop_duplicates(COLUMNS[:3])
        data = _change_model(data, INSTANCE_ID, diff, old_header, new_header)
        models = [(ID, INSTANCE_ID, new_header) if other is model else other for other in models]
    return data


def rollback_difference_model(data, difference):
    """Take difference models back: the opposite of :func:`apply_difference_model`, with the same parameters and result.

    The model of a difference model is the one with its header ID and one of its profiles. The header gets the ID of the
    superseded model back and loses the reference to it. The other header values of the superseded model are not in a
    difference model: those of the difference model stay. A difference model that supersedes several models is left out.

    Examples
    --------
    >>> data = rollback_difference_model(data, pandas.read_RDF("EQ_diff.xml"))
    """
    data = collected(data)
    models = _full_models(data)
    for ID, header, diff in reversed(_read_difference_models(difference)):
        superseded = _superseded(header)
        if len(superseded) != 1:
            logger.warning("Difference model %s is left out: it supersedes %d models, not one", ID, len(superseded))
            continue
        model = _only_model(models, header, {ID}, ID)
        if model is None:
            continue
        _, INSTANCE_ID, new_header = model
        old_ID, = superseded
        old_header = new_header[~new_header["KEY"].isin(SUPERSEDES_KEYS)].assign(ID=old_ID)
        opposite = diff.assign(_merge=diff["_merge"].replace({"left_only": "right_only", "right_only": "left_only"}))
        data = _change_model(data, INSTANCE_ID, opposite, new_header, old_header)
        models = [(old_ID, INSTANCE_ID, old_header) if other is model else other for other in models]
    return data


def export_difference_model(difference, rdf_map=None, **options):
    """Write difference models to CIM XML, the three instances of each to one file.

    Checks that *difference* has the structure of a difference model file, then calls
    ``triplets.export.export_to_cimxml(nested_graphs=True)``.

    Parameters
    ----------
    difference : pandas.DataFrame, polars.DataFrame, pyarrow.Table or duckdb connection
        Triplets of the difference models, as the parsers or :func:`generate_difference_model` give them.
    rdf_map : dict or str, optional
        Export schema.
    **options
        The other parameters of ``export_to_cimxml``, such as ``export_type``, ``export_base_path`` and ``export_to_memory``.

    Returns
    -------
    list
        The files, as ``export_to_cimxml`` gives them. Empty, with a warning in the log, when *difference* has no rows.

    Raises
    ------
    ValueError
        If a header does not refer to its removed or added statements, if the data does not have them, or if an instance is
        no part of a difference model, such as a full model. No file is written.

    Examples
    --------
    >>> export_difference_model(generate_difference_model(data, changed), schemas.ENTSOE_CGMES_3_0_0_552_ED1)
    """
    difference = as_frame(collected(difference))
    if not len(difference):
        logger.warning("The difference data is empty: no file is written")
        return []
    relations = get_graph_relations(difference)
    headers = _difference_headers(difference, relations)
    problems = [f"Difference model {ID}: {problem}" for ID, _, _, _, problem in headers if problem]
    parts = {instance_text(INSTANCE_ID) for _, INSTANCE_ID, *_ in headers} | set(relations["INSTANCE_ID_TO"])
    instances = [instance_text(INSTANCE_ID) for INSTANCE_ID in difference["INSTANCE_ID"].unique()]
    others = [INSTANCE_ID for INSTANCE_ID in instances if INSTANCE_ID not in parts]
    if others:
        names = _pandas(distribution_labels(of_instances(difference, others)))["VALUE"].tolist() or map(str, others)
        problems.append(f"{len(others)} of {len(instances)} instances are no part of a difference model: {', '.join(names)}")
    if problems:
        raise ValueError("; ".join(problems))
    return export_to_cimxml(difference, rdf_map=rdf_map, nested_graphs=True, **options)


def _pandas(rows):
    """Rows of a tools function (any flavor) as pandas with plain text columns, for headers and differences."""
    return (rows.df() if flavor(rows) == "duckdb" else to_pandas(rows)).astype(object)


def _values(header, keys):
    """The VALUEs a header has for *keys*."""
    return set(header.loc[header["KEY"].isin(keys), "VALUE"])


def _superseded(header):
    """The header IDs that a header supersedes."""
    return _values(header, SUPERSEDES_KEYS)


def _full_models(data):
    """``(header ID, INSTANCE_ID, header rows)`` of each full model in *data*."""
    rows = _pandas(tools.filter_triplets_by_type(data, list(HEADER_TYPES)))
    models = [(ID, INSTANCE_ID, header) for (INSTANCE_ID, ID), header in rows.groupby(["INSTANCE_ID", "ID"], sort=False)]
    return [model for model in models if _values(model[2], [TYPE_KEY]) & set(HEADER_TYPES)]


def _same_profile(header, other):
    """Whether two headers have a profile in common, or both have none. A new version can have more profiles than the old
    one: a node-breaker EQ also has the operation profile. The first of PROFILE_KEYS that both have decides: network code
    files of different profiles have ``conformsTo`` values in common."""
    for KEY in PROFILE_KEYS:
        profiles, others = _values(header, [KEY]), _values(other, [KEY])
        if profiles and others:
            return bool(profiles & others)
    return _values(header, PROFILE_KEYS) == _values(other, PROFILE_KEYS)


def _find(models, header, IDs):
    """The *models* with a header ID in *IDs* and a profile of *header*: files of different profiles can have the same
    header ID."""
    return [model for model in models if model[0] in IDs and _same_profile(header, model[2])]


def _only_model(models, header, IDs, difference_ID):
    """The one model of :func:`_find`, None with a warning when there is not exactly one."""
    found = _find(models, header, IDs)
    profiles = sorted(_values(header, PROFILE_KEYS))
    if len(found) == 1:
        ID, _, model_header = found[0]
        model_profiles = sorted(_values(model_header, PROFILE_KEYS))
        if model_profiles != profiles:
            logger.warning("Difference model %s and the model %s have different profiles: %s and %s",
                           difference_ID, ID, profiles, model_profiles)
        return found[0]
    logger.warning("Difference model %s is left out: the data has %d models with the header ID %s and one of its profiles: %s",
                   difference_ID, len(found), " or ".join(sorted(IDs)) or "that it supersedes (none given)",
                   ", ".join(profiles))


def _difference_headers(difference, relations):
    """``(header ID, INSTANCE_ID, header rows, references, problem)`` of each difference model. *references* are the
    ``(KEY, graph ID)`` of its removed and added statements, *problem* says what of them is missing, else None.
    *relations*: :func:`triplets._header.get_graph_relations`."""
    header_types = [difference_type for difference_type, *_ in DIFFERENCE_HEADERS.values()]
    objects = _pandas(tools.filter_triplets_by_type(difference, header_types)).groupby(["INSTANCE_ID", "ID"], sort=False, dropna=False)
    # a named graph can have statements about the header, they are no header
    headers, graph_IDs = [], set(relations["ID_TO"])
    for (INSTANCE_ID, ID), header in objects:
        if not _values(header, [TYPE_KEY]) & set(header_types):
            continue
        # preconditions change nothing
        references = [(KEY, graph_ID) for KEY, graph_ID in header[["KEY", "VALUE"]].values.tolist()
                      if DIFFERENCE_KEYS.get(KEY, "both") != "both"]
        missing = ", ".join(KEY for KEY, graph_ID in references if graph_ID not in graph_IDs)
        if not references:
            missing = "the header refers to none"
        headers.append((ID, INSTANCE_ID, header, references,
                        f"the data does not have its statements: {missing}" if missing else None))
    return headers


def _read_difference_models(difference):
    """``(header ID, header rows, diff)`` of each difference model, the diff as :func:`triplets.tools.diff_triplets` gives
    it. A difference model comes after those that it supersedes."""
    difference, waiting = as_frame(collected(difference)), []
    relations = get_graph_relations(difference)
    graph_instances = dict(zip(relations["ID_TO"], relations["INSTANCE_ID_TO"]))
    headers = _difference_headers(difference, relations)
    if not headers:
        logger.warning("The difference data has no difference model")
    for ID, _, header, references, problem in headers:
        if problem:
            logger.warning("Difference model %s is left out: %s", ID, problem)
            continue
        is_graph = header["KEY"].isin(DIFFERENCE_KEYS)
        diff = pandas.concat([_pandas(without_metadata(of_instances(difference, [graph_instances[graph_ID]])))
                              .assign(_merge=DIFFERENCE_KEYS[KEY]) for KEY, graph_ID in references], ignore_index=True)
        # the header is changed by its own values
        diff = diff[~diff["ID"].isin([ID, *header.loc[is_graph, "VALUE"]])]
        # a statement in both graphs is no difference
        in_both = diff.duplicated(COLUMNS[:3], keep=False) & ~diff.duplicated([*COLUMNS[:3], "_merge"], keep=False)
        waiting.append((ID, header[~is_graph], diff[~in_both]))
    models = []
    while waiting:
        IDs = {ID for ID, _, _ in waiting}
        later = [bool(_superseded(header) & IDs - {ID}) for ID, header, _ in waiting]
        if all(later):                       # they supersede each other: no order
            return models + waiting
        models += [model for model, is_later in zip(waiting, later) if not is_later]
        waiting = [model for model, is_later in zip(waiting, later) if is_later]
    return models


def _difference_model(diff, superseded, header, metadata):
    """The three instances of a new difference model: the *header* of the new version, and the two parts of *diff*."""
    new_ID, header_type = header["ID"].iloc[0], (_values(header, [TYPE_KEY]) & set(HEADER_TYPES)).pop()
    difference_type, supersedes_key, *graph_keys = DIFFERENCE_HEADERS[header_type]
    ID, graph_IDs = str(uuid.uuid4()) if new_ID == superseded else new_ID, {KEY: str(uuid.uuid4()) for KEY in graph_keys}
    metadata = {TYPE_KEY: difference_type, **metadata, supersedes_key: superseded, **graph_IDs}
    # not the header ID as the file name: files of different profiles can have the same one
    file_name = f"{uuid.uuid4()}.xml"

    instances = [[*((ID, KEY, str(VALUE)) for KEY, VALUE in metadata.items()),
                  # the identifier of a Dataset is its own ID
                  *((ID, KEY, ID if VALUE == new_ID else VALUE) for KEY, VALUE in zip(header["KEY"], header["VALUE"])
                    if KEY not in metadata)]]
    for KEY, graph_ID in graph_IDs.items():
        rows = diff.loc[diff["_merge"] == DIFFERENCE_KEYS[KEY], COLUMNS[:3]]
        described = rows.loc[~rows["ID"].isin(rows.loc[rows["KEY"] == TYPE_KEY, "ID"]), "ID"].drop_duplicates()
        instances.append([(graph_ID, TYPE_KEY, GRAPH_TYPE), *((ID, TYPE_KEY, DESCRIPTION_TYPE) for ID in described),
                          *rows.itertuples(index=False, name=None)])
    return [pandas.DataFrame([(distribution, TYPE_KEY, "Distribution"), (distribution, "label", file_name), *rows],
                             columns=COLUMNS[:3]).assign(INSTANCE_ID=str(uuid.uuid4()))
            for rows in instances for distribution in [str(uuid.uuid4())]]


def _change_model(data, INSTANCE_ID, diff, header, new_header):
    """*data* with one model changed by *diff*, and its *header* replaced."""
    # rdf:Description states no class. The Type Description is for an object with statements and without a class, so it
    # comes from the changed object and not from the diff.
    described = (diff["KEY"] == TYPE_KEY) & (diff["VALUE"] == DESCRIPTION_TYPE)
    IDs, diff = diff.loc[described, "ID"].unique().tolist(), diff[~described]
    objects = _pandas(tools.filter_triplets(data, ID=IDs, INSTANCE_ID=INSTANCE_ID)).fillna({"VALUE": ""})
    described = (objects["KEY"] == TYPE_KEY) & (objects["VALUE"] == DESCRIPTION_TYPE)
    changed = pandas.concat([
        tools.remove_triplets_from_triplets(objects[~described], diff[diff["_merge"] == "left_only"], COLUMNS[:3]),
        diff[(diff["_merge"] == "right_only") & diff["ID"].isin(IDs)]])
    before, after = set(objects.loc[described, "ID"]), set(changed["ID"]) - _with_type(changed)
    without_type = set(objects["ID"]) - _with_type(objects)             # as read_nquads gives them
    types = [(ID, TYPE_KEY, DESCRIPTION_TYPE, "left_only") for ID in sorted(before - after)]
    types += [(ID, TYPE_KEY, DESCRIPTION_TYPE, "right_only") for ID in sorted(after - before - without_type)]

    changes = pandas.concat([diff, pandas.DataFrame(types, columns=[*COLUMNS[:3], "_merge"], dtype=object),
                             header.assign(_merge="left_only"), new_header.assign(_merge="right_only")])
    return tools.apply_triplets_diff(data, match_flavor(changes.reset_index(drop=True), data), INSTANCE_ID)


def _with_type(rows):
    """The IDs that have a Type in *rows*."""
    return set(rows.loc[rows["KEY"] == TYPE_KEY, "ID"])
