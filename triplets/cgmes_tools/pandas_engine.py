#-------------------------------------------------------------------------------
# Name:        cgmes_tools
# Purpose:     Collection of functions to work with CGMES files
#
# Author:      kristjan.vilgo
#
# Created:     2019-06-10
# Copyright:   (c) kristjan.vilgo 2019
# Licence:     MIT
#-------------------------------------------------------------------------------

import html
import json
import os
import re
import webbrowser
import pandas
import math

from uuid import uuid4
from lxml import etree
from builtins import str
from triplets import tools as rdf_parser  # backwards compat alias; tools replaces rdf_parser
from triplets.tools.pandas_engine import _string_or_none, _tableview
from triplets._header import PROFILE_KEYS, PROFILE_URL_MAP, REFERENCE_KEYS, HEADER_TYPES, distribution_labels
from triplets.parser import parse as load_all_to_dataframe

import logging

logger = logging.getLogger(__name__)



dependencies = dict(EQ   = ["EQBD"],
                    SSH  = ["EQ"],
                    TP   = ["EQ"],
                    SV   = ["TPBD", "TP", "SSH"],
                    TPBD = ["EQBD"],
                    EQBD = [])

def generate_instance_ids(dependencies=dependencies):
    """Generate UUIDs for each profile defined in the dependencies dictionary.

    Parameters
    ----------
    dependencies : dict, optional
        Dictionary mapping profile names to lists of dependent profile names.
        Defaults to a predefined CGMES profile dependencies dictionary.

    Returns
    -------
    dict
        Dictionary with profile names as keys and generated UUIDs as values.

    Examples
    --------
    >>> generate_instance_ids()
    {'EQ': '123e4567-e89b-12d3-a456-426614174000', ...}
    """
    return {profile: str(uuid4()) for profile in dependencies}


def get_metadata_from_filename(file_name):
    """Extract metadata from a CGMES filename following the CGMES naming convention.

    Parameters
    ----------
    file_name : str
        Name of the CGMES file (e.g., '20230101T0000Z_A01_ENTITY_EQ_001.xml').

    Returns
    -------
    dict
        Dictionary containing metadata keys (e.g., 'Model.scenarioTime', 'Model.processType')
        and their corresponding values extracted from the filename.

    Notes
    -----
    - Expects filenames to follow CGMES conventions with underscores separating metadata fields.
    - Handles cases with 4 or 5 metadata elements, setting 'Model.processType' to empty string
      for older formats (pre-QoDC 2.1).
    - Splits 'Model.modelingEntity' into 'Model.mergingEntity', 'Model.domain', and
      'Model.forEntity' if applicable.

    Examples
    --------
    >>> get_metadata_from_filename('20230101T0000Z_A01_ENTITY_EQ_001.xml')
    {'Model.scenarioTime': '20230101T0000Z', 'Model.processType': 'A01', ...}
    """
    # Separators
    file_type_separator           = "."
    meta_separator                = "_"
    entity_and_domain_separator   = "-"

    #print(file_name)
    file_metadata = {}
    # label holds the parsed path; only the file name carries metadata
    file_name, file_type = os.path.basename(file_name).rsplit(file_type_separator, 1)

    # Parse file metadata
    file_meta_list = file_name.split(meta_separator)

    # Naming before QoDC 2.1, where EQ might not have processType
    if len(file_meta_list) == 4:

        file_metadata["Model.scenarioTime"],\
        file_metadata["Model.modelingEntity"],\
        file_metadata["Model.messageType"],\
        file_metadata["Model.version"] = file_meta_list
        file_metadata["Model.processType"] = ""

        logger.warning("Only 4 meta elements found, expecting 5, setting Model.processType to empty string")

    # Naming after QoDC 2.1, always 5 positions
    elif len(file_meta_list) == 5:

        file_metadata["Model.scenarioTime"],\
        file_metadata["Model.processType"],\
        file_metadata["Model.modelingEntity"],\
        file_metadata["Model.messageType"],\
        file_metadata["Model.version"] = file_meta_list

    else:
        logger.warning("Non CGMES file {}".format(file_name))

    if file_metadata.get("Model.modelingEntity", False):

        entity_and_area_list = file_metadata["Model.modelingEntity"].split(entity_and_domain_separator)

        if len(entity_and_area_list) == 1:
            file_metadata["Model.mergingEntity"],\
            file_metadata["Model.domain"] = "", "" # Set empty string for both
            file_metadata["Model.forEntity"] = entity_and_area_list[0]

        if len(entity_and_area_list) == 2:
            file_metadata["Model.mergingEntity"],\
            file_metadata["Model.domain"] = entity_and_area_list
            file_metadata["Model.forEntity"] = ""

        if len(entity_and_area_list) == 3:
            file_metadata["Model.mergingEntity"],\
            file_metadata["Model.domain"],\
            file_metadata["Model.forEntity"] = entity_and_area_list


    return file_metadata


default_filename_mask = "{scenarioTime:%Y%m%dT%H%MZ}_{processType}_{modelingEntity}_{messageType}_{version:03d}"


