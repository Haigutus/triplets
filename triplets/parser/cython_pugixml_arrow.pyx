# distutils: language = c++
# cython: language_level=3, boundscheck=False, wraparound=False
"""
The compiled CIM RDF/XML parser: pugixml reads the file, Arrow builders make the columns.

The loop over the rows calls the Arrow C++ builders directly (StringColBuilder for ID and VALUE,
KeyDictBuilder for KEY), without Python objects. Keep it that way: it runs once per row.

Build: pixi (see pixi.toml) or python setup_cython_parser.py build_ext --inplace
(see setup.py / setup_cython_parser.py for Extension + vendor/pugixml).

Exposes load_rdf_to_dataframe(...) which returns a pyarrow.RecordBatch.
"""

from libcpp.string cimport string
from libcpp.string_view cimport string_view
from libcpp.memory cimport shared_ptr, make_shared
from libcpp.vector cimport vector
from libcpp cimport bool
from libc.string cimport strrchr, strlen, strcmp, strncmp, strstr, memcmp
from libc.stdint cimport int64_t

# Arrow C++ types from pyarrow's Cython API
from pyarrow.includes.common cimport CStatus
from pyarrow.includes.libarrow cimport (
    CArray,
    CRecordBatch,
    CSchema,
    CField,
    CDataType,
    CMemoryPool,
    c_default_memory_pool,
)
from pyarrow.lib cimport pyarrow_wrap_batch, pyarrow_wrap_array

from cpython.buffer cimport PyObject_GetBuffer, PyBuffer_Release, PyBUF_SIMPLE

import logging
import mmap
import os
import time

from .._header import GRAPH_KEYS
from .._timing import log_duration
from .utils import base_name

logger = logging.getLogger(__name__)

cdef extern from "arrow/type.h" namespace "arrow":
    shared_ptr[CDataType] utf8()
    shared_ptr[CDataType] int32()

