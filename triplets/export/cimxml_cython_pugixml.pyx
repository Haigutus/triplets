# distutils: language = c++
# cython: language_level=3, boundscheck=False, wraparound=False
"""CIM XML export: Arrow columns → pugixml DOM → XML bytes (zero-copy read).

Reads ID/KEY/VALUE columns directly from Arrow string arrays through the
shared triplets/_arrow accessor (utf8 / large_utf8 / string_view, optionally
dictionary-encoded), builds the XML tree via pugixml C++ DOM, then
serializes. String data flows from Arrow buffers through C++ string_views
into pugixml nodes.
"""
from functools import cache
from itertools import chain, count

from lxml import etree

from triplets.export.cimxml_utils import warn_undefined_enums

from libcpp.string cimport string
from libcpp.vector cimport vector
from libcpp.memory cimport shared_ptr
from libcpp cimport bool as cbool
from libc.string cimport memcmp, strlen, strcmp
from libc.stdint cimport int64_t
from libc.stddef cimport size_t

# Arrow C++ types from pyarrow Cython API
from pyarrow.includes.libarrow cimport (
    CArray,
    CRecordBatch,
)
from pyarrow.lib cimport pyarrow_unwrap_array, pyarrow_unwrap_batch

# pugixml C++ declarations
cdef extern from "pugixml.hpp" namespace "pugi":
    const unsigned int format_indent
    const unsigned int format_raw

    cdef cppclass xml_attribute:
        xml_attribute() except +
        cbool set_name(const char*)
        cbool set_value(const char*)

    cdef cppclass xml_node:
        xml_node() except +
        xml_node append_child(const char* name)
        xml_attribute append_attribute(const char* name)
        cbool set_value(const char*)
        xml_node append_child(int type)

    cdef cppclass xml_document:
        xml_document() except +
        xml_node append_child(const char* name)
        xml_node append_child(int type)
        void save(xml_writer& writer, const char* indent, unsigned int flags, int encoding) const

    int node_declaration "pugi::node_declaration"
    int node_comment "pugi::node_comment"
    int node_pcdata "pugi::node_pcdata"
    int encoding_utf8 "pugi::encoding_utf8"

    cdef cppclass xml_writer:
        pass