def get_filename_from_metadata(meta_data, file_type="xml", filename_mask=default_filename_mask):
    """Generate a CGMES filename from metadata using a specified filename mask.

    Parameters
    ----------
    meta_data : dict
        Dictionary containing metadata keys (e.g., 'scenarioTime', 'processType') and values.
    file_type : str, optional
        File extension for the generated filename (default is 'xml').
    filename_mask : str, optional
        Format string defining the filename structure (default follows CGMES convention).

    Returns
    -------
    str
        Generated filename adhering to the CGMES naming convention.

    Notes
    -----
    - Removes the 'Model.' prefix from metadata keys for compatibility with string formatting;
      a key without a prefix ('keyword') keeps its name.
    - Converts 'scenarioTime' to datetime and 'version' to integer before formatting.
    - Uses the provided filename_mask to construct the filename.

    Examples
    --------
    >>> meta = {'Model.scenarioTime': '20230101T0000Z', 'Model.processType': 'A01', ...}
    >>> get_filename_from_metadata(meta)
    '20230101T0000Z_A01_ENTITY_EQ_001.xml'
    """
    # Separators
    file_type_separator = "."
    meta_separator = "_"
    entity_and_area_separator = "-"

    # Remove Model. from dictionary as python string format can't use . in variable name
    meta_data = {key.rpartition(".")[2]: meta_data[key] for key in meta_data}

    # DateTime fields from text to DateTime
    DateTime_fields = ["scenarioTime"]#, 'created']
    for field in DateTime_fields:
        meta_data[field] = pandas.Timestamp(meta_data[field])  # lenient ISO parsing, pandas is a core dep

    # Integers to integers
    meta_data["version"] = int(meta_data["version"])

    # Add metadata to file name string
    file_name = filename_mask.format(**meta_data)

    # Add file type to file name string
    file_name = file_type_separator.join([file_name, file_type])

    return file_name


def get_metadata_from_xml(filepath_or_fileobject):
    """Extract metadata from the FullModel element of a CGMES XML file.

    Parameters
    ----------
    filepath_or_fileobject : str or file-like object
        Path to the XML file or a file-like object containing CGMES XML data.

    Returns
    -------
    pandas.DataFrame
        DataFrame with columns ['tag', 'text', 'attrib'] containing metadata from the
        FullModel element.

    Examples
    --------
    >>> df = get_metadata_from_xml('path/to/file.xml')
    >>> print(df)
       tag                text  attrib
    0  Model.scenarioTime  20230101T0000Z  {}
    ...
    """
    parsed_xml = etree.parse(filepath_or_fileobject)

    header = parsed_xml.find("{*}FullModel")
    meta_elements = header.getchildren()

    meta_list = []
    for element in meta_elements:
         meta_list.append([element.tag, element.text, element.attrib])

    xml_metadata = pandas.DataFrame(meta_list, columns=["tag", "text", "attrib"])

    return xml_metadata


def get_metadata_from_FullModel(data):
    """Extract metadata from the FullModel entries in a CGMES triplet dataset.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing CGMES data with 'KEY', 'VALUE', and 'ID' columns.

    Returns
    -------
    dict
        Dictionary of metadata key-value pairs of the first FullModel, read
        within its own instance (another file sharing its header ID is not
        read).

    Notes
    -----
    - Assumes the dataset contains a 'Type' key with value 'FullModel'.
    - Removes the 'Type' key from the resulting metadata dictionary.

    Examples
    --------
    >>> meta = get_metadata_from_FullModel(data)
    >>> print(meta)
    {'Model.scenarioTime': '20230101T0000Z', 'Model.processType': 'A01', ...}
    """
    header = data.loc[(data["KEY"] == "Type") & (data["VALUE"] == "FullModel")].iloc[0]
    instance = data["INSTANCE_ID"]
    own = instance.isna() if pandas.isna(header["INSTANCE_ID"]) else instance == header["INSTANCE_ID"]   # null-safe
    rows = data.loc[(data["ID"] == header["ID"]) & own]
    rows = rows.drop_duplicates("KEY")      # the first value, as in a tableview
    metadata = dict(zip(rows["KEY"], rows["VALUE"]))
    metadata.pop("Type", None)  # Remove Type form metadata

    return metadata


def update_FullModel_from_dict(data, metadata, update=True, add=False):
    """Update or add metadata to FullModel entries in a CGMES triplet dataset.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing CGMES data.
    metadata : dict
        Dictionary of metadata key-value pairs to update or add.
    update : bool, optional
        If True, update existing metadata keys (default is True).
    add : bool, optional
        If True, add new metadata keys (default is False).

    Returns
    -------
    pandas.DataFrame
        Updated triplet dataset with modified FullModel metadata.

    Examples
    --------
    >>> meta = {'Model.scenarioTime': '20230102T0000Z'}
    >>> updated_data = update_FullModel_from_dict(data, meta)
    """
    additional_meta_list = []

    for row in data.query("KEY == 'Type' and VALUE == 'FullModel'").itertuples():
        for key in metadata:
            additional_meta_list.append({"ID": row.ID, "KEY": key, "VALUE": _string_or_none(metadata[key]), "INSTANCE_ID": row.INSTANCE_ID})

    update_data = pandas.DataFrame(additional_meta_list, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])

    return data.update_triplets_from_triplets(update_data, update, add)