# --- Arrow column builders ---
# The wrapper classes are in an inline C++ block, so the Cython code does not name the
# Arrow builder classes or their headers.
#
# KeyDictBuilder forwards to arrow::StringDictionary32Builder, which looks up the string in
# the dictionary and appends its int32 index. So KEY is dictionary-encoded while the rows
# are read, and no pa.compute.dictionary_encode is needed after it.
cdef extern from *:
    """
    #include <stdexcept>
    #include <string_view>

    #include "arrow/array/builder_dict.h"
    #include "arrow/array/builder_binary.h"   // StringBuilder / LargeStringBuilder / StringViewBuilder
    #include "arrow/util/config.h"            // ARROW_VERSION_MAJOR

    // arrow::StringViewBuilder exists since Arrow C++ 16.
    #define TRIPLETS_HAS_STRING_VIEW (ARROW_VERSION_MAJOR >= 16)

    // Dictionary builder of the KEY column.
    class KeyDictBuilder {
    public:
        explicit KeyDictBuilder(arrow::MemoryPool* pool) : inner_(pool) {}
        arrow::Status Append(const char* value, int length) {
            return inner_.Append(value, length);
        }
        arrow::Status Finish(std::shared_ptr<arrow::Array>* out) {
            return inner_.Finish(out);
        }
    private:
        arrow::StringDictionary32Builder inner_;
    };

    // One string column builder with a runtime-selected Arrow layout:
    //   0 = utf8 (32-bit offsets), 1 = large_utf8 (64-bit), 2 = string_view.
    // The layout is the same for the whole parse, so the branch in Append costs nothing.
    class StringColBuilder {
    public:
        StringColBuilder(arrow::MemoryPool* pool, int layout)
            : layout_(layout), utf8_(pool), large_(pool)
    #if TRIPLETS_HAS_STRING_VIEW
            , view_(pool)
    #endif
        {
    #if !TRIPLETS_HAS_STRING_VIEW
            if (layout_ == 2) {
                throw std::runtime_error(
                    "string_type=\"string_view\" needs the extension built against Arrow >= 16");
            }
    #endif
        }
        arrow::Status Append(const char* s, int len) {
            if (layout_ == 0) return utf8_.Append(s, len);
            if (layout_ == 1) return large_.Append(s, (int64_t)len);
    #if TRIPLETS_HAS_STRING_VIEW
            return view_.Append(std::string_view(s, (size_t)len));
    #else
            return arrow::Status::NotImplemented("string_view");
    #endif
        }
        arrow::Status Finish(std::shared_ptr<arrow::Array>* out) {
            if (layout_ == 0) return utf8_.Finish(out);
            if (layout_ == 1) return large_.Finish(out);
    #if TRIPLETS_HAS_STRING_VIEW
            return view_.Finish(out);
    #else
            return arrow::Status::NotImplemented("string_view");
    #endif
        }
    private:
        int layout_;
        arrow::StringBuilder utf8_;
        arrow::LargeStringBuilder large_;
    #if TRIPLETS_HAS_STRING_VIEW
        arrow::StringViewBuilder view_;
    #endif
    };

    // ------------------------------------------------------------------
    // Append helpers: Append(builder, some_string) or Append(builder, b"Literal")
    // without a length. The loop over the rows passes the length where it has it
    // already.
    // ------------------------------------------------------------------

    // std::string version - length comes from the string itself
    inline arrow::Status Append(StringColBuilder* b, const std::string& s) {
        return b->Append(s.c_str(), (int)s.size());
    }
    inline arrow::Status Append(KeyDictBuilder* b, const std::string& s) {
        return b->Append(s.c_str(), (int)s.size());
    }

    // const char* version - for C string literals (b"Type" etc.).
    inline arrow::Status Append(StringColBuilder* b, const char* s) {
        return b->Append(s, (int)strlen(s));
    }
    inline arrow::Status Append(KeyDictBuilder* b, const char* s) {
        return b->Append(s, (int)strlen(s));
    }

    // Explicit length version - when we already know the length
    // (dynamic names from XML, Python bytes objects, etc.)
    inline arrow::Status Append(StringColBuilder* b, const char* s, int len) {
        return b->Append(s, len);
    }
    inline arrow::Status Append(KeyDictBuilder* b, const char* s, int len) {
        return b->Append(s, len);
    }

    // Convenience for Python bytes objects (used for file_name_bytes etc.)
    // This is only for the few non-hot-path appends.
    inline arrow::Status Append(StringColBuilder* b, PyObject* pybytes) {
        if (PyBytes_Check(pybytes)) {
            return b->Append(PyBytes_AS_STRING(pybytes), (int)PyBytes_GET_SIZE(pybytes));
        }
        return arrow::Status::Invalid("Append expected bytes");
    }
    """
    cdef cppclass KeyDictBuilder:
        KeyDictBuilder(CMemoryPool* pool) except +
        CStatus Append(const char* value, int length)
        CStatus Finish(shared_ptr[CArray]* out)

    cdef cppclass StringColBuilder:
        StringColBuilder(CMemoryPool* pool, int layout) except +
        CStatus Append(const char* value, int length)
        CStatus Finish(shared_ptr[CArray]* out)

    # Overloads of the Append helpers defined above.
    CStatus Append(StringColBuilder* b, const string& s)
    CStatus Append(KeyDictBuilder* b, const string& s)

    CStatus Append(StringColBuilder* b, const char* s)
    CStatus Append(KeyDictBuilder* b, const char* s)

    CStatus Append(StringColBuilder* b, const char* s, int len)
    CStatus Append(KeyDictBuilder* b, const char* s, int len)

    # Overload for Python bytes (so we can write Append(val_b, file_name_bytes) directly)
    CStatus Append(StringColBuilder* b, object pybytes)

# pugixml C++ types (compiled from source via setup_cython_parser.py)
cdef extern from "pugixml.hpp" namespace "pugi":
    const unsigned int parse_minimal
    const unsigned int parse_embed_pcdata
    const unsigned int parse_escapes
    const unsigned int parse_ws_pcdata_single
    const unsigned int parse_eol
    const unsigned int parse_cdata
    const unsigned int parse_doctype

    cdef cppclass xml_parse_result:
        bool operator bool() const

    cdef cppclass xml_attribute:
        xml_attribute() except +
        const char* name() const
        const char* value() const
        xml_attribute next_attribute() const
        bool empty() const

    cdef cppclass xml_node:
        xml_node() except +
        const char* name() const
        const char* child_value() const
        const char* value() const
        xml_node first_child() const
        xml_node next_sibling() const
        xml_node parent() const
        xml_attribute first_attribute() const
        xml_attribute attribute(const char* name) const
        bool empty() const

    cdef cppclass xml_document:
        xml_document() except +
        xml_parse_result load_file(const char* path, unsigned int options)
        xml_parse_result load_buffer(const void* contents, size_t size, unsigned int options)
        xml_node first_child() const
        xml_node document_element() const


