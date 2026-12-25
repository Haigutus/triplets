import argparse
import json
from pathlib import Path
import pandas
from triplets.tools import get_namespace_map
from triplets.rdfs_tools import rdfs_tools
from triplets.rdfs_tools.rdfs_tools import load_all_to_dataframe
from triplets.iri import RDF_NS, XSD_NS, is_iri, prefixes, split_iri
import logging

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).parents[2]
RDFS_ROOT = REPO_ROOT / "rdfs"
EXPORT_DIR = REPO_ROOT / "triplets" / "export_schema"

# Primitive → XSD; CIMDatatypes (Area, Money, …) resolve via their .value, see xsd_types_from_rdfs
cgmes_data_types_map = {
 'String': 'xsd:string',
 'Float': 'xsd:float',
 'Decimal': 'xsd:decimal',
 'Integer': 'xsd:integer',
 'Boolean': 'xsd:boolean',
 'Date': 'xsd:date',
 'DateTime': 'xsd:dateTime',
 'DateTimeStamp': 'xsd:dateTimeStamp',
 'Time': 'xsd:time',
 'MonthDay': 'xsd:gMonthDay',
 'Duration': 'xsd:duration',
 'UUID': 'xsd:string',
 'Version': 'xsd:string',
 'IRI': 'xsd:anyURI',
 'URI': 'xsd:anyURI',
 'StringIRI': 'xsd:anyURI',
 'StringFixedLanguage': 'xsd:string',
}


def _as_xsd(uri):
    return uri.replace(XSD_NS, "xsd:", 1) if isinstance(uri, str) and uri.startswith(XSD_NS) else None


def xsd_types_from_rdfs(profile_data):
    """CIMDatatype local name → ``xsd:float`` from its ``.value``.

    ``.value`` is typed by an XSD ``rdfs:range`` (typed RDFS) or by ``cims:dataType``
    pointing at a Primitive (``Area.value`` → ``Float``) or another CIMDatatype;
    the chain is followed until it reaches an XSD type or a ``cgmes_data_types_map`` key.
    """
    # Only CIMDatatypes: ordinary classes (CurrentLimit, SetPoint, …) also have a .value
    datatypes = set(profile_data.query(rdfs_tools.stereotype_query("CIMDatatype")).ID)
    datatypes |= set(profile_data.query("KEY == 'isCIMDatatype' and VALUE == 'True'").ID)
    domain = profile_data.loc[(profile_data["KEY"] == "domain") & profile_data["VALUE"].isin(datatypes), ["ID", "VALUE"]]
    targets = profile_data.loc[profile_data["KEY"].isin(["range", "dataType"])]
    targets = dict(zip(targets["ID"], targets["VALUE"]))
    value_of = {split_iri(typ)[1]: _as_xsd(target) or split_iri(target)[1]
                for prop_id, typ in zip(domain["ID"], domain["VALUE"])
                if split_iri(prop_id)[1].rsplit(".", 1)[-1] == "value"
                and (target := targets.get(prop_id))}

    def resolve(name):
        seen = set()
        while name in value_of and name not in seen and not name.startswith("xsd:"):
            seen.add(name)
            name = value_of[name]
        return name if name.startswith("xsd:") else cgmes_data_types_map.get(name)

    return {name: xsd for name in value_of if (xsd := resolve(name))}


DATATYPE_STEREOTYPES = ("Primitive", "CIMDatatype", "Compound", "ConstrainedPrimitive", "Enumeration")
"""A datatype entry's ``type``: the first of these among its stereotypes; the others (``eumd``, ``profcim``, …) stay in ``stereotype`` only."""


def prefixed_name(iri, prefix_of):
    """``http://www.w3.org/2000/01/rdf-schema#Class`` → ``rdfs:Class`` by *prefix_of* (namespace → prefix);
    a namespace without a prefix keeps the IRI whole."""
    namespace, name = split_iri(iri)
    prefix = prefix_of.get(namespace)
    return f"{prefix}:{name}" if prefix and name else iri


def source_values(profile_data, key, form):
    """object ID → the *form* of its *key* VALUEs, in row order, deduplicated."""
    rows = profile_data[profile_data["KEY"] == key]
    found = {}
    for object_id, value in zip(rows["ID"], rows["VALUE"]):
        found.setdefault(object_id, {})[form(value)] = None
    return {object_id: list(values) for object_id, values in found.items()}


