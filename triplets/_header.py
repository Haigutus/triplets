"""Instance-header vocabulary and profile identity, shared by cgmes_tools and
export; validation's ``rdf_map_scope`` resolves profiles through the same
schema identity (``profile_identifiers``) and never reads instance headers.

Header handling is key-driven: functions scan for these KEYs wherever they
appear — the header class (FullModel / dcat:Dataset / anything future) is
never matched against a whitelist, only reported verbatim. HEADER_TYPES is
the one exception: selecting whole header *objects* (tableviews) needs type
names.

Profile identity — which schema section a header declaration identifies —
also lives here: the schema's own ProfileMetadata is the authority
(_profile_identity_index). A header without such an identity (CGMES 2.4)
is matched by a part of its profile URL (PROFILE_URL_MAP). The merge of several
profiles into one schema (merge_sections) is here too; the CIM XML export and
validation's rdf_map_scope use it.

At import it needs only the standard library, ``triplets.iri`` and ``triplets._engine_detect``.
"""
import logging
import os
import uuid

from .iri import _root_entries, _sections, absolute_datatype, prefixes
from .iri import load_rdf_map  # noqa: F401 — re-exported for the export engines
from .iri import DISTRIBUTION_KEYS, METADATA_TYPES, TYPE_KEY
from ._engine_detect import flavor, instance_text

logger = logging.getLogger(__name__)

# Profile identity a header may declare, in priority order: old FullModel
# header messageType, new dcat:Dataset keyword, then the URI fields
# (Model.profile / conformsTo can repeat).
PROFILE_KEYS = ("Model.messageType", "keyword", "Model.profile", "conformsTo")

# Dependency references between model parts: old header, new header.
REFERENCE_KEYS = ("Model.DependentOn", "requires")
SUPERSEDES_KEYS = ("Model.Supersedes", "previousVersion")

# Known header classes — only for selecting whole header objects.
HEADER_TYPES = ("FullModel", "Dataset")

# CIM difference models. Class of the full model header → class of the difference model header, KEY with the ID of the
# superseded model, KEYs of the named graphs with the removed and with the added statements.
DIFFERENCE_HEADERS = {
    "FullModel": ("DifferenceModel", "Model.Supersedes", "reverseDifferences", "forwardDifferences"),
    "Dataset": ("DifferenceSet", "previousVersion", "reverseDifference", "forwardDifference"),
}
# KEY of a named graph → its _merge value in a tools.diff_triplets frame. Files use both spellings with both header classes.
# The statements of preconditions are in both versions of the model.
DIFFERENCE_KEYS = {"reverseDifferences": "left_only", "reverseDifference": "left_only",
                   "forwardDifferences": "right_only", "forwardDifference": "right_only", "preconditions": "both"}
# KEYs whose value is a graph, the objects inside the property: the default ``graph_keys`` of the parsers.
GRAPH_KEYS = tuple(DIFFERENCE_KEYS)
# Class of the object that stands for all statements of its instance, the target of a KEY of GRAPH_KEYS, in CIM XML.
# ``rdf:parseType="Statements"`` in the file, the class of these properties in the RDFS of the headers.
GRAPH_TYPE = "Statements"

# Part of a CGMES 2.4.15 Model.profile URL → schema section. Used when the header matches no
# ProfileMetadata of the schema (keyword / versionIRI / profileVersionIRI / conformsTo).
PROFILE_URL_MAP = {
    "EquipmentCore": "EQ",
    "EquipmentOperation": "EQ",
    "EquipmentShortCircuit": "EQ",
    "SteadyState": "SSH",
    "StateVariables": "SV",
    "Topology/": "TP",
    "EquipmentBoundary": "EQBD",
    "TopologyBoundary": "TPBD",
    "DiagramLayout": "DL",
    "Dynamics": "DY",
    "GeographicalLocation": "GL",
    "FileHeader": "FH",
}