# ── C++ helpers for string processing (all happen without Python objects) ─────
cdef extern from *:
    """
    #include <cstring>
    #include <string>
    #include <string_view>
    #include "pugixml.hpp"

    // The text of an element up to its first child element (lxml's .text): the value pugixml holds,
    // or — a comment or a CDATA section splits the text — its pieces joined in *joined*.
    static inline const char* element_text(const pugi::xml_node& element, std::string& joined) {
        pugi::xml_node piece = element.first_child();
        if (piece.empty()) return element.child_value();
        joined = element.value();
        for (; piece.type() == pugi::node_pcdata || piece.type() == pugi::node_cdata; piece = piece.next_sibling())
            joined += piece.value();
        return joined.c_str();
    }

    // *node*, or its next sibling that is an element (text and CDATA between elements is no object or property)
    static inline pugi::xml_node to_element(pugi::xml_node node) {
        while (!node.empty() && node.type() != pugi::node_element) node = node.next_sibling();
        return node;
    }

    // Clean CIM ID prefixes: "urn:uuid:", "#_", "#", "_" — exactly one, longest first; a lone "#" stays.
    // Native mirror of triplets.iri.local_id (parity: tests/test_iri.py).
    // Pure string_view — zero-copy slice into the original pugixml buffer.
    static inline std::string_view clean_id(std::string_view sv) {
        using namespace std::string_view_literals;
        constexpr auto urn_uuid   = "urn:uuid:"sv;
        constexpr auto hash_under = "#_"sv;
        constexpr auto hash       = "#"sv;
        constexpr auto underscore = "_"sv;
        if (sv.starts_with(urn_uuid))        sv.remove_prefix(urn_uuid.size());
        else if (sv.starts_with(hash_under)) sv.remove_prefix(hash_under.size());
        else if (sv.starts_with(hash)) {     if (sv.size() > hash.size()) sv.remove_prefix(hash.size()); }
        else if (sv.starts_with(underscore)) sv.remove_prefix(underscore.size());
        return sv;
    }

    // Clean a reference value (for rdf:resource etc).
    // Strips CIM ID prefixes; an http IRI with '#' keeps its local name (after the last '#' or '/').
    // Native mirror of triplets.iri.local_value (parity: tests/test_iri.py).
    // Returns a (possibly shortened) view into the original buffer.
    static inline std::string_view clean_ref_value(std::string_view sv) {
        using namespace std::string_view_literals;
        constexpr auto http_prefix = "http"sv;
        std::string_view v = clean_id(sv);
        if (v.starts_with(http_prefix)) {
            size_t pos = v.rfind('#');
            if (pos != std::string_view::npos) {
                std::string_view name = v.substr(pos + 1);
                size_t slash = name.rfind('/');
                if (slash != std::string_view::npos) name = name.substr(slash + 1);
                if (!name.empty()) v = name;   // a namespace IRI ("...#") has no name: keep it whole
            }
        }
        return v;
    }

    // Whether a property holds a graph: its KEY is in *graph_keys* and its text is blank. Most texts are not, so the
    // KEYs are compared for few properties only.
    static inline bool holds_graph(const char* key, const char* text, const std::vector<std::string>& graph_keys) {
        while (*text == ' ' || *text == '\\t' || *text == '\\r' || *text == '\\n') ++text;
        if (*text) return false;
        for (const std::string& graph_key : graph_keys) if (graph_key == key) return true;
        return false;
    }

    // The names of the RDF attributes, with the prefix the document binds to the RDF namespace
    // (pugixml does not resolve namespaces).
    struct RdfNames {
        std::string id, about, node_id, resource;
        explicit RdfNames(const std::string& prefix)
            : id(prefix + ":ID"), about(prefix + ":about"), node_id(prefix + ":nodeID"),
              resource(prefix + ":resource") {}
    };

    // The clean ID of an RDF object: rdf:ID > rdf:about > rdf:nodeID, empty when there is none.
    static inline std::string_view object_id(const pugi::xml_node& rdf_object, const RdfNames& rdf) {
        const char* id = rdf_object.attribute(rdf.id.c_str()).value();
        if (!*id) id = rdf_object.attribute(rdf.about.c_str()).value();
        if (!*id) id = rdf_object.attribute(rdf.node_id.c_str()).value();
        return clean_id(id);
    }

    // QName local name ("prefix:local" → "local"): the native counterpart of the triplets.iri.split_iri local name (parity: tests/test_iri.py).
    static inline const char* local_name(const char* name) {
        const char* colon = strrchr(name, ':');
        return colon ? colon + 1 : name;
    }
    """
    cdef cppclass RdfNames:
        RdfNames(const string& prefix) except +
        string node_id
        string resource
    string_view object_id(const xml_node& rdf_object, const RdfNames& rdf) noexcept
    string_view clean_ref_value(string_view sv) noexcept
    const char* local_name(const char* name) noexcept
    bint holds_graph(const char* key, const char* text, const vector[string]& graph_keys) noexcept
    const char* element_text(const xml_node& element, string& joined) noexcept
    xml_node to_element(xml_node node) noexcept