cim_serializations = {
"552_ED1": {
    "id_attribute": "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}ID",
    "id_prefix": "_",
    "about_attribute": "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about",
    "about_prefix": "#_",
    "resource_attribute": "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}resource",
    "resource_prefix": "#_",
    "enumeration_attribute": "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}resource",
    "enumeration_prefix": "",
    },
"552_ED2": {
    "id_attribute": "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about",
    "id_prefix": "urn:uuid:",
    "about_attribute": "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about",
    "about_prefix": "urn:uuid:",
    "resource_attribute": "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}resource",
    "resource_prefix": "urn:uuid:",
    "enumeration_attribute": "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}resource",
    "enumeration_prefix": "",
    }
}

# Association ranges whose values are schema terms (CIM property IRIs), not object IDs: value_prefix ""
# makes the exporters look the name's namespace up, as for an enumeration value
VOCABULARY_RANGES = {"PropertyReference"}


def convert_profile(profile_data, serialization_version="552_ED2"):

    types = {**cgmes_data_types_map, **xsd_types_from_rdfs(profile_data)}

    id_attribute = cim_serializations[serialization_version]["id_attribute"]
    id_prefix = cim_serializations[serialization_version]["id_prefix"]

    about_attribute = cim_serializations[serialization_version]["about_attribute"]
    about_prefix = cim_serializations[serialization_version]["about_prefix"]

    resource_attribute = cim_serializations[serialization_version]["resource_attribute"]
    resource_prefix = cim_serializations[serialization_version]["resource_prefix"]

    enumeration_attribute = cim_serializations[serialization_version]["enumeration_attribute"]
    enumeration_prefix = cim_serializations[serialization_version]["enumeration_prefix"]

    # Get namspace map
    namespace_map, xml_base = get_namespace_map(profile_data)

    # Dictionary to keep current profile schema
    profile = {}
    profile["ProfileNamespaceMap"] = namespace_map
    profile["ProfileXMLBase"] = xml_base

    # get_object_data and the parameter pivot keep one VALUE per KEY; stereotype and rdf:type repeat
    prefix_of = {}
    for prefix, namespace in prefixes({"ProfileNamespaceMap": namespace_map}).items():
        prefix_of.setdefault(namespace, prefix)
    stereotypes = source_values(profile_data, "stereotype", lambda value: split_iri(value)[1] if is_iri(value) else value)
    rdf_types = source_values(profile_data, "type", lambda value: prefixed_name(value, prefix_of))

    def source_types(object_id):
        found = {"stereotype": stereotypes.get(object_id), "rdf:type": rdf_types.get(object_id)}
        return {field: values for field, values in found.items() if values}

    classes_defined_externally = profile_data.query(rdfs_tools.stereotype_query("Description")).ID.to_list()

    # Concrete classes are instantiated by ID; Description classes are defined in another
    # profile and referenced by about (e.g. NC associations attached to EQ objects)
    export_classes = list(dict.fromkeys(rdfs_tools.concrete_classes_list(profile_data) + classes_defined_externally))

    def add_parameter(parameter, parameter_meta):
        """Emit one attribute's definition as a top-level profile entry (datatype,
        multiplicity, enum values, ...). Returns its name, or None for an unused
        association (skipped). Does not attach it to a class — the caller does that."""

        # Pivot yields NaN for keys a parameter does not have, semantics expect them absent
        parameter_dict = {key: value for key, value in parameter_meta.to_dict().items() if pandas.notna(value)}

        # TODO - export this and add it to Association metadata
        association_used = parameter_dict.get("AssociationUsed")

        # If it is association but not used, we don't export it
        if association_used == 'No':
            return None

        parameter_namespace, parameter_name = rdfs_tools.get_namespace_and_name(parameter)

        parameter_def = {
            "description": parameter_dict.get("comment", ""),
            "multiplicity": parameter_dict["multiplicity"].split("M:")[1],
            "namespace": parameter_namespace
        }

        parameter_def["xsd:minOccours"], parameter_def["xsd:maxOccours"] = rdfs_tools.parse_multiplicity(parameter_dict["multiplicity"])

        # If association
        if association_used == 'Yes':
            parameter_def["attrib"] = {
                "attribute": resource_attribute,
                "value_prefix": "" if split_iri(parameter_dict["range"])[1] in VOCABULARY_RANGES else resource_prefix
            }

            parameter_def["type"] = "Association"
            parameter_def["xsd:type"] = "xsd:anyURI"
            parameter_def["range"] = parameter_dict["range"]

        else:
            data_type = parameter_dict.get("dataType")
            range_uri = parameter_dict.get("range")
            if not data_type and range_uri and split_iri(range_uri)[1] in types:
                data_type = range_uri

            if data_type:

                parameter_def["type"] = "Attribute"

                data_type_namespace, data_type_name = rdfs_tools.get_namespace_and_name(data_type)

                data_type_meta = profile_data.get_object_data(data_type).to_dict()
                data_type_types = source_types(data_type)
                data_type_kind = next((kind for kind in DATATYPE_STEREOTYPES
                                       if kind in data_type_types.get("stereotype", [])), "")
                if not data_type_kind:
                    logger.warning("Datatype %s has none of the stereotypes %s, type left empty",
                                   data_type, ", ".join(DATATYPE_STEREOTYPES))

                xsd = {"xsd:type": types.get(data_type_name, "")}
                profile[data_type_name] = {
                    "description": data_type_meta.get("comment", ""),
                    "type": data_type_kind,
                    **data_type_types,
                    **xsd,
                    "namespace": data_type_namespace,
                }
                parameter_def["dataType"] = data_type_name
                parameter_def.update(xsd)
                if data_type == RDF_NS + "LangString":    # NC instances write xml:lang="en"
                    parameter_def["language"] = "en"

            elif xsd := _as_xsd(range_uri):
                parameter_def["type"] = "Attribute"
                parameter_def["xsd:type"] = xsd

            # If enumeration
            else:
                parameter_def["attrib"] = {
                    "attribute": enumeration_attribute,
                    "value_prefix": enumeration_prefix  # TODO - prefix should be used per value
                }
                parameter_def["type"] = "Enumeration"
                parameter_def["xsd:type"] = "xsd:anyURI"
                parameter_def["range"] = parameter_dict["range"]
                parameter_def["values"] = []

                # Add allowed values
                values = profile_data.query(f"VALUE == '{parameter_dict['range']}' and KEY == 'type'").ID.tolist()

                for value in values:

                    value_namespace, value_name = rdfs_tools.get_namespace_and_name(value)
                    value_meta = profile_data.get_object_data(value).to_dict()

                    value_def = {
                        "description": value_meta.get("comment", ""),
                        "namespace": value_namespace,
                        "type": "EnumerationValue",
                        **source_types(value),
                    }

                    parameter_def["values"].append(value_name)
                    profile[value_name] = value_def

        # Add parameter definition
        parameter_def.update(source_types(parameter))
        profile[parameter_name] = parameter_def
        return parameter_name

    parameter_names = {}                 # parameter → its name; an inherited one is on every subclass
    for concrete_class in export_classes:

        # Define class namespace
        class_namespace, class_name = rdfs_tools.get_namespace_and_name(concrete_class)

        class_meta = profile_data.get_object_data(concrete_class).to_dict()

        # ----------------------------------------------------------------------
        # 1. Decide *how* the class is identified in the XML output
        # ----------------------------------------------------------------------
        #   * If the class lives **inside** this profile → use the normal RDF-ID
        #   * If the class is **imported** from another profile (EQ, TP, …) → use
        #     the “about” attribute (the class already has a global URI)
        # ----------------------------------------------------------------------
        class_is_local = concrete_class not in classes_defined_externally
        class_ID_attribute = id_attribute if class_is_local else about_attribute
        class_ID_prefix = id_prefix if class_is_local else about_prefix

        class_parameters_table, class_inheritance = rdfs_tools.parameters_tableview_all(profile_data, concrete_class)


        # Add class definition
        profile[class_name] = {
            "attrib": {
                "attribute": class_ID_attribute,
                "value_prefix": class_ID_prefix
            },
            "type": "Class",
            **source_types(concrete_class),
            "inheritance": list(class_inheritance),
            "stereotyped": not class_is_local,
            "namespace": class_namespace,
            "description": class_meta.get("comment", ""),
            "parameters": []
        }

        # Add attributes
        for parameter, parameter_meta in class_parameters_table.iterrows():
            if parameter not in parameter_names:
                parameter_names[parameter] = add_parameter(parameter, parameter_meta)
            if parameter_names[parameter] is not None:
                profile[class_name]["parameters"].append(parameter_names[parameter])

    # Orphaned attributes: rdf:Property records with no class binding at all (no
    # rdfs:domain and no schema:domainIncludes). Their definition is still emitted
    # as a top-level entry so it is not lost — it is simply not referenced by any
    # class. A consumer can recover the unreferenced set by diffing the property
    # entries against the classes' parameter lists. A property that carries a
    # binding but is skipped for other reasons (e.g. an unused inverse association)
    # is bound, not orphaned.
    bound_ids = set(profile_data.query("KEY in ['domain', 'domainIncludes']")["ID"])
    all_property_ids = profile_data.query(
        "KEY == 'type' and VALUE == 'http://www.w3.org/1999/02/22-rdf-syntax-ns#Property'")["ID"].unique()
    orphan_ids = [pid for pid in all_property_ids if pid not in bound_ids]
    if orphan_ids:
        logger.warning("%d attribute(s) have no class binding (no rdfs:domain / schema:domainIncludes) "
                       "— emitted without a class: %s", len(orphan_ids), ", ".join(sorted(orphan_ids)))
        orphan_rows = profile_data[profile_data["ID"].isin(orphan_ids)].drop_duplicates(["ID", "KEY"])
        orphan_table = orphan_rows.pivot(index="ID", columns="KEY")["VALUE"]
        for parameter, parameter_meta in orphan_table.iterrows():
            add_parameter(parameter, parameter_meta)

    return profile