def profile_identifiers(rdf_map):
    """Every identifier a schema section declares → the sections declaring it, in schema order.

    Sections identify themselves via their key ("EQ") and the ProfileMetadata
    entry: keyword ("EQ"), versionIRI (the RDFS vocabulary's own IRI),
    profileVersionIRI (the profile IRI headers declare in Model.profile /
    conformsTo: from PROF when the bundle has it, else equal to versionIRI;
    they differ only in NC), conformsTo. The schema defines what to
    match — no hardcoded knowledge per CGMES generation. An identifier several
    sections share (e.g. the IEC document URN every CGMES 3.0 section carries as
    conformsTo) lists all of them.
    """
    identifiers = {}
    for section_name in _sections(rdf_map):
        metadata = rdf_map[section_name].get("ProfileMetadata", {})
        for identifier in (section_name, metadata.get("keyword"), metadata.get("versionIRI"),
                           metadata.get("profileVersionIRI"), metadata.get("conformsTo")):
            if isinstance(identifier, str) and identifier:
                sections = identifiers.setdefault(identifier, [])
                if section_name not in sections:
                    sections.append(section_name)
    return identifiers


def _profile_identity_index(rdf_map):
    """Identifier → section for every identifier exactly one section declares
    (:func:`profile_identifiers`); shared identifiers identify none of them."""
    return {identifier: sections[0] for identifier, sections in profile_identifiers(rdf_map).items()
            if len(sections) == 1}


def profile_sections(hints, rdf_map, identity_index=None):
    """Every schema section an instance's header hints resolve to, in hint-priority order:
    exact schema identities, else parts of the CGMES 2.4.15 profile URLs. One rule for
    the CIM XML exporter and ``cgmes_tools.declared_profiles``."""
    identity_index = _profile_identity_index(rdf_map) if identity_index is None else identity_index
    sections = list(dict.fromkeys(identity_index[hint] for hint in hints if hint in identity_index))
    if not sections:
        sections = list(dict.fromkeys(section for hint in hints for url_part, section in PROFILE_URL_MAP.items()
                                      if url_part in hint and section in rdf_map))
    return sections


_PROPERTY_TYPES = ("Attribute", "Association", "Enumeration")


def merge_sections(rdf_map, sections):
    """(merged entries, notes) — the profile *sections* (section keys, in order) as one schema;
    ``None`` → the root entries. Same-named entries combine, never stricter than each profile
    alone:

    - Class: ``parameters`` and ``inheritance`` lists union.
    - Property cardinality: lowest ``xsd:minOccours``, highest ``xsd:maxOccours``
      (``n`` = unbounded; a missing bound is no bound).
    - Attribute ``xsd:type``: on a difference (compared expanded by the merged prefixes; a
      definition without a type counts) the intended type is unknown, so the key is left
      untyped (no datatype check, plain literal).
    - Enumeration ``values``: union.

    Every other field comes from the first definition. ``notes`` holds each decision as text,
    quoting every profile's own value: ``skipped_shapes`` (datatype conflicts) and
    ``relaxed_constraints`` (cardinalities, enumerations). The merged ProfileMetadata keeps
    every profile's identity: ``sections`` and each field as a list, in the same order; the
    merged ProfileNamespaceMap holds the root's and every scoped profile's prefixes, bound
    as :func:`iri.prefixes` binds them over the full schema.
    No logging: the caller decides what to report."""
    if sections is None:
        sources = [(None, _root_entries(rdf_map))]
    else:
        sources = [(section, rdf_map[section]) for section in sections]
    namespace_maps = [rdf_map.get("ProfileNamespaceMap"),
                      *(rdf_map[section].get("ProfileNamespaceMap") for section in _sections(rdf_map)
                        if section in (sections or ()))]
    merged, notes = {}, {"skipped_shapes": [], "relaxed_constraints": []}
    if sections is not None:
        metadata = [rdf_map[section].get("ProfileMetadata", {}) for section in sections]
        fields = dict.fromkeys(field for each in metadata for field in each)
        merged["ProfileMetadata"] = {"sections": list(sections),
                                     **{field: [each.get(field) for each in metadata] for field in fields}}
    if bindings := {prefix: namespace for each in reversed(namespace_maps)          # first binding wins
                    for prefix, namespace in (each or {}).items()}:
        merged["ProfileNamespaceMap"] = bindings
    bound = prefixes(merged)
    definitions = {}                       # name → [(section, entry)] in scope order
    for section, entries in sources:
        for name, entry in entries.items():
            if name not in ("ProfileMetadata", "ProfileNamespaceMap"):  # merged above
                definitions.setdefault(name, []).append((section, entry))
    for name, found in definitions.items():
        first = found[0][1]
        merged[name] = dict(first) if isinstance(first, dict) else first
        if len(found) > 1 and isinstance(first, dict):
            _merge_entry(name, merged[name], [(section, entry) for section, entry in found
                                              if isinstance(entry, dict)], notes, bound)
    return merged, notes