# parse_escapes: decode &gt; &amp; &#xNN; entities — parity with the lxml engines
# parse_eol: CRLF / CR in text → LF, the XML end-of-line rule the lxml engines follow
# parse_ws_pcdata_single: whitespace-only text that is an element's only content is kept
# (a literal, as in the lxml engines); whitespace between child elements is still dropped
cdef unsigned int PARSE_FLAGS = parse_minimal | parse_embed_pcdata | parse_escapes | parse_eol | parse_cdata | parse_doctype | parse_ws_pcdata_single


cdef int64_t append_rdf_objects(xml_node parent, const RdfNames& rdf, StringColBuilder* id_b, KeyDictBuilder* key_b,
                                StringColBuilder* val_b, const vector[string]& graph_keys, vector[xml_node]* graphs):
    """Append the rows of the RDF objects in *parent*, the root or the property of a named graph; returns how many.

    The hot loop, every row is processed here: no Python objects, no std::string for KEY
    (KeyDictBuilder), no INSTANCE_ID. The rules are those of ``parser.utils.iter_rdf_rows``. A property that
    holds a named graph (*graph_keys*) gives no row, it is added to *graphs* (inside a named graph *graph_keys*
    is empty: an attribute like any other)."""
    cdef xml_node rdf_object, element
    cdef const char* tag_name
    cdef const char* key
    cdef const char* ref_val
    cdef const char* text
    cdef string_view obj_id, val_str     # string_view into the XML buffer (zero-copy after clean)
    cdef string joined
    cdef int64_t nrows = 0

    rdf_object = to_element(parent.first_child())
    while not rdf_object.empty():

        # Class: its ID and Type
        obj_id = object_id(rdf_object, rdf)
        tag_name = local_name(rdf_object.name())
        Append(id_b, obj_id.data(), <int>obj_id.size())
        Append(key_b, b"Type")
        Append(val_b, tag_name)
        nrows += 1

        # Attributes of the class
        element = to_element(rdf_object.first_child())
        while not element.empty():
            ref_val = element.attribute(rdf.resource.c_str()).value()
            if ref_val[0] == 0:
                ref_val = element.attribute(rdf.node_id.c_str()).value()

            key = local_name(element.name())
            if ref_val[0] != 0:                          # association or enumeration
                val_str = clean_ref_value(string_view(ref_val, strlen(ref_val)))
                Append(id_b, obj_id.data(), <int>obj_id.size())
                Append(key_b, key)
                Append(val_b, val_str.data(), <int>val_str.size())
                nrows += 1
            else:
                text = element_text(element, joined)
                if holds_graph(key, text, graph_keys):   # named graph
                    graphs.push_back(element)
                else:                                    # literal
                    Append(id_b, obj_id.data(), <int>obj_id.size())
                    Append(key_b, key)
                    Append(val_b, text)
                    nrows += 1

            element = to_element(element.next_sibling())

        rdf_object = to_element(rdf_object.next_sibling())
    return nrows