def convert(data, serialization_version="552_ED2"):

   # Dictionary to keep all configurations
    #conf_dict = {}
    conf_list = []

    # For each profile in loaded RDFS
    profiles = data["INSTANCE_ID"].unique()

    for profile in profiles:
        profile_data = data.query(f"INSTANCE_ID == '{profile}'")

        # Get current profile metadata
        metadata = get_metadata(profile_data).to_dict()
        metadata["serialization"] = serialization_version
        #profile_name = metadata["keyword"]

        profile = {"ProfileMetadata": metadata}

        profile.update(convert_profile(profile_data, serialization_version))

        #conf_dict[profile_name] = profile
        conf_list.append(profile)

    return conf_list

def insert_profile_into_profile(insert_to, insert_what, subset=None):

    insert_to = insert_to.copy()

    insert_to.update(insert_what.get(subset, insert_what))

    return insert_to




def get_metadata(data):

    # OWL metadata
    metadata = rdfs_tools.get_owl_metadata(data)

    # Get some data from category
    category = data.merge(data.query("VALUE == 'http://iec.ch/TC57/1999/rdf-schema-extensions-19990926#ClassCategory'")["ID"])
    category = category[category.ID.str.contains("Profile")]
    category_metadata = category.query("KEY == 'label' or KEY == 'comment'")[["KEY", "VALUE"]].set_index("KEY")["VALUE"]


    if metadata.empty:
        # Make Older CGMES 2.4 ENTSO-E CIM RDFS metadata compatible with new owl based metadata
        metadata = rdfs_tools.get_profile_metadata(data)

        if not metadata.empty:

            metadata["publisher"] = "ENTSO-E"
            metadata["title"] = metadata["shortName"]
            metadata["keyword"] = metadata["shortName"]
            metadata["versionInfo"] = uml.split("v")[-1] if (uml := metadata.get("entsoeUML")) else ""
            metadata["modified"] = metadata["date"]
            # The ENTSO-E profile URI headers declare in Model.profile (EQ / EQBD: the core one, FH: the European one)
            metadata["versionIRI"] = next((metadata[key] for key in ("entsoeURI", "entsoeURIcore", "europeanProfileURI")
                                           if key in metadata), "")

    metadata = pandas.concat([metadata, category_metadata])
    metadata["title"] = data.type_tableview("Distribution").label.iloc[0].rsplit("/",1)[-1]

    return metadata