# Inline C++ helpers
cdef extern from *:
    """
    #include <cstring>
    #include <string>
    #include <vector>
    #include <unordered_map>
    #include "pugixml.hpp"

    // A carriage return is written as &#13;: a reader turns a bare one into a line feed. pugixml
    // escapes it in attributes but not in text, and writes none of its own.
    class string_writer : public pugi::xml_writer {
    public:
        std::string result;
        void write(const void* data, size_t size) override {
            const char* text = static_cast<const char*>(data);
            const char* end = text + size;
            while (const char* cr = static_cast<const char*>(memchr(text, 0x0D, end - text))) {
                result.append(text, cr - text).append("&#13;");
                text = cr + 1;
            }
            result.append(text, end - text);
        }
    };

    // Whether XML 1.0 can hold every character of UTF-8 *text*: no control character other than
    // tab, line feed and carriage return, no U+FFFE or U+FFFF (the characters lxml refuses).
    static inline bool is_xml_text(const std::string& text) {
        const unsigned char* bytes = reinterpret_cast<const unsigned char*>(text.data());
        for (size_t i = 0; i < text.size(); i++) {
            if (bytes[i] < 0x20 && bytes[i] != 0x09 && bytes[i] != 0x0A && bytes[i] != 0x0D) return false;
            if (bytes[i] == 0xEF && i + 2 < text.size() && bytes[i + 1] == 0xBF && bytes[i + 2] >= 0xBE) return false;
        }
        return true;
    }

    // Stores xml_node handles in C++ (can't put them in Python dicts)
    class node_store {
    public:
        std::vector<pugi::xml_node> nodes;

        int add(pugi::xml_node n) {
            int idx = (int)nodes.size();
            nodes.push_back(n);
            return idx;
        }

        pugi::xml_node append_child_to(int idx, const char* name) {
            return nodes[idx].append_child(name);
        }
    };

    // Tag definition resolved at setup time
    struct TagDef {
        std::string tag;         // "cim:ACLineSegment.r"
        std::string attr_name;   // "rdf:resource" or ""
        std::string value_prefix;// "#_" or ""
        std::string text_prefix; // "" usually
        std::string datatype;    // rdf:datatype IRI of a literal, or ""
        std::string language;    // xml:lang tag of a literal, or ""
        bool is_ref;             // true if has attrib (resource/ID)
        bool needs_enum_lookup;  // true if value_prefix was empty on a ref
        int unbound;             // index of the tag's unbound namespace until the tag gets its prefix, else -1
    };

    // Absolute IRI already: the native mirror of triplets.iri.is_iri (URI_PREFIXES).
    static inline bool is_iri(const std::string& text) {
        return text.rfind("http://", 0) == 0 || text.rfind("https://", 0) == 0 || text.rfind("urn:", 0) == 0;
    }

    // Class definition resolved at setup time
    struct ClassDef {
        std::string tag;         // "cim:ACLineSegment"
        std::string id_attr;     // "rdf:ID"
        std::string id_prefix;   // "_"
        int unbound;             // index of the tag's unbound namespace until the tag gets its prefix, else -1
    };
    """
    cdef cppclass string_writer(xml_writer):
        string_writer() except +
        string result

    cdef cppclass node_store:
        node_store() except +
        int add(xml_node n)
        xml_node append_child_to(int idx, const char* name)

    cdef cppclass TagDef:
        string tag
        string attr_name
        string value_prefix
        string text_prefix
        string datatype
        string language
        cbool is_ref
        cbool needs_enum_lookup
        int unbound

    cbool is_iri(const string& text)
    cbool is_xml_text(const string& text)

    cdef cppclass ClassDef:
        string tag
        string id_attr
        string id_prefix
        int unbound


# std::string_view (minimal — declared by hand, not via a Cython stdlib pxd)
cdef extern from "<string_view>" namespace "std":
    cdef cppclass string_view "std::string_view":
        string_view() except +
        const char* data() const
        size_t size() const


# Shared Arrow string-column accessor (triplets/_arrow/string_column.h):
# utf8 / large_utf8 / string_view, optionally dictionary-encoded, null-aware.
cdef extern from "string_column.h" namespace "triplets_arrow":
    cdef cppclass StringColumn:
        StringColumn() except +
        cbool is_null(int64_t row) const
        string_view value(int64_t row) const
        int64_t dict_code(int64_t row) const

    StringColumn resolve_string_column "triplets_arrow::StringColumn::resolve" (
        shared_ptr[CArray] array, const string& name) except +