def _merge_entry(name, merged, found, notes, bound):
    """Combine every profile's definition of *name* (``found``: ``[(section, entry)]``)
    into *merged*; notes quote each profile's own value. ``xsd:type`` values compare
    expanded by *bound* prefixes (``xsd:float`` and its full IRI are one type)."""
    kind = merged.get("type")
    if kind == "Class":
        for field in ("parameters", "inheritance"):
            values = [value for _, entry in found for value in entry.get(field, ())]
            if values:
                merged[field] = list(dict.fromkeys(values))
        return
    if kind not in _PROPERTY_TYPES:
        return
    low = [entry.get("xsd:minOccours", "") for _, entry in found]
    high = [entry.get("xsd:maxOccours", "") for _, entry in found]
    if len(set(low)) > 1 or len(set(high)) > 1:
        # a missing / non-numeric bound is no bound: min 0, max unbounded
        merged["xsd:minOccours"] = min(low, key=int) if all(value.isdigit() for value in low) else "0"
        merged["xsd:maxOccours"] = max(high, key=int) if all(value.isdigit() for value in high) else "n"
        merged["multiplicity"] = f"{merged['xsd:minOccours']}..{merged['xsd:maxOccours']}"
        each = ", ".join(f"{section}: {lower}..{upper}" for (section, _), lower, upper in zip(found, low, high))
        notes["relaxed_constraints"].append(f"{name}: cardinality relaxed to {merged['multiplicity']} ({each})")
    types = [entry.get("xsd:type") for _, entry in found]
    if kind == "Attribute" and len({absolute_datatype(name, str(datatype), bound) if datatype else None
                                    for datatype in types}) > 1:
        merged.pop("xsd:type", None)
        each = ", ".join(f"{section}: {datatype or 'untyped'}" for (section, _), datatype in zip(found, types))
        notes["skipped_shapes"].append(f"{name}: datatype conflict ({each}) — not typed or checked by the schema")
    values = [entry.get("values", ()) for _, entry in found]
    if kind == "Enumeration" and len({frozenset(value) for value in values}) > 1:
        merged["values"] = list(dict.fromkeys(value for each in values for value in each))
        notes["relaxed_constraints"].append(
            f"{name}: enumeration values united ({' + '.join(section for section, _ in found)})")


def parser_metadata_ids(data):
    """The IDs of the objects the parsers added to *data* (pandas or polars), by what
    the parsers write and nothing in a file can be: a ``METADATA_TYPES`` object that no
    row references — the parsers give it a new ID, or the name of a graph — and, for a
    ``Distribution``, one with a ``label`` and no KEY outside ``DISTRIBUTION_KEYS``, for a
    ``Graph``, one with its ``Type`` only. A ``dcat:Distribution`` of the data (a manifest)
    has other properties or is referenced: it is data."""
    if flavor(data) == "polars":
        import polars
        key, value = polars.col("KEY"), polars.col("VALUE")
        types = data.filter((key == TYPE_KEY) & value.is_in(METADATA_TYPES)).drop_nulls("ID")
        if types.is_empty():
            return []
        rows = data.filter(polars.col("ID").is_in(types["ID"].implode()))
        IDs = {metadata_type: set(types.filter(value == metadata_type)["ID"]) for metadata_type in METADATA_TYPES}
        labelled = set(rows.filter(key == "label")["ID"])
        foreign = set(rows.filter(~key.is_in(DISTRIBUTION_KEYS))["ID"])
        described = set(rows.filter(key != TYPE_KEY)["ID"])
        own = [*IDs["NamespaceMap"], *(IDs["Distribution"] & labelled) - foreign, *IDs["Graph"] - described]
        referenced = set(data.filter(value.is_in(own))["VALUE"])
        return [identifier for identifier in own if identifier not in referenced]
    types = data.loc[(data["KEY"] == TYPE_KEY) & data["VALUE"].isin(METADATA_TYPES) & data["ID"].notna()]
    if types.empty:
        return []
    rows = data.loc[data["ID"].isin(types["ID"].tolist())]
    IDs = {metadata_type: set(types.loc[types["VALUE"] == metadata_type, "ID"]) for metadata_type in METADATA_TYPES}
    labelled = set(rows.loc[rows["KEY"] == "label", "ID"])
    foreign = set(rows.loc[~rows["KEY"].isin(DISTRIBUTION_KEYS), "ID"])
    described = set(rows.loc[rows["KEY"] != TYPE_KEY, "ID"])
    own = [*IDs["NamespaceMap"], *(IDs["Distribution"] & labelled) - foreign, *IDs["Graph"] - described]
    referenced = set(data.loc[data["VALUE"].isin(own), "VALUE"])
    return [identifier for identifier in own if identifier not in referenced]