def export_single_profile(path, serialization_version="552_ED2", additional_metadata=None):

    data = load_all_to_dataframe(path)

    metadata = get_metadata(data).to_dict()

    if additional_metadata:
        metadata.update(additional_metadata)

    conf_dict = convert(data, serialization_version)

    metadata["serialization_version"] = serialization_version

    file_name = "../export_schema/{publisher}_{keyword}_{versionInfo}_{modified}_{serialization_version}.json".format(**metadata)

    with open(file_name, "w") as file_object:
        json.dump(conf_dict, file_object, indent=4)

    return conf_dict

def profile_version_iris(prof_dir):
    """Map each IRI that identifies a profile's RDFS to the PROF profile's ``owl:versionIRI``.

    The keys are the profile's own versionIRI (CGMES: the RDFS reuses it) and its
    ``prof:hasResource`` entries (NCP: the vocabulary resource is the RDFS versionIRI).
    A key two profiles claim (shared constraints) identifies neither and is dropped.
    No PROF directory gives {}.
    """
    files = rdfs_tools.list_of_files(str(prof_dir), ".rdf") if Path(prof_dir).is_dir() else []
    if not files:
        return {}

    data = load_all_to_dataframe(files)
    links = data[data.KEY.isin(["versionIRI", "hasResource"])]
    version_of = dict(links[links.KEY == "versionIRI"][["ID", "VALUE"]].values)

    index, ambiguous = {}, set()
    for profile, link in links[links.ID.isin(version_of)][["ID", "VALUE"]].values:
        if index.setdefault(link, version_of[profile]) != version_of[profile]:
            ambiguous.add(link)
    return {link: version for link, version in index.items() if link not in ambiguous}