def update_FullModel_from_filename(data, parser=get_metadata_from_filename, update=False, add=True):
    """Update FullModel metadata in a triplet dataset using metadata parsed from filenames.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing CGMES data with 'label' keys for filenames.
    parser : callable, optional
        Function to parse metadata from filenames, returning a dictionary
        (default is get_metadata_from_filename).
    update : bool, optional
        If True, update existing metadata keys (default is False).
    add : bool, optional
        If True, add new metadata keys (default is True).

    Returns
    -------
    pandas.DataFrame
        Updated triplet dataset with FullModel metadata derived from filenames.

    Examples
    --------
    >>> updated_data = update_FullModel_from_filename(data)
    """
    additional_meta_list = []

    # For each instance with a Distribution label: it holds the filename
    for label in distribution_labels(data).itertuples():
        # Parse metadata from filename to dictionary
        metadata = parser(label.VALUE)

        # Create triplets form parsed metadata
        for row in data.query("KEY == 'Type' and VALUE == 'FullModel' and INSTANCE_ID == '{}'".format(label.INSTANCE_ID)).itertuples():
            for key in metadata:
                additional_meta_list.append({"ID": row.ID, "KEY": key, "VALUE": _string_or_none(metadata[key]), "INSTANCE_ID": row.INSTANCE_ID})

    update_data = pandas.DataFrame(additional_meta_list, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])

    return data.update_triplets_from_triplets(update_data, update, add)


def update_filename_from_FullModel(data, filename_mask=default_filename_mask, filename_key="label"):
    """Update filenames in a CGMES triplet dataset based on FullModel metadata.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing CGMES data with FullModel metadata.
    filename_mask : str, optional
        Format string defining the filename structure (default follows CGMES convention).
    filename_key : str, optional
        Key in the dataset where filenames are stored (default is 'label').

    Returns
    -------
    pandas.DataFrame
        Updated triplet dataset with filenames modified based on FullModel metadata.

    Examples
    --------
    >>> updated_data = update_filename_from_FullModel(data)
    """
    list_of_updates = []

    for _, label in distribution_labels(data, filename_key).iterrows():
        # Get metadata
        metadata = get_metadata_from_FullModel(data.query("INSTANCE_ID == '{}'".format(label.INSTANCE_ID)))
        # Get new filename
        filename = get_filename_from_metadata(metadata, filename_mask=filename_mask)
        # Set new filename
        # data.loc[_, "VALUE"] = filename
        list_of_updates.append({"ID": label.ID, "KEY": filename_key, "VALUE": filename, "INSTANCE_ID": label.INSTANCE_ID})

    update_data = pandas.DataFrame(list_of_updates)
    return data.update_triplets_from_triplets(update_data, add=False)


def _value_matches(values, root):
    """Mask: VALUE identifies *root* — contains it, or the part of a
    profile URL that stands for it (root="SV" → "StateVariables")."""
    fragments = [root] + [part for part, section in PROFILE_URL_MAP.items() if section == root]
    return values.str.contains("|".join(re.escape(fragment) for fragment in fragments))


def _instances(column):
    """INSTANCE_IDs as set and dict keys: the null instance is None (NaN never equals itself)."""
    column = column.astype(object)
    return column.where(column.notna(), None)


def _walk_models(relations, profiles, root):
    """{root INSTANCE_ID: DataFrame(ID, PROFILE, INSTANCE_ID)} — the profile
    rows of each root's dependency closure over the resolved edges.

    The walk runs over instances, so two files that share a header ID stay two
    parts; a reference to a shared ID resolves to each of them, except from a
    header of that ID (a twin naming the shared ID depends on no twin). An edge
    is resolved when its ID_TO is a loaded header (one declaring a profile or a
    dependency), whatever its INSTANCE_ID_TO — the null instance is loaded too.
    Roots are the loaded instances nothing loaded depends on, in load order;
    *root* optionally restricts them by profile identity. BFS with a visited
    set — dependency cycles terminate.
    """
    source, target = _instances(relations["INSTANCE_ID_FROM"]), _instances(relations["INSTANCE_ID_TO"])
    header_to = relations["ID_TO"].astype(str)
    loaded = header_to.isin(set(relations["ID_FROM"].astype(str)) | set(profiles["HEADER_ID"].astype(str)))
    # a header naming its own ID (to itself and to its twins) and a part of its own instance are no edges
    edge = loaded & (relations["ID_FROM"].astype(str) != header_to) & (source.astype(str) != target.astype(str))
    adjacency = {}
    for instance_from, instance_to in zip(source[edge], target[edge]):
        adjacency.setdefault(instance_from, []).append(instance_to)

    instance = _instances(profiles["INSTANCE_ID"])
    depended_on = set(target[edge])
    roots = [node for node in dict.fromkeys([*instance, *source]) if node not in depended_on]
    if root is not None:
        matching = set(instance[_value_matches(profiles["VALUE"], root)])
        roots = [node for node in roots if node in matching]
    parts = profiles.rename(columns={"HEADER_ID": "ID", "VALUE": "PROFILE"})[["ID", "PROFILE", "INSTANCE_ID"]]

    models = {}
    for node in roots:
        seen, queue = {node}, [node]
        for current in queue:
            for dependency in adjacency.get(current, ()):
                if dependency not in seen:
                    seen.add(dependency)
                    queue.append(dependency)
        models[node] = parts[instance.isin(seen)].drop_duplicates().reset_index(drop=True)
    return models