def without_metadata(data):
    """*data* (pandas or polars) without the objects the parsers add to every file
    (``parser_metadata_ids``) — every row of their IDs; the same frame when it has none."""
    ids = parser_metadata_ids(data)
    if not ids:
        return data
    if flavor(data) == "polars":
        import polars
        return data.filter(~polars.col("ID").is_in(ids) | polars.col("ID").is_null())
    return data.loc[~data["ID"].isin(ids)]


def distribution_labels(data, label_key="label"):
    """The *label_key* rows of the ``Distribution`` objects, in the frame's own flavor (pandas
    or polars) — the source file name the parsers write for each instance. Without one, those of the
    objects without a Type row: *data* can be some rows of a file, such as its header and its label
    (asked once for the whole of *data*, not per instance).
    A ``label`` row of an object of another type is data, and a null label is no label."""
    if flavor(data) == "polars":
        import polars
        key, value = polars.col("KEY").cast(polars.Utf8), polars.col("VALUE").cast(polars.Utf8)
        labels = data.filter((key == label_key) & value.is_not_null())
        types = data.filter((key == TYPE_KEY) & polars.col("ID").is_in(labels["ID"].implode()))
        named = labels.filter(polars.col("ID").is_in(types.filter(value == "Distribution")["ID"].implode()))
        return labels.filter(~polars.col("ID").is_in(types["ID"].implode())) if named.is_empty() else named
    labels = data.loc[(data["KEY"] == label_key) & data["VALUE"].notna() & data["ID"].notna()]
    types = data.loc[data["ID"].isin(labels["ID"].tolist())]              # the few labelled objects: one ID pass
    types = types.loc[types["KEY"] == TYPE_KEY]
    named = labels.loc[labels["ID"].isin(types.loc[types["VALUE"] == "Distribution", "ID"].tolist())]
    return labels.loc[~labels["ID"].isin(types["ID"].tolist())] if named.empty else named


def get_graph_relations(data):
    """The named graphs that an object of another instance refers to (*data*: pandas or polars), a pandas table with one
    row for each: ``ID_FROM | KEY | ID_TO | INSTANCE_ID_FROM | INSTANCE_ID_TO``, as ``cgmes_tools.get_model_relations``
    gives the references between models. ID_TO is the object that stands for the named graph: one of the ``GRAPH_TYPE``, or
    one that a KEY of ``GRAPH_KEYS`` refers to, whatever its Type (``Graph`` for a graph of TriG or N-Quads)."""
    import pandas
    if flavor(data) == "polars":
        import polars
        key, value = polars.col("KEY"), polars.col("VALUE").cast(polars.Utf8)
        referred = data.filter(key.is_in(GRAPH_KEYS))["VALUE"].cast(polars.Utf8)
        graphs = data.filter((key == TYPE_KEY) & ((value == GRAPH_TYPE) | polars.col("ID").is_in(referred.implode())))
        references = data.filter(value.is_in(graphs["ID"].implode())) if len(graphs) else graphs
        graphs, references = graphs.to_pandas(), references.to_pandas()
    else:
        types = data.loc[data["KEY"] == TYPE_KEY]
        referred = data.loc[data["KEY"].isin(GRAPH_KEYS), "VALUE"].tolist()
        graphs = types.loc[(types["VALUE"] == GRAPH_TYPE) | types["ID"].isin(referred)]
        references = data.loc[data["VALUE"].isin(graphs["ID"].tolist())] if len(graphs) else graphs
    columns = {"ID": "ID_FROM", "VALUE": "ID_TO", "INSTANCE_ID": "INSTANCE_ID_FROM"}
    references = references[["ID", "KEY", "VALUE", "INSTANCE_ID"]].astype(object).rename(columns=columns)
    graphs = graphs[["ID", "INSTANCE_ID"]].astype(object).set_axis(["ID_TO", "INSTANCE_ID_TO"], axis=1)
    relations = references.merge(graphs, on="ID_TO").drop_duplicates(ignore_index=True)
    for column in ("INSTANCE_ID_FROM", "INSTANCE_ID_TO"):
        relations[column] = pandas.Series(map(instance_text, relations[column]), dtype=object)
    is_other = relations["INSTANCE_ID_FROM"].fillna("") != relations["INSTANCE_ID_TO"].fillna("")
    relations, not_other = relations[is_other], relations.loc[~is_other, "ID_TO"]
    not_other = not_other[~not_other.isin(relations["ID_TO"])]           # a file can also describe a graph outside of it
    if len(not_other):
        logger.warning("%d named graphs have the INSTANCE_ID of the object that refers to them: their statements are read as "
                       "those of the file. Each graph needs its own INSTANCE_ID, as the parsers give it", len(not_other))
    return relations