def index_by_keyword(merged_profiles):
    """Index profiles by their keyword; profiles without one are dropped with an error."""
    indexed = {}
    for profile in merged_profiles:
        if "keyword" in profile["ProfileMetadata"]:
            indexed[profile["ProfileMetadata"]["keyword"]] = profile
        else:
            logger.error(f"Missing keyword in profile: {profile['ProfileMetadata']}, will not be included in export")

    return indexed


def index_largest_per_keyword(merged_profiles):
    """Index profiles by keyword (underscores stripped), keeping the largest profile per keyword."""
    loaded_meta = pandas.DataFrame(
        [{"profileSize": len(meta), **meta["ProfileMetadata"]} for meta in merged_profiles])

    largest = loaded_meta.groupby("keyword")["profileSize"].idxmax().to_list()

    return {profile["ProfileMetadata"]["keyword"].replace("_", ""): profile
            for index, profile in enumerate(merged_profiles) if index in largest}


# header: the RDFS files of the file header, in the order they decide (``load_header``). The CGMES one is the
# published File Header; the document header adds the dcterms, dcat, prov and eumd KEYs of a FullModel.
BUNDLES = {
    "ENTSOE_CGMES_2.4.15": dict(rdfs_dir="ENTSOE_CGMES_2.4.15",
                                header=["ENTSOE_CGMES_2.4.15/FileHeader.rdf",
                                        "ENTSOE_FH/Header-AP-Voc-RDFS2020_v2-3-5.rdf"],
                                index=index_largest_per_keyword),
    "ENTSOE_CGMES_3.0.0":  dict(rdfs_dir="ENTSOE_CGMES_3.0.0",
                                header=["ENTSOE_CGMES_3.0.0/61970-600-2_Header-AP-Voc-RDFS2020_v3-0-0.rdf",
                                        "ENTSOE_FH/Header-AP-Voc-RDFS2020_v2-3-5.rdf"],
                                exclude={"61970-600-2_Header-AP-Voc-RDFS2020_v3-0-0.rdf"},
                                index=index_by_keyword),
    "ENTSOE_NC_2.4.1":     dict(rdfs_dir="ENTSOE_NC_2.4.1",
                                header=["ENTSOE_NC_2.4.1/DatasetMetadata-AP-Voc-RDFS2020.rdf"],
                                exclude={"DatasetMetadata-AP-Voc-RDFS2020.rdf"},
                                external_values="ENTSOE_ERD/PropertyReference_NCP_5.0.0.rdf",
                                index=index_by_keyword),
    # 2.5.0 binds the DatasetMetadata attributes to their class with schema:domainIncludes
    "ENTSOE_NC_2.5.0":     dict(rdfs_dir="ENTSOE_NC_2.5.0",
                                header=["ENTSOE_NC_2.5.0/DatasetMetadata-AP-Voc-RDFS2020.rdf"],
                                exclude={"DatasetMetadata-AP-Voc-RDFS2020.rdf"},
                                external_values="ENTSOE_ERD/PropertyReference_NCP_5.1.0.rdf",
                                index=index_by_keyword),
}