def get_loaded_models(data, root=None, reference_keys=REFERENCE_KEYS, profile_keys=PROFILE_KEYS):
    """Loaded models: each root instance with its dependency closure.

    A model starts from a root — a loaded instance nothing loaded depends on
    (in-degree 0 over :func:`get_model_relations` edges): the SV part of a
    power-flow set, the process instance of a network-code set. Works across
    header generations; a mixed frame yields one entry per root. Two files that
    share a header ID are two parts; a part that depends on that ID depends on
    both, a twin that names the shared ID depends on neither.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing CGMES data.
    root : str, optional
        Restrict roots by profile identity — matched against the root
        header's profile hint VALUEs exactly, as substring, or as a
        section name ("SV" also matches the 2.4/3.0 StateVariables URIs).
        Default None keeps every root.
    reference_keys, profile_keys : sequence of str, optional
        Header vocabulary, as in :func:`get_model_relations`.

    Returns
    -------
    dict
        {root INSTANCE_ID: DataFrame(ID, PROFILE, INSTANCE_ID)} — the profile
        declarations of every model part in the root's dependency closure, roots
        in load order. A root with a null INSTANCE_ID is keyed None.

    Examples
    --------
    >>> models = get_loaded_models(data)
    >>> sv_models = get_loaded_models(data, root="SV")
    """
    return _walk_models(get_model_relations(data, reference_keys, profile_keys),
                        get_loaded_profiles(data, profile_keys), root)


def get_model_triplets(data, model_instances_dataframe):
    """Extract data for specific CGMES model instances.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing CGMES data.
    model_instances_dataframe : pandas.DataFrame
        DataFrame containing 'INSTANCE_ID' column with model instance identifiers.

    Returns
    -------
    pandas.DataFrame
        Filtered dataset containing only data for the specified model instances.

    Examples
    --------
    >>> model_data = get_model_triplets(data, models['SV_UUID'])
    """
    IGM_data = pandas.merge(data, model_instances_dataframe[["INSTANCE_ID"]].drop_duplicates(), right_on="INSTANCE_ID", left_on="INSTANCE_ID")

    return IGM_data

def get_EIC_to_mRID_map(data, type):
    """Map Energy Identification Codes (EIC) to mRIDs for a specific object type.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing CGMES data.
    type : str
        Object type to filter (e.g., 'PowerTransformer').

    Returns
    -------
    pandas.DataFrame
        DataFrame with columns ['mRID', 'EIC'] mapping EICs to mRIDs.

    Notes
    -----
    - Filters data for objects of the specified type with 'IdentifiedObject.energyIdentCodeEic' key.
    - TODO: Add support for type=None to return all types and include type in result.

    Examples
    --------
    >>> eic_map = get_EIC_to_mRID_map(data, 'PowerTransformer')
    >>> print(eic_map)
       mRID                                  EIC
    0  uuid1  10X1001A1001A021
    """
    name_map = {"ID": "mRID", "VALUE": "EIC"}
    return rdf_parser.filter_triplets_by_type(data, type).drop_duplicates().query("KEY == 'IdentifiedObject.energyIdentCodeEic'")[name_map.keys()].rename(columns=name_map)


def get_loaded_model_parts(data, header_types=HEADER_TYPES, string_to_number=False, multivalue=False):
    """Wide table of the loaded header objects (model parts), one row per header
    of each instance — two files that share a header ID are two rows.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing CGMES data.
    header_types : sequence of str, optional
        Header classes to select (default: old ``FullModel`` and new dcat
        ``Dataset``); the result is the union of their columns.
    string_to_number : bool, optional
        If True, convert numeric-looking columns to numeric types (default
        False — header metadata like ``Model.version`` "1" stays text).
    multivalue : bool, optional
        If True, repeated keys (``Model.DependentOn``, ``requires``) become
        lists (pandas/polars input only — list cells cannot convert back to
        arrow). Default False keeps the first value.

    Returns
    -------
    pandas.DataFrame or None
        Pivoted DataFrame with header IDs as index, the ``INSTANCE_ID`` column
        and the keys as columns, or None when no header object is present.

    Examples
    --------
    >>> model_parts = get_loaded_model_parts(data)
    """
    types = [header_types] if isinstance(header_types, str) else list(header_types)
    headers = data.loc[(data["KEY"] == "Type") & data["VALUE"].isin(types)]
    parts = _tableview(headers, data, string_to_number, multivalue, "/".join(types), index=("ID", "INSTANCE_ID"))
    return None if parts is None else parts.reset_index("INSTANCE_ID")