def generate_xml_from_arrow(arrow_table_or_batch,
                            dict schema_namespaces,
                            dict namespace_map,
                            dict instance_rdf_map,
                            str file_name,
                            str class_KEY="Type",
                            cbool export_undefined=True,
                            comment=None,
                            str undefined_namespace="http://triplets#",
                            dict key_datatypes=None,
                            dict key_languages=None):
    """Generate CIM RDF/XML bytes directly from Arrow columnar data.

    Reads Arrow string arrays at C++ level (zero-copy GetString),
    builds pugixml DOM, serializes to bytes.

    Parameters
    ----------
    arrow_table_or_batch : pyarrow.RecordBatch or pyarrow.Table
        Must have columns: ID, KEY, VALUE — utf8, large_utf8 or string_view
        columns, optionally dictionary-encoded (any index width)
    schema_namespaces : dict
        name → namespace over the whole schema (triplets.iri.namespaces)
    namespace_map : dict
        prefix → namespace, declared on the root; the prefix "" or None is the
        default namespace. A namespace it leaves unbound is written under a
        generated prefix (rdf for the RDF namespace, else ns0, ns1, … in order
        of first use), declared on the root. An attribute takes no default
        namespace: it gets a generated prefix too.
    instance_rdf_map : dict
    file_name : str
    class_KEY : str
    export_undefined : bool
    comment : str or None
    key_datatypes : dict or None
        KEY → rdf:datatype IRI written on literal elements (None / missing: none)
    key_languages : dict or None
        KEY → xml:lang tag written on literal elements (missing: none)

    Returns
    -------
    bytes : UTF-8 encoded XML

    Raises
    ------
    ValueError
        An ID, a VALUE or the comment holds a character XML 1.0 cannot hold.
    """
    import pyarrow as pa

    # Convert Table to RecordBatch if needed
    if isinstance(arrow_table_or_batch, pa.Table):
        batch = arrow_table_or_batch.to_batches()[0] if arrow_table_or_batch.num_rows > 0 else None
        if batch is None:
            return b""
        # If table has multiple batches, combine
        if len(arrow_table_or_batch.to_batches()) > 1:
            batch = arrow_table_or_batch.combine_chunks().to_batches()[0]
    else:
        batch = arrow_table_or_batch

    # Get column indices
    schema = batch.schema
    id_idx = schema.get_field_index("ID")
    key_idx = schema.get_field_index("KEY")
    val_idx = schema.get_field_index("VALUE")

    # Resolve to the shared C++ accessor (validates the column types)
    cdef StringColumn id_col = resolve_string_column(pyarrow_unwrap_array(batch.column(id_idx)), b"ID")
    cdef StringColumn key_col = resolve_string_column(pyarrow_unwrap_array(batch.column(key_idx)), b"KEY")
    cdef StringColumn val_col = resolve_string_column(pyarrow_unwrap_array(batch.column(val_idx)), b"VALUE")

    cdef int64_t n = batch.num_rows
    cdef int64_t i

    # namespace → prefix; "" is the default namespace, kept only for a namespace without another prefix
    cdef dict uri_to_prefix = {}
    for prefix, uri in namespace_map.items():
        if prefix or uri not in uri_to_prefix:
            uri_to_prefix[uri] = prefix or ""

    # A namespace without a usable prefix in the map gets a generated one when a name is
    # written with it (rdf for the RDF namespace, else ns0, ns1, …), declared on the root.
    RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
    cdef dict generated = {}           # namespace → generated prefix, in order of first use

    def _generated_prefix(ns):
        if ns not in generated:
            taken = {*namespace_map, *generated.values()}
            names = chain(("rdf",) if ns == RDF_NS else (), map("ns{}".format, count()))
            generated[ns] = next(name for name in names if name not in taken)
        return generated[ns]

    def _element_prefix(ns):
        """The prefix an element of *ns* is written with: "" for the default namespace or none."""
        return _generated_prefix(ns) if ns and ns not in uri_to_prefix else uri_to_prefix.get(ns, "")

    @cache
    def _undefined_tag(name):
        """The tag of an undefined class or KEY; ValueError for a name that is no XML name, as the lxml engine."""
        if not is_xml_text(name.encode('utf-8')):
            raise ValueError(f"A character XML cannot hold in the class or KEY {name!r}")
        etree.QName(undefined_namespace, name)
        prefix = _element_prefix(undefined_namespace)
        return (f"{prefix}:{name}" if prefix else name).encode('utf-8')

    def _attribute_name(ns, local_name):
        """``prefix:local_name`` — an attribute is never in the default namespace."""
        return f"{uri_to_prefix.get(ns) or _generated_prefix(ns)}:{local_name}" if ns else local_name

    # the RDF names (rdf:RDF, rdf:about, rdf:datatype, rdf:Description) share the attribute prefix
    cdef string rdf_about_attr = _attribute_name(RDF_NS, "about").encode('utf-8')
    cdef string rdf_datatype_attr = _attribute_name(RDF_NS, "datatype").encode('utf-8')
    rdf_description = _attribute_name(RDF_NS, "Description")
    key_datatypes = key_datatypes or {}
    key_languages = key_languages or {}

    def _parse_attrib(full_attrib):
        if full_attrib.startswith("{"):
            ns_end = full_attrib.index("}")
            return _attribute_name(full_attrib[1:ns_end], full_attrib[ns_end + 1:])
        return full_attrib

    # Pre-build C++ ClassDef and TagDef lookup maps
    # We use Python dicts with string keys -> index into C++ vectors
    cdef vector[ClassDef] class_defs_vec
    cdef dict class_defs_idx = {}  # class_name -> int index

    cdef vector[TagDef] tag_defs_vec
    cdef dict tag_defs_idx = {}  # KEY -> int index

    cdef ClassDef cd
    cdef TagDef td
    cdef list unbound = []             # namespaces of the definitions that wait for a generated prefix

    def _tag(ns, local_name):
        """(tag, index in *unbound* or -1): a tag of an unbound namespace is the local name
        until its first use, which gives it the generated prefix."""
        if ns and ns not in uri_to_prefix:
            if ns not in unbound:
                unbound.append(ns)
            return local_name.encode('utf-8'), unbound.index(ns)
        prefix = uri_to_prefix.get(ns)
        return (f"{prefix}:{local_name}" if prefix else local_name).encode('utf-8'), -1

    for key, defn in instance_rdf_map.items():
        if not isinstance(defn, dict):
            continue
        if defn.get("type") == "Class":
            cd.tag, cd.unbound = _tag(defn["namespace"], key)
            cd.id_attr = _parse_attrib(defn["attrib"]["attribute"]).encode('utf-8')
            cd.id_prefix = defn["attrib"]["value_prefix"].encode('utf-8')
            class_defs_idx[key] = class_defs_vec.size()
            class_defs_vec.push_back(cd)
        elif defn.get("namespace"):
            # as a Type VALUE: a name the schema gives a namespace but no Class entry (an enumeration
            # value as rdf:type) — that namespace, and the ID form of an undefined class
            cd.tag, cd.unbound = _tag(defn["namespace"], key)
            cd.id_attr = rdf_about_attr
            cd.id_prefix = b"urn:uuid:"
            class_defs_idx[key] = class_defs_vec.size()
            class_defs_vec.push_back(cd)
            # as a KEY
            td.tag, td.unbound = _tag(defn["namespace"], key)
            attrib = defn.get("attrib")
            td.text_prefix = defn.get("text", "").encode('utf-8')
            td.datatype = (key_datatypes.get(key) or "").encode('utf-8')
            td.language = key_languages.get(key, "").encode('utf-8')
            if attrib:
                td.is_ref = True
                td.attr_name = _parse_attrib(attrib["attribute"]).encode('utf-8')
                vp = attrib.get("value_prefix", "")
                td.value_prefix = vp.encode('utf-8')
                td.needs_enum_lookup = (vp == "")
            else:
                td.is_ref = False
                td.attr_name = b""
                td.value_prefix = b""
                td.needs_enum_lookup = False
            tag_defs_idx[key] = tag_defs_vec.size()
            tag_defs_vec.push_back(td)

    # Build pugixml document
    cdef xml_document doc
    cdef xml_node decl_node, rdf_root, obj_node, attr_node
    cdef bytes uri_bytes, datatype_bytes, language_bytes

    decl_node = doc.append_child(node_declaration)
    decl_node.append_attribute(b"version").set_value(b"1.0")
    decl_node.append_attribute(b"encoding").set_value(b"UTF-8")

    cdef bytes comment_bytes
    if comment:
        # no character reference in a comment: the line ends as a reader gives them
        comment_bytes = comment.replace("\r\n", "\n").replace("\r", "\n").encode('utf-8')
        if not is_xml_text(comment_bytes):
            raise ValueError(f"A character XML cannot hold in the comment {comment!r}")
        doc.append_child(node_comment).set_value(<const char*>comment_bytes)

    cdef bytes root_tag = _attribute_name(RDF_NS, "RDF").encode('utf-8')
    rdf_root = doc.append_child(<const char*>root_tag)
    for prefix, uri in namespace_map.items():
        ns_attr_name = (f"xmlns:{prefix}" if prefix else "xmlns").encode('utf-8')
        uri_bytes = uri.encode('utf-8')
        rdf_root.append_attribute(<const char*>ns_attr_name).set_value(<const char*>uri_bytes)

    # Node store for class elements
    cdef node_store store
    cdef dict obj_index = {}  # obj_id(str) -> int index in store
    cdef int store_idx
    cdef int cd_idx, td_idx

    # Temp C++ strings for reading Arrow data
    cdef string s_id, s_key, s_value, s_combined, s_tag
    cdef set namespace_maps = set()    # IDs of the NamespaceMap objects
    cdef string_view sv_id, sv_key, sv_value
    cdef bytes class_key_bytes = class_KEY.encode('utf-8')
    cdef const char* class_key_ptr = class_key_bytes
    cdef size_t class_key_len = len(class_key_bytes)

    # ── First pass: create class elements ──────────────────────────
    for i in range(n):
        if key_col.is_null(i) or id_col.is_null(i) or val_col.is_null(i):
            continue
        sv_key = key_col.value(i)
        if sv_key.size() != class_key_len or memcmp(sv_key.data(), class_key_ptr, class_key_len) != 0:
            continue

        sv_id = id_col.value(i)
        s_id.assign(sv_id.data(), sv_id.size())
        sv_value = val_col.value(i)
        s_value.assign(sv_value.data(), sv_value.size())

        # Look up class definition
        py_class_name = s_value.decode('utf-8')
        py_cd_idx = class_defs_idx.get(py_class_name)

        if py_cd_idx is not None:
            cd_idx = <int>py_cd_idx
            if class_defs_vec[cd_idx].unbound >= 0:
                s_tag = f"{_generated_prefix(unbound[class_defs_vec[cd_idx].unbound])}:".encode('utf-8')
                class_defs_vec[cd_idx].tag = s_tag + class_defs_vec[cd_idx].tag
                class_defs_vec[cd_idx].unbound = -1
            obj_node = rdf_root.append_child(class_defs_vec[cd_idx].tag.c_str())
            if is_iri(s_id):                              # an absolute IRI is the ID itself: rdf:about, no prefix
                obj_node.append_attribute(rdf_about_attr.c_str()).set_value(s_id.c_str())
            else:                                         # the schema's attribute: prefix + id
                s_combined = class_defs_vec[cd_idx].id_prefix
                s_combined.append(s_id)
                obj_node.append_attribute(class_defs_vec[cd_idx].id_attr.c_str()).set_value(s_combined.c_str())
        elif export_undefined:
            # rdf:Description is "no shorthand type", not a class: written back as rdf:Description
            if py_class_name == "Description":      # mirror of triplets.iri.DESCRIPTION_TYPE
                s_tag = rdf_description.encode('utf-8')
            else:
                s_tag = _undefined_tag(py_class_name)
            obj_node = rdf_root.append_child(s_tag.c_str())
            s_combined.assign(b"" if is_iri(s_id) else b"urn:uuid:")
            s_combined.append(s_id)
            obj_node.append_attribute(rdf_about_attr.c_str()).set_value(s_combined.c_str())
        else:
            continue

        py_id = s_id.decode('utf-8')
        if not is_xml_text(s_id):
            raise ValueError(f"A character XML cannot hold in the ID {py_id!r}")
        if py_class_name == "NamespaceMap":
            namespace_maps.add(py_id)
        store_idx = store.add(obj_node)
        obj_index[py_id] = store_idx

    # ── Second pass: add attributes ──────────────────────────────
    cdef set undefined_enums = set()
    for i in range(n):
        if key_col.is_null(i) or id_col.is_null(i) or val_col.is_null(i):
            continue
        sv_key = key_col.value(i)
        if sv_key.size() == class_key_len and memcmp(sv_key.data(), class_key_ptr, class_key_len) == 0:
            continue

        sv_id = id_col.value(i)
        s_id.assign(sv_id.data(), sv_id.size())
        py_id = s_id.decode('utf-8')

        py_store_idx = obj_index.get(py_id)
        if py_store_idx is None:
            continue

        sv_value = val_col.value(i)
        s_value.assign(sv_value.data(), sv_value.size())

        s_key.assign(sv_key.data(), sv_key.size())
        py_key = s_key.decode('utf-8')
        py_td_idx = tag_defs_idx.get(py_key)

        if py_td_idx is not None:
            td_idx = <int>py_td_idx

            # the value (and whether the row is written at all) is decided BEFORE the
            # element is appended — an undefined enum value must not leave an empty element
            if tag_defs_vec[td_idx].is_ref and is_iri(s_value):
                s_combined.clear()                        # an absolute IRI is the reference itself
            elif tag_defs_vec[td_idx].is_ref and tag_defs_vec[td_idx].needs_enum_lookup:
                py_val = s_value.decode('utf-8')
                enum_def = instance_rdf_map.get(py_val)
                enum_ns = enum_def.get("namespace") if isinstance(enum_def, dict) else None
                if not enum_ns and instance_rdf_map[py_key].get("type") == "Association":   # a schema term: any profile's entry
                    enum_ns = schema_namespaces.get(py_val)
                if not enum_ns:                           # undefined enum value: same switch as undefined classes / keys
                    if not export_undefined:
                        undefined_enums.add(py_val)
                        continue
                    enum_ns = undefined_namespace
                s_combined = enum_ns.encode('utf-8')
            elif tag_defs_vec[td_idx].is_ref:
                s_combined = tag_defs_vec[td_idx].value_prefix
            else:
                s_combined = tag_defs_vec[td_idx].text_prefix
            s_combined.append(s_value)

            if tag_defs_vec[td_idx].unbound >= 0:
                s_tag = f"{_generated_prefix(unbound[tag_defs_vec[td_idx].unbound])}:".encode('utf-8')
                tag_defs_vec[td_idx].tag = s_tag + tag_defs_vec[td_idx].tag
                tag_defs_vec[td_idx].unbound = -1
            attr_node = store.append_child_to(<int>py_store_idx, tag_defs_vec[td_idx].tag.c_str())
            if tag_defs_vec[td_idx].is_ref:
                attr_node.append_attribute(tag_defs_vec[td_idx].attr_name.c_str()).set_value(s_combined.c_str())
            else:
                attr_node.append_child(node_pcdata).set_value(s_combined.c_str())
                if not tag_defs_vec[td_idx].datatype.empty():
                    attr_node.append_attribute(rdf_datatype_attr.c_str()).set_value(tag_defs_vec[td_idx].datatype.c_str())
                if not tag_defs_vec[td_idx].language.empty():
                    attr_node.append_attribute(b"xml:lang").set_value(tag_defs_vec[td_idx].language.c_str())
        elif export_undefined:
            if not py_key and py_id in namespace_maps:    # the default namespace of the source: no XML name
                continue
            s_tag = _undefined_tag(py_key)
            attr_node = store.append_child_to(<int>py_store_idx, s_tag.c_str())
            attr_node.append_child(node_pcdata).set_value(s_value.c_str())
            # key_datatypes / key_languages span all schema profiles: an undefined KEY of this instance can still be annotated
            py_datatype = key_datatypes.get(py_key)
            if py_datatype:
                datatype_bytes = py_datatype.encode('utf-8')
                attr_node.append_attribute(rdf_datatype_attr.c_str()).set_value(<const char*>datatype_bytes)
            py_language = key_languages.get(py_key)
            if py_language:
                language_bytes = py_language.encode('utf-8')
                attr_node.append_attribute(b"xml:lang").set_value(<const char*>language_bytes)
        else:
            continue

        if not is_xml_text(s_value):
            raise ValueError(f"A character XML cannot hold in the VALUE {s_value.decode('utf-8')!r} (ID {py_id!r}, KEY {py_key!r})")

    warn_undefined_enums(file_name, undefined_enums)

    for uri, prefix in generated.items():
        ns_attr_name = f"xmlns:{prefix}".encode('utf-8')
        uri_bytes = uri.encode('utf-8')
        rdf_root.append_attribute(<const char*>ns_attr_name).set_value(<const char*>uri_bytes)

    # Serialize
    cdef string_writer writer
    doc.save(writer, b"  ", format_indent, encoding_utf8)

    return writer.result