def external_values(path):
    """name → namespaces, in file order: the schema term IRIs a reference-data collection lists
    (``prov:hadMember``); one property is listed once per CIM namespace."""
    found = {}
    for value in load_all_to_dataframe(str(path)).query("KEY == 'hadMember'").VALUE:
        namespace, name = split_iri(value)
        found.setdefault(name, []).append(namespace)
    return found


def add_external_values(profiles, values):
    """An ``ExternalValue`` entry, in every section with a vocabulary-range association, for each
    value name the bundle defines nowhere — a name defined in any section is resolved from that
    entry, and a stub would shadow it. Namespace: the first listed one the bundle binds."""
    defined = {name for profile in profiles.values() for name in profile}
    bound = {namespace for profile in profiles.values() for namespace in profile["ProfileNamespaceMap"].values()}
    sections = [profile for profile in profiles.values()
                if any(isinstance(entry, dict) and entry.get("type") == "Association"
                       and split_iri(entry["range"])[1] in VOCABULARY_RANGES for entry in profile.values())]
    for name, namespaces in values.items():
        if name in defined:
            continue
        namespace = next((namespace for namespace in namespaces if namespace in bound), None)
        if namespace is None:
            namespace = namespaces[0]
            logger.warning("External value %s: no listed namespace is bound in the bundle, using %s", name, namespace)
        for profile in sections:
            profile[name] = {"namespace": namespace, "type": "ExternalValue"}


def add_missing_entries(profile, header):
    """Add to *profile* what it lacks of *header*: entries, namespaces, and the parameters of a class both have.
    What *profile* has stays as it is."""
    for prefix, namespace in header["ProfileNamespaceMap"].items():
        profile["ProfileNamespaceMap"].setdefault(prefix, namespace)
    for name, entry in header.items():
        own = profile.setdefault(name, entry)
        if "parameters" in entry:
            own["parameters"] += [key for key in entry["parameters"] if key not in own["parameters"]]


def load_header(files):
    """The file header of a bundle: the first RDFS file, with what the next ones add (``add_missing_entries``)."""
    header, *others = [convert(load_all_to_dataframe(str(RDFS_ROOT / file)), "552_ED2")[0] for file in files]
    for other in others:
        add_missing_entries(header, other)
    return header


def build_bundle(name, spec, serialization_versions=("552_ED1", "552_ED2")):

    # Load Header
    header = load_header(spec["header"])

    # Identity of the header profile injected into each section
    header_metadata = {key: value for key, value in header["ProfileMetadata"].items()
                       if key in ("keyword", "title", "identifier", "versionInfo", "versionIRI")}

    # Load Schema
    files_list = [file for file in rdfs_tools.list_of_files(str(RDFS_ROOT / spec["rdfs_dir"]), ".rdf")
                  if Path(file).name not in spec.get("exclude", set())]
    data = load_all_to_dataframe(files_list)
    profile_iris = profile_version_iris(RDFS_ROOT / spec["rdfs_dir"] / "PROF")
    values = external_values(RDFS_ROOT / spec["external_values"]) if "external_values" in spec else {}

    for serialization_version in serialization_versions:

        merged_profiles = convert(data, serialization_version)
        indexed_profiles = spec["index"](merged_profiles)

        for keyword, profile in indexed_profiles.items():
            # Profile IRI instances declare: from PROF when present, else the RDFS versionIRI
            metadata = profile["ProfileMetadata"]
            if version_iri := metadata.get("versionIRI"):
                metadata["profileVersionIRI"] = profile_iris.get(version_iri, version_iri)

            add_missing_entries(profile, header)
            profile["ProfileMetadata"]["header"] = header_metadata

        add_external_values(indexed_profiles, values)

        export_file_name = EXPORT_DIR / f"{name}_{serialization_version}.json"

        with open(export_file_name, "w") as file_object:
            json.dump(indexed_profiles, file_object, indent=4)

        logger.info(f"Exported to {export_file_name}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Generate export schema JSON bundles from RDFS")
    parser.add_argument("bundles", nargs="*", choices=[[], *BUNDLES], default=[],
                        help="bundle names to generate (default: all)")
    args = parser.parse_args(argv)

    for name in args.bundles or BUNDLES:
        build_bundle(name, BUNDLES[name])


if __name__ == '__main__':

    import sys
    logging.basicConfig(stream=sys.stdout,
                        format='%(levelname) -10s %(asctime)s %(name) -30s %(funcName) -35s %(lineno) -5d: %(message)s',
                        level=logging.INFO)
    main()