def get_loaded_profiles(data, profile_keys=PROFILE_KEYS):
    """Inventory of the profiles each loaded instance declares.

    Key-driven across old (FullModel) and new (dcat:Dataset) headers: scans
    for *profile_keys* wherever they appear; the header class is reported
    verbatim in HEADER, never matched.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing CGMES data.
    profile_keys : sequence of str, optional
        Header KEYs that declare profile identity (default covers both
        header generations).

    Returns
    -------
    pandas.DataFrame
        One row per profile declaration, columns
        ``INSTANCE_ID | label | HEADER | HEADER_ID | KEY | VALUE``.
        ``label`` is the source filename, ``HEADER`` the header object's Type.

    Examples
    --------
    >>> profiles = get_loaded_profiles(data)
    >>> profiles[profiles.KEY == "keyword"]
    """
    hints = data.loc[data["KEY"].isin(profile_keys) & data["VALUE"].notna() & (data["VALUE"] != ""), ["ID", "KEY", "VALUE", "INSTANCE_ID"]].rename(columns={"ID": "HEADER_ID"})
    types = (data.loc[(data["KEY"] == "Type") & data["ID"].isin(hints["HEADER_ID"]), ["ID", "INSTANCE_ID", "VALUE"]]
             .drop_duplicates(["ID", "INSTANCE_ID"]).rename(columns={"ID": "HEADER_ID", "VALUE": "HEADER"}))
    labels = distribution_labels(data)[["INSTANCE_ID", "VALUE"]].drop_duplicates("INSTANCE_ID").rename(columns={"VALUE": "label"})
    return hints.merge(types, on=["HEADER_ID", "INSTANCE_ID"], how="left").merge(labels, on="INSTANCE_ID", how="left")[["INSTANCE_ID", "label", "HEADER", "HEADER_ID", "KEY", "VALUE"]]


def get_model_relations(data, reference_keys=REFERENCE_KEYS, profile_keys=PROFILE_KEYS):
    """Dependency edges between model-part headers, across header generations.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing CGMES data.
    reference_keys : sequence of str, optional
        Header KEYs that reference other model parts
        (default: ``Model.DependentOn``, ``requires``).
    profile_keys : sequence of str, optional
        Header KEYs that identify header objects — together with
        *reference_keys* they define the loaded parts targets resolve to.

    Returns
    -------
    pandas.DataFrame
        One row per reference, columns
        ``ID_FROM | KEY | ID_TO | INSTANCE_ID_FROM | INSTANCE_ID_TO``.
        INSTANCE_ID_TO is NA when the referenced part is not loaded (and for a
        part loaded under a null INSTANCE_ID).

    Examples
    --------
    >>> relations = get_model_relations(data)
    >>> missing = relations[relations.INSTANCE_ID_TO.isna()]
    """
    edges = data.loc[data["KEY"].isin(reference_keys), ["ID", "KEY", "VALUE", "INSTANCE_ID"]].rename(columns={"ID": "ID_FROM", "VALUE": "ID_TO", "INSTANCE_ID": "INSTANCE_ID_FROM"})
    parts = data.loc[data["KEY"].isin([*profile_keys, *reference_keys]), ["ID", "INSTANCE_ID"]].drop_duplicates().rename(columns={"ID": "ID_TO", "INSTANCE_ID": "INSTANCE_ID_TO"})
    return edges.merge(parts, on="ID_TO", how="left")


def count_GeneratingUnit_types(data):
    """Calculate statistics for GeneratingUnit types in a CGMES dataset.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing CGMES data.

    Returns
    -------
    pandas.DataFrame
        DataFrame with counts, total, and percentage of each GeneratingUnit type.

    Examples
    --------
    >>> stats = count_GeneratingUnit_types(data)
    >>> print(stats)
       Type  count  TOTAL    %
    0  Hydro   10     20  50.0
    ...
    """
    units = get_GeneratingUnits(data)
    types = pandas.Series(name="Type", dtype=object) if units is None else units["Type"]
    value_counts = pandas.DataFrame(types.value_counts())
    value_counts["TOTAL"] = value_counts["count"].sum()
    value_counts["%"] = value_counts["count"]/value_counts["TOTAL"]*100

    return value_counts


def get_GeneratingUnits(data):
    """Retrieve a table of GeneratingUnits from a CGMES dataset.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing CGMES data.

    Returns
    -------
    pandas.DataFrame
        DataFrame containing GeneratingUnit data, filtered by 'GeneratingUnit.maxOperatingP'.

    Examples
    --------
    >>> units = get_GeneratingUnits(data)
    >>> print(units)
       ID  GeneratingUnit.maxOperatingP  ...
    """
    return data.key_tableview("GeneratingUnit.maxOperatingP")