def without_graph_ids(data):
    """*data* (pandas) without the objects that stand for a named graph, and with the VALUE ``""`` in the rows that refer to
    them: the CIM XML parsers give them new IDs, so they differ between two reads of the same file."""
    graph_IDs = get_graph_relations(data)["ID_TO"].tolist()
    data = data.loc[~data["ID"].isin(graph_IDs)]
    return data.assign(VALUE=data["VALUE"].mask(data["VALUE"].isin(graph_IDs), ""))


def split_instances(data):
    """The frame of each INSTANCE_ID (pandas or polars), in frame order; the rows without one are one instance."""
    if flavor(data) == "polars":
        return data.partition_by("INSTANCE_ID", maintain_order=True)
    # observed=True does not apply to an ArrowDtype dictionary column: its filtered-out values give empty groups
    return (frame for _, frame in data.groupby("INSTANCE_ID", observed=True, sort=False, dropna=False) if len(frame))


def of_instances(data, instances):
    """The rows of the *instances* (INSTANCE_IDs; None: the rows without one), pandas or polars."""
    texts = [str(instance) for instance in instances if instance is not None]
    if flavor(data) == "polars":
        import polars
        instance = polars.col("INSTANCE_ID")
        own = instance.cast(polars.Utf8).is_in(texts)
        return data.filter(own | instance.is_null() if None in instances else own)
    own = data["INSTANCE_ID"].astype(str).isin(texts)
    return data.loc[own | data["INSTANCE_ID"].isna() if None in instances else own]


def instances_sql(instances):
    """The rows :func:`of_instances` keeps, as a DuckDB condition."""
    texts = ", ".join("'" + str(instance).replace("'", "''") + "'" for instance in instances if instance is not None)
    return f"(INSTANCE_ID IN ({texts or 'NULL'}){' OR INSTANCE_ID IS NULL' if None in instances else ''})"


def named_instances(data):
    """``(INSTANCE_ID, file name, frame)`` per instance, as CIM XML names its files: the ``label`` of the
    instance's first ``Distribution`` object (:func:`distribution_labels`), else a new ``<uuid>.xml``.
    Excel and CSV replace the extension. A named graph has the KEY that refers to it in the name:
    ``EQ_diff_forwardDifferences.xml``."""
    if "INSTANCE_ID" not in data.columns:
        raise ValueError(f"One file per instance needs the column INSTANCE_ID, got {list(data.columns)}. "
                         "With single_file=True it is not needed.")
    relations = get_graph_relations(data)
    graph_KEYs = dict(zip(relations["INSTANCE_ID_TO"], relations["KEY"]))
    for frame in split_instances(data):
        INSTANCE_ID = next(iter(frame["INSTANCE_ID"]))
        name = next(iter(distribution_labels(frame)["VALUE"]), None) or f"{uuid.uuid4()}.xml"
        if KEY := graph_KEYs.get(instance_text(INSTANCE_ID)):
            name = f"_{KEY}".join(os.path.splitext(name))
        yield INSTANCE_ID, name, frame