_STRING_TYPE_LAYOUTS = {"utf8": 0, "large_utf8": 1, "string_view": 2}


def load_rdf_to_dataframe(path_or_fileobject, string_type="utf8", graph_keys=GRAPH_KEYS):
    """Parse RDF XML and return a PyArrow RecordBatch directly.

    The entire pipeline — XML parse, element iteration, Arrow building —
    happens in C++ via Cython. Returns a PyArrow RecordBatch (zero-copy).

    string_type selects the Arrow layout of the ID and VALUE columns:
    "utf8" (32-bit offsets, the default), "large_utf8" (64-bit) or
    "string_view" (polars' and duckdb's native layout — adopted zero-copy).
    KEY and INSTANCE_ID are always dictionary-encoded here (triplets.parser.parse decodes
    a column that is not in categorical_columns).

    A path is memory-mapped, not read into Python bytes; pugixml makes its own copy. A file
    object is read as a whole.
    """
    layout_py = _STRING_TYPE_LAYOUTS.get(string_type)
    if layout_py is None:
        raise ValueError(f"Unknown string_type: {string_type!r}. "
                         f"Known: {', '.join(_STRING_TYPE_LAYOUTS)}")
    cdef int layout = layout_py

    import uuid as uuid_mod

    if hasattr(path_or_fileobject, "__fspath__"):
        import os
        path_or_fileobject = os.fspath(path_or_fileobject)  # pathlib.Path → mmap fast path

    cdef str file_name
    if isinstance(path_or_fileobject, str):
        file_name = path_or_fileobject
    else:
        file_name = getattr(path_or_fileobject, 'name', '<file-like>')

    start_time = time.perf_counter()

    # The IDs of the two metadata objects of the file
    cdef string meta_id = str(uuid_mod.uuid4()).encode('utf-8')
    cdef string nsmap_id = str(uuid_mod.uuid4()).encode('utf-8')
    cdef bytes file_name_bytes = file_name.encode('utf-8')
    # nfo:fileName: the label without directories (base_name, as the python engines);
    # none for a source without a name (not the '<file-like>' label placeholder)
    base = base_name(path_or_fileobject if isinstance(path_or_fileobject, str)
                     else str(getattr(path_or_fileobject, 'name', '')))
    cdef bytes base_name_bytes = base.encode('utf-8') if base else None
    # the zip this file came from (iter_all_xml sets .container on zip members)
    container = getattr(path_or_fileobject, 'container', None)
    cdef bytes container_bytes = None if container is None else container.encode('utf-8')

    # Parse XML with pugixml
    cdef xml_document doc
    cdef xml_parse_result result
    cdef bytes content_bytes
    cdef const char* buf
    cdef size_t buf_len
    cdef const unsigned char[::1] _mm_view
    _mmap_keepalive = None   # keep mmap and file open while we parse + build

    if isinstance(path_or_fileobject, str):
        # a local file: memory-mapped
        try:
            f = open(path_or_fileobject, "rb")
            mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
            _mmap_keepalive = (f, mm)
            _mm_view = mm
            buf = <const char*>&_mm_view[0]
            buf_len = len(_mm_view)
            result = doc.load_buffer(buf, buf_len, PARSE_FLAGS)
        except Exception:
            # fallback
            if _mmap_keepalive is not None:
                try:
                    ff, mmm = _mmap_keepalive
                    mmm.close()
                    ff.close()
                except Exception:
                    pass
            _mmap_keepalive = None
            # fall back to read
            with open(path_or_fileobject, "rb") as ff:
                content_bytes = ff.read()
            buf = content_bytes
            buf_len = len(content_bytes)
            result = doc.load_buffer(buf, buf_len, PARSE_FLAGS)
    else:
        # file-like: read into memory
        path_or_fileobject.seek(0)
        content = path_or_fileobject.read()
        if isinstance(content, str):
            content_bytes = content.encode('utf-8')
        else:
            content_bytes = content
        buf = content_bytes
        buf_len = len(content_bytes)
        result = doc.load_buffer(buf, buf_len, PARSE_FLAGS)

    if not <bool>result:
        raise ValueError(f"Failed to parse XML: {file_name}")

    start_time = log_duration(logger, f"[{file_name}] XML parse", start_time)

    # pugixml does not expand entities a DTD declares: the lxml engine reads such a file
    if strstr(doc.first_child().value(), b"<!ENTITY") != NULL:
        import pyarrow as pa
        from .python_lxml_arrow import load_rdf_to_dataframe as load_with_lxml
        text, names = pa.type_for_alias(string_type), pa.dictionary(pa.int32(), pa.string())
        return load_with_lxml(path_or_fileobject, graph_keys=graph_keys).cast(pa.schema(
            [("ID", text), ("KEY", names), ("VALUE", text), ("INSTANCE_ID", names)]))
    cdef xml_node root = doc.document_element()

    # ------------------------------------------------------------------
    # Arrow column builders (allocated on the C++ heap for the hot path)
    # ------------------------------------------------------------------
    # ID    : high cardinality (mostly unique) → StringColBuilder (layout-selected)
    # KEY   : very low cardinality (~hundreds of property names + "Type")
    #         → KeyDictBuilder (our wrapper around StringDictionary32Builder)
    #         builds a DictionaryArray *during* the loop. No post-processing.
    # VALUE : mixed cardinality → StringColBuilder (layout-selected)
    # INSTANCE_ID : one value per graph (a file without named graphs is one graph) → built after the loop.
    cdef CMemoryPool* pool = c_default_memory_pool()
    cdef StringColBuilder* id_b = new StringColBuilder(pool, layout)
    cdef KeyDictBuilder* key_b = new KeyDictBuilder(pool)
    cdef StringColBuilder* val_b = new StringColBuilder(pool, layout)

    # Namespace attribute prefixes (lengths derived from definitions, not hardcoded)
    cdef const char* XMLNS_COLON = b"xmlns:"
    cdef size_t XMLNS_COLON_LEN = strlen(XMLNS_COLON)
    cdef const char* XMLNS = b"xmlns"
    cdef size_t XMLNS_LEN = strlen(XMLNS)
    cdef const char* XML_BASE = b"xml:base"
    cdef size_t XML_BASE_LEN = strlen(XML_BASE)

    # Cython requires all C/C++ declarations before the try: block
    cdef xml_attribute attr
    cdef const char* aname
    cdef const char* aval
    # rdf:ID / rdf:about / ... are found by the prefix the document binds to the RDF
    # namespace (pugixml does not resolve namespaces) — "rdf" unless the root says otherwise
    cdef const char* RDF_NS_URI = b"http://www.w3.org/1999/02/22-rdf-syntax-ns#"
    cdef string rdf_prefix = b"rdf"
    cdef RdfNames* rdf = NULL
    cdef xml_node element
    cdef vector[string] graph_names = [KEY.encode('utf-8') for KEY in graph_keys]
    cdef vector[string] no_graphs
    cdef vector[xml_node] graphs         # the property of each named graph
    cdef string_view obj_id
    cdef list graph_rows = []            # the number of rows of each named graph
    cdef shared_ptr[CArray] id_arr, key_arr, val_arr
    cdef int64_t nrows
    cdef vector[shared_ptr[CField]] fields
    cdef shared_ptr[CSchema] schema
    cdef vector[shared_ptr[CArray]] columns
    cdef shared_ptr[CRecordBatch] batch

    try:
        # ── Metadata rows (only a handful per file, not performance critical) ──
        # Distribution header
        Append(id_b, meta_id)
        Append(key_b, b"Type")
        Append(val_b, b"Distribution")

        Append(id_b, meta_id)
        Append(key_b, b"label")
        Append(val_b, file_name_bytes)

        if base_name_bytes is not None:
            Append(id_b, meta_id)
            Append(key_b, b"fileName")
            Append(val_b, base_name_bytes)

        if container_bytes is not None:
            Append(id_b, meta_id)
            Append(key_b, b"belongsToContainer")
            Append(val_b, container_bytes)

        # NamespaceMap header
        Append(id_b, nsmap_id)
        Append(key_b, b"Type")
        Append(val_b, b"NamespaceMap")

        # ── Namespace declarations from root attributes ──────────────────
        attr = root.first_attribute()
        while not attr.empty():
            aname = attr.name()
            if memcmp(aname, XMLNS_COLON, XMLNS_COLON_LEN) == 0:
                Append(id_b, nsmap_id)
                aval = aname + XMLNS_COLON_LEN
                Append(key_b, aval)
                if strcmp(attr.value(), RDF_NS_URI) == 0:
                    rdf_prefix = aval
                aval = attr.value()
                Append(val_b, aval)
            elif memcmp(aname, XMLNS, XMLNS_LEN) == 0 and aname[XMLNS_LEN] == 0:
                Append(id_b, nsmap_id)
                Append(key_b, b"")
                aval = attr.value()
                Append(val_b, aval)
            elif memcmp(aname, XML_BASE, XML_BASE_LEN) == 0:
                # a declared absolute xml:base only — never the file location
                # (mirror of triplets.iri.is_absolute: http(s):// / urn: / any "://")
                aval = attr.value()
                if strstr(aval, b"://") != NULL or strncmp(aval, b"urn:", 4) == 0:
                    Append(id_b, nsmap_id)
                    Append(key_b, b"xml_base")
                    Append(val_b, aval)
            attr = attr.next_attribute()

        # ── RDF objects of the file, then of each named graph ─────────────
        rdf = new RdfNames(rdf_prefix)
        append_rdf_objects(root, rdf[0], id_b, key_b, val_b, graph_names, &graphs)
        for element in graphs:
            obj_id = object_id(element.parent(), rdf[0])
            Append(id_b, obj_id.data(), <int>obj_id.size())
            Append(key_b, local_name(element.name()))
            Append(val_b, b"")
            graph_rows.append(1 + append_rdf_objects(element, rdf[0], id_b, key_b, val_b, no_graphs, NULL))

        start_time = log_duration(logger, f"[{file_name}] Extraction", start_time)

        # ── Build Arrow RecordBatch ──────────────────────────────────────
        id_b.Finish(&id_arr)
        key_b.Finish(&key_arr)      # already dictionary-encoded via KeyDictBuilder (int32 indices)
        val_b.Finish(&val_arr)

        nrows = id_arr.get().length()

        # Wrap the three C++-built arrays (ID, KEY dict, VALUE) into pyarrow objects.
        # We use the low-level pyarrow_wrap_array so we stay zero-copy from the
        # StringColBuilder / KeyDictBuilder data.
        id_col = pyarrow_wrap_array(id_arr)
        key_col = pyarrow_wrap_array(key_arr)
        val_col = pyarrow_wrap_array(val_arr)

        import pyarrow as pa
        batch_py = pa.RecordBatch.from_arrays([id_col, key_col, val_col], names=["ID", "KEY", "VALUE"])

        # Each named graph: the rows of the file, then its own
        if graph_rows:
            start = nrows - sum(graph_rows)
            file_rows, own = batch_py.slice(0, start), []
            for length in graph_rows:
                own.append(batch_py.slice(start, length))
                start += length
            batch_py = pa.concat_batches([part for rows in own for part in (file_rows, rows)])
            graph_rows = [file_rows.num_rows + length for length in graph_rows]

        # INSTANCE_ID is one value for every row of a graph: a DictionaryArray with the UUID
        # string of each graph, and its index repeated for the rows.
        instance_ids = pa.array([str(uuid_mod.uuid4()) for _ in graph_rows or [nrows]])
        indices = pa.concat_arrays([pa.repeat(pa.scalar(graph, type=pa.int32()), length)
                                    for graph, length in enumerate(graph_rows or [nrows])])
        batch_py = batch_py.append_column("INSTANCE_ID", pa.DictionaryArray.from_arrays(indices, instance_ids))

        log_duration(logger, f"[{file_name}] Arrow finalize", start_time)
        return batch_py

    finally:
        del id_b
        del key_b
        del val_b
        del rdf

        # Always release the mmap and the file, also after an exception.
        if _mmap_keepalive is not None:
            f, mm = _mmap_keepalive
            try:
                mm.close()
            except Exception:
                pass
            try:
                f.close()
            except Exception:
                pass