def get_limits(data):
    """Retrieve operational limits from a CGMES dataset, including equipment types.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing CGMES data.

    Returns
    -------
    pandas.DataFrame
        DataFrame containing operational limits with associated equipment types.

    Notes
    -----
    - Combines OperationalLimitSet, OperationalLimit, OperationalLimitType, and Terminal data.
    - Links equipment via Terminal.ConductingEquipment or OperationalLimitSet.Equipment.

    Examples
    --------
    >>> limits = get_limits(data)
    """
    limit_sets = data.type_tableview("OperationalLimitSet", string_to_number=False)
    limits = data.key_tableview("OperationalLimit.OperationalLimitSet")
    limit_types = data.type_tableview("OperationalLimitType", string_to_number=False)
    terminals = data.type_tableview("Terminal", string_to_number=False)
    if any(view is None for view in (limit_sets, limits, limit_types)):
        return pandas.DataFrame(columns=["ID_OperationalLimitSet", "ID_OperationalLimit", "ID_Equipment", "Equipment_Type"])

    # Limits of each set, their types, and the link to equipment via Terminals (a set may name its Equipment instead)
    limits = limit_sets.reset_index().merge(limits.reset_index(), left_on="ID", right_on="OperationalLimit.OperationalLimitSet", suffixes=("_OperationalLimitSet", "_OperationalLimit"))
    limits = limits.merge(limit_types.reset_index(), right_on="ID", left_on="OperationalLimit.OperationalLimitType")
    if terminals is not None and "OperationalLimitSet.Terminal" in limits.columns:
        limits = limits.merge(terminals.reset_index(), how="left", left_on="OperationalLimitSet.Terminal", right_on="ID", suffixes=("", "_Terminal"))

    limits["ID_Equipment"] = None

    # Get Equipment via terminal -> 'OperationalLimitSet.Terminal' -> 'Terminal.ConductingEquipment'
    if 'Terminal.ConductingEquipment' in limits.columns:
        limits["ID_Equipment"] = limits["ID_Equipment"].fillna(limits["Terminal.ConductingEquipment"])

    # Get Equipment directly -> 'OperationalLimitSet.Equipment'
    if 'OperationalLimitSet.Equipment' in limits.columns:
        limits["ID_Equipment"] = limits["ID_Equipment"].fillna(limits['OperationalLimitSet.Equipment'])

    # Add equipment type
    limits = limits.merge(data.query("KEY == 'Type'")[["ID", "VALUE"]], left_on="ID_Equipment", right_on="ID", suffixes=("", "_Type")).rename(columns={"VALUE":"Equipment_Type"})

    return limits


GRAPH_OPTIONS = {
    "nodes": {
        "shape": "dot",
        "size": 10,
    },
    "edges": {
        "color": {"inherit": True},
        "smooth": False,
    },
    "layout": {
        "hierarchical": {
            "enabled": True,
            "direction": "LR",
            "sortMethod": "directed",
        },
    },
    "interaction": {
        "navigationButtons": True,
    },
    "physics": {
        "hierarchicalRepulsion": {
            "centralGravity": 0,
            "springLength": 75,
            "nodeDistance": 145,
            "damping": 0.2,
        },
        "maxVelocity": 28,
        "minVelocity": 0.75,
        "solver": "hierarchicalRepulsion",
    },
}


class RelationsGraph(str):
    """Self-contained HTML document of a relations graph. Displays inline in Jupyter."""

    def _repr_html_(self):
        return f'<iframe srcdoc="{html.escape(self)}" style="width:100%; height:650px; border:none"></iframe>'


def _render_graph_html(title, nodes, edges, options):
    """Fill the vis-network graph template (vendored, works offline)."""
    from importlib.resources import files
    from string import Template

    def as_json(data):
        return json.dumps(data).replace("</", "<\\/")  # keep "</script>" in values from closing the script tag

    static = files("triplets.cgmes_tools") / "static"
    template = Template((static / "relations_graph.html").read_text(encoding="utf-8"))
    return template.substitute(
        title=title,
        vis_js=(static / "vis-network.min.js").read_text(encoding="utf-8"),
        nodes=as_json(nodes),
        edges=as_json(edges),
        options=as_json(options),
    )


def _instance_filenames(data):
    """Map INSTANCE_ID -> source filename (no path). Distribution objects store it under KEY 'label'."""
    labels = distribution_labels(data)
    return {instance_id: os.path.basename(str(path)) for instance_id, path in zip(labels["INSTANCE_ID"], labels["VALUE"])}


def _draw_references_graph(reference_data, ID_COLUMN="ID", notebook=False, open_browser=True, instance_labels=None):
    """Create a temporary HTML file to visualize references in a CGMES dataset.

    Parameters
    ----------
    reference_data : pandas.DataFrame
        Triplet dataset containing reference data for visualization.
    ID_COLUMN : str
        Column name containing IDs (e.g., 'ID').
    notebook : bool, optional
        If True, return the graph HTML for Jupyter notebook display (default is False).
    open_browser : bool, optional
        If True, open the generated HTML file in the default browser
        (default is True; only applies when notebook=False).
    instance_labels : dict, optional
        INSTANCE_ID -> filename mapping shown in the object data tables.
        If None, derived from reference_data (Type==Distribution, KEY==label).

    Returns
    -------
    str or RelationsGraph
        File path to the generated HTML file (if notebook=False) or the graph
        HTML (if notebook=True).

    Notes
    -----
    - Renders with vis-network (vendored, hierarchical layout); the HTML is
      self-contained and works offline.
    - Selecting a node opens a panel with the object data table and a copy button.

    Examples
    --------
    >>> file_path = _draw_references_graph(data, 'ID')
    """

    pivot = reference_data.drop_duplicates([ID_COLUMN, "KEY"]).pivot(index=ID_COLUMN, columns="KEY")["VALUE"].reset_index()

    # Node name: first available of
    #   IdentifiedObject.name,
    #   Model.profile (old FullModel header),
    #   keyword       (new dcat:Dataset header, short profile name; conformsTo can be multiple),
    #   label         (Distribution carries the source filename there),
    # falling back to the object ID.
    node_data = pivot[[ID_COLUMN, "Type"]].copy()
    name = pandas.Series(pandas.NA, index=pivot.index, dtype="object")
    for column in ("IdentifiedObject.name", "Model.profile", "keyword", "label"):
        if column in pivot.columns:
            name = name.fillna(pivot[column])
    node_data["name"] = name.fillna(pivot[ID_COLUMN])

    if instance_labels is None:
        instance_labels = _instance_filenames(reference_data)

    # Nodes: label + level for layout, object data table for the selection panel
    nodes = []
    for node in node_data.itertuples():
        object_data = reference_data.query("{} == '{}'".format(ID_COLUMN, node.ID))
        object_table = object_data[[ID_COLUMN, "KEY", "VALUE", "INSTANCE_ID"]].rename(columns={ID_COLUMN: "ID"}).drop_duplicates()
        if instance_labels:
            # Show the source filename instead of the instance UUID
            object_table["INSTANCE_ID"] = object_table["INSTANCE_ID"].map(instance_labels).fillna(object_table["INSTANCE_ID"])
        nodes.append({
            "id": node.ID,
            "label": "{} - {}".format(node.Type, node.name),
            "title": node.ID,  # plain-text hover tooltip
            "size": 10,
            "level": int(object_data.level.iloc[0]),
            "objectTable": object_table.to_html(index=False),
        })

    # Edges
    edges = []
    if "ID_FROM" in reference_data.columns and "ID_TO" in reference_data.columns:
        connections = reference_data[["ID_FROM", "ID_TO"]].dropna().drop_duplicates()
        edges = [{"from": id_from, "to": id_to, "arrows": "to"} for id_from, id_to in connections.itertuples(index=False)]

    from_UUID = reference_data[ID_COLUMN].tolist()[0]
    graph_html = _render_graph_html(title=from_UUID, nodes=nodes, edges=edges, options=GRAPH_OPTIONS)

    if notebook:
        return RelationsGraph(graph_html)

    file_name = f"{from_UUID}.html"
    with open(file_name, "w", encoding="utf-8") as file:
        file.write(graph_html)
    file_path = os.path.abspath(file_name)
    if open_browser:
        webbrowser.open(f"file://{file_path}")
    return file_path



def draw_references_to(data, UUID, notebook=False, open_browser=True):
    """Visualize references pointing to a specific UUID in a CGMES dataset.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing CGMES data.
    UUID : str
        UUID of the object to visualize incoming references for.
    notebook : bool, optional
        If True, render the graph for Jupyter notebook (default is False).
    open_browser : bool, optional
        If True, open the generated HTML file in the default browser
        (default is True; only applies when notebook=False).

    Returns
    -------
    str or RelationsGraph
        File path to the generated HTML file (if notebook=False) or the graph
        HTML (if notebook=True).

    Examples
    --------
    >>> file_path = draw_references_to(data, 'uuid1')
    """
    reference_data = data.references_to(UUID, levels=99)
    return _draw_references_graph(reference_data, "ID", notebook, open_browser=open_browser,
                                instance_labels=_instance_filenames(data))


def draw_references_from(data, UUID, notebook=False, open_browser=True):
    """Visualize references originating from a specific UUID in a CGMES dataset.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing CGMES data.
    UUID : str
        UUID of the object to visualize outgoing references for.
    notebook : bool, optional
        If True, render the graph for Jupyter notebook (default is False).
    open_browser : bool, optional
        If True, open the generated HTML file in the default browser
        (default is True; only applies when notebook=False).

    Returns
    -------
    str or RelationsGraph
        File path to the generated HTML file (if notebook=False) or the graph
        HTML (if notebook=True).

    Examples
    --------
    >>> file_path = draw_references_from(data, 'uuid1')
    """
    reference_data = data.references_from(UUID, levels=99)
    return _draw_references_graph(reference_data, "ID", notebook, open_browser=open_browser,
                                instance_labels=_instance_filenames(data))


def draw_references(data, UUID, notebook=False, levels=2, open_browser=True):
    """Visualize all references (incoming and outgoing) for a specific UUID.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing CGMES data.
    UUID : str
        UUID of the object to visualize references for.
    notebook : bool, optional
        If True, render the graph for Jupyter notebook (default is False).
    levels : int, optional
        Number of levels to traverse (default is 2).
    open_browser : bool, optional
        If True, open the generated HTML file in the default browser
        (default is True; only applies when notebook=False).

    Returns
    -------
    str or RelationsGraph
        File path to the generated HTML file (if notebook=False) or the graph
        HTML (if notebook=True).

    Examples
    --------
    >>> file_path = draw_references(data, 'uuid1', levels=3)
    """
    reference_data = data.references(UUID, levels=levels)
    return _draw_references_graph(reference_data, "ID", notebook, open_browser=open_browser,
                                instance_labels=_instance_filenames(data))


def scale_load(data, load_setpoint, cos_f=None):
    """Scale active and reactive power loads in a CGMES SSH instance.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing SSH load information.
    load_setpoint : float
        Target total active power (P) setpoint for scaling.
    cos_f : float, optional
        Cosine of the power factor angle (cos(φ)). If None, calculated from the
        ratio of total Q to P.

    Returns
    -------
    pandas.DataFrame
        Updated dataset with scaled P and Q values for ConformLoad instances.

    Notes
    -----
    - Scales only ConformLoad instances, preserving NonConformLoad values. Data without
      ConformLoad comes back unchanged.
    - Maintains or computes the power factor using cos_f.

    Examples
    --------
    >>> updated_data = scale_load(data, load_setpoint=1000.0, cos_f=0.9)
    """
    # Retrieve load data and calculate total P and Q
    load_data = data.type_tableview('ConformLoad')
    if load_data is None:
        return data
    load_data = load_data.reset_index()
    scalable_load_p = load_data["EnergyConsumer.p"].sum()
    scalable_load_q = load_data["EnergyConsumer.q"].sum()

    # Calculate cos_f if not provided
    if cos_f is None:
        cos_f = math.cos(math.atan(scalable_load_q / scalable_load_p))
        logger.info(f"cos(f) not given, taking from base case -> cos(f)={cos_f:.3f}")

    # Calculate total P including non-conform loads (type_tableview gives None when there are none)
    non_conform = data.type_tableview('NonConformLoad')
    total_load_p = scalable_load_p + (0 if non_conform is None else non_conform["EnergyConsumer.p"].sum())

    # Scale Load P across conform loads
    load_data["EnergyConsumer.p"] *= 1 + (load_setpoint - total_load_p) / scalable_load_p

    # Scale Load Q across conform loads based on the new P and the given or calculated cos_f
    load_data["EnergyConsumer.q"] = load_data["EnergyConsumer.p"] * math.tan(math.acos(cos_f))

    # Update the dataset with the new scaled P and Q values
    return data.update_triplets_from_tableview(load_data[['ID', 'EnergyConsumer.p', 'EnergyConsumer.q']], update=True, add=False)


def switch_equipment_terminals(data, equipment_id, connected: str="false"):
    """Update connection statuses of terminals for specified equipment in a CGMES dataset.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing EQ and SSH information.
    equipment_id : str or list
        Identifier(s) (mRID) of the equipment whose terminals' statuses are to be updated.
    connected : str, optional
        New connection status ('true' or 'false', default is 'false').

    Returns
    -------
    pandas.DataFrame
        Updated dataset with modified terminal connection statuses.

    Raises
    ------
    ValueError
        If connected is not 'true' or 'false'.

    Examples
    --------
    >>> updated_data = switch_equipment_terminals(data, ['uuid1', 'uuid2'], connected='true')
    """

    # Validate the 'connected' parameter
    if connected not in ["true", "false"]:
        raise ValueError("The 'connected' parameter must be 'true' or 'false'.")

    # If only single ID is given wrap it into list
    if type(equipment_id) == str:
        equipment_id = [equipment_id]

    status_attribute = "ACDCTerminal.connected"

    # Find linked terminals to given equipment_id
    terminals = data.query("KEY == 'Terminal.ConductingEquipment'").merge(pandas.Series(equipment_id, name="VALUE"), on="VALUE")

    # Find correct instance ID (Status is in SSH, but EQ link in EQ)
    terminals = terminals[["ID", "KEY", "VALUE"]].merge(data.query("KEY == @status_attribute")[["ID", "INSTANCE_ID"]], on="ID")

    # Set the status attribute name
    terminals["KEY"] = status_attribute

    # Set the status (true/false)
    terminals["VALUE"] = connected

    return data.update_triplets_from_triplets(terminals, add=False, update=True)




def get_dangling_references(data, detailed=False):
    """Identify dangling references in a CGMES dataset.

    Parameters
    ----------
    data : pandas.DataFrame
        Triplet dataset containing CGMES data.
    detailed : bool, optional
        If True, return detailed DataFrame of dangling references; otherwise, return
        counts of dangling reference types (default is False).

    Returns
    -------
    pandas.DataFrame or pandas.Series
        If detailed=True, a DataFrame with dangling references; otherwise, a Series with
        counts of dangling reference keys.

    Notes
    -----
    - Identifies references using the CGMES convention (e.g., keys with '.<CapitalLetter>').
    - A dangling reference is one where the referenced ID does not exist in the dataset.

    Examples
    --------
    >>> dangling = get_dangling_references(data, detailed=True)
    """
    cgmes_reference_pattern = r"\.[A-Z]"
    # Cast to str so KEY pattern-match and the ID==VALUE merge are robust to the column
    # backing (category / pyarrow dictionary). Without casting the merge keys, a dtype
    # mismatch makes every reference look dangling.
    data = data.astype({"ID": str, "KEY": str, "VALUE": str})
    references = data[data["KEY"].str.contains(cgmes_reference_pattern)]
    dangling_references = data.query("KEY == 'Type'").merge(references, left_on="ID", right_on="VALUE", indicator=True, how="right", suffixes=("_TO", "_FROM")).query("_merge != 'both'")

    if detailed:
        return dangling_references
    else:
        return dangling_references.KEY_FROM.value_counts()


# TEST and examples
if __name__ == '__main__':

    path_list = ["../test_data/TestConfigurations_packageCASv2.0/RealGrid/CGMES_v2.4.15_RealGridTestConfiguration_v2.zip"]

    data = load_all_to_dataframe(path_list)


    object_UUID = "99722373_VL_TN1"

    draw_references_from(data, object_UUID)
    draw_references_to(data, object_UUID)
    draw_references(data, object_UUID)










