# cython: language_level=3, boundscheck=False, wraparound=False
"""
The compiled reader of Turtle, TriG, N-Triples and N-Quads: serd reads the text, the columns are Arrow arrays.

serd calls on_statement for each statement. That runs without the GIL and without Python objects, so threads read files at the
same time. The columns are plain C memory that pyarrow uses without a copy: this extension does not link to Arrow.

Build: pixi (see pixi.toml) or python setup_cython_parser.py build_ext --inplace
(see setup.py / setup_cython_parser.py for Extension + vendor/serd).

Exposes read_file(...) which returns a pyarrow.RecordBatch, the prefixes, the base and the names of the graphs, and
read_statements(...) with the first two of them.
"""

from cpython.buffer cimport PyBuffer_FillInfo
from libc.stdint cimport int64_t, uint8_t
from libc.stdio cimport snprintf
from libc.stdlib cimport free, realloc
from libc.string cimport memcpy, memset

import re
import uuid

cdef extern from "serd/serd.h" nogil:
    ctypedef enum SerdStatus:
        SERD_SUCCESS
        SERD_FAILURE
        SERD_ERR_INTERNAL
        SERD_ERR_BAD_CURIE
    ctypedef enum SerdSyntax:
        SERD_TURTLE
        SERD_NTRIPLES
        SERD_NQUADS
        SERD_TRIG
    ctypedef enum SerdType:
        SERD_LITERAL
        SERD_URI
        SERD_CURIE
        SERD_BLANK
    ctypedef unsigned int SerdStatementFlags
    ctypedef struct SerdNode:
        const uint8_t* buf
        size_t n_bytes
        SerdType type
    ctypedef struct SerdChunk:
        const uint8_t* buf
        size_t len
    ctypedef struct SerdError:
        pass
    ctypedef struct SerdReader:
        pass
    ctypedef struct SerdEnv:
        pass
    ctypedef SerdStatus (*SerdBaseSink)(void*, const SerdNode*)
    ctypedef SerdStatus (*SerdPrefixSink)(void*, const SerdNode*, const SerdNode*)
    ctypedef SerdStatus (*SerdStatementSink)(void*, SerdStatementFlags, const SerdNode*, const SerdNode*, const SerdNode*,
                                             const SerdNode*, const SerdNode*, const SerdNode*)
    ctypedef size_t (*SerdSource)(void*, size_t, size_t, void*)

    SerdNode serd_node_from_string(SerdType type, const uint8_t* text)
    void serd_node_free(SerdNode* node)
    bint serd_uri_string_has_scheme(const uint8_t* text)
    const uint8_t* serd_strerror(SerdStatus status)

    SerdEnv* serd_env_new(const SerdNode* base)
    void serd_env_free(SerdEnv* env)
    SerdStatus serd_env_set_base_uri(SerdEnv* env, const SerdNode* iri)
    const SerdNode* serd_env_get_base_uri(const SerdEnv* env, void* parsed)
    SerdStatus serd_env_set_prefix(SerdEnv* env, const SerdNode* name, const SerdNode* iri)
    SerdStatus serd_env_expand(const SerdEnv* env, const SerdNode* node, SerdChunk* namespace, SerdChunk* name)
    SerdNode serd_env_expand_node(const SerdEnv* env, const SerdNode* node)
    void serd_env_foreach(const SerdEnv* env, SerdPrefixSink sink, void* handle)

    SerdReader* serd_reader_new(SerdSyntax syntax, void* handle, void (*free_handle)(void*), SerdBaseSink, SerdPrefixSink,
                                SerdStatementSink, void* end_sink)
    void serd_reader_free(SerdReader* reader)
    void serd_reader_set_error_sink(SerdReader* reader, SerdStatus (*sink)(void*, const SerdError*), void* handle)
    void serd_reader_add_blank_prefix(SerdReader* reader, const uint8_t* prefix)
    SerdStatus serd_reader_read_source(SerdReader* reader, SerdSource source, int (*error)(void*), void* stream,
                                       const uint8_t* name, size_t page_size)
    SerdStatus serd_reader_start_source_stream(SerdReader* reader, SerdSource source, int (*error)(void*), void* stream,
                                               const uint8_t* name, size_t page_size)
    SerdStatus serd_reader_read_chunk(SerdReader* reader)
    SerdStatus serd_reader_skip_until_byte(SerdReader* reader, uint8_t byte)
    SerdStatus serd_reader_end_stream(SerdReader* reader)

cdef extern from * nogil:
    """
    #include <stdio.h>
    /* The error of serd as text: line:column: what is wrong. */
    static void describe(char* text, size_t room, const SerdError* error) {
        int used = snprintf(text, room, "%u:%u: ", error->line, error->col);
        vsnprintf(text + used, room - (size_t)used, error->fmt, *error->args);
    }
    """
    void describe(char* text, size_t room, const SerdError* error)


# ── The columns ───────────────────────────────────────────────────────────────

cdef enum:
    ID, KEY, VALUE, DATATYPE, LANGUAGE, GRAPH, COLUMNS
    PAGE = 4096
    ERROR_ROOM = 400
    DEEPEST = 256 * 1024         # bytes of the stack: serd calls itself for each [ and ( inside another

cdef enum:   # rdf_value_kind, in the order of VALUE_KINDS
    IRI, BLANK, LITERAL

VALUE_KINDS = ["iri", "blank", "literal"]
_SYNTAXES = {"turtle": SERD_TURTLE, "trig": SERD_TRIG, "nt": SERD_NTRIPLES, "nq": SERD_NQUADS}


cdef struct Memory:
    char* data
    size_t size, room


cdef struct Column:              # the two buffers of an Arrow large_string array
    Memory texts
    Memory ends


cdef struct Reading:
    SerdEnv* env                 # the base and the prefixes at this point of the file
    const char* content          # what serd did not read yet
    size_t left
    Column[COLUMNS] columns
    Memory kinds
    const char* stack            # where it was when the reading started
    bint has_base                # the file declares one
    bint no_memory
    char[ERROR_ROOM] error


cdef bint append(Memory* memory, const void* data, size_t size) noexcept nogil:
    """False when there is no memory left."""
    cdef size_t room = memory.room
    cdef char* larger
    if memory.size + size >= room:       # also the first time, for no bytes: pyarrow takes no NULL
        room = 2 * (memory.size + size) + PAGE
        larger = <char*>realloc(memory.data, room)
        if larger == NULL:
            return False
        memory.data, memory.room = larger, room
    memcpy(memory.data + memory.size, data, size)
    memory.size += size
    return True


cdef bint end_text(Column* column) noexcept nogil:
    cdef int64_t end = <int64_t>column.texts.size
    return append(&column.ends, &end, sizeof(end))


cdef SerdStatus append_node(Reading* reading, int position, const SerdNode* node) noexcept nogil:
    """The *node* as the next text of a column: an IRI in full, a blank node as ``_:label``, no node as an empty text."""
    cdef Column* column = &reading.columns[position]
    cdef SerdChunk namespace, name
    cdef SerdNode iri
    cdef bint done = True
    if node == NULL or node.buf == NULL:
        pass
    elif node.type == SERD_CURIE:
        if serd_env_expand(reading.env, node, &namespace, &name) != SERD_SUCCESS:
            snprintf(reading.error, ERROR_ROOM, "the prefix of %s is not declared", <const char*>node.buf)
            return SERD_ERR_BAD_CURIE
        done = append(&column.texts, namespace.buf, namespace.len) and append(&column.texts, name.buf, name.len)
    elif node.type == SERD_URI and not serd_uri_string_has_scheme(node.buf):
        iri = serd_env_expand_node(reading.env, node)
        done = append(&column.texts, iri.buf, iri.n_bytes)
        serd_node_free(&iri)
    else:
        done = ((node.type != SERD_BLANK or append(&column.texts, b"_:", 2))
                and append(&column.texts, node.buf, node.n_bytes))
    if done and end_text(column):
        return SERD_SUCCESS
    reading.no_memory = True
    return SERD_ERR_INTERNAL


# ── What serd calls ───────────────────────────────────────────────────────────

cdef size_t next_bytes(void* data, size_t size, size_t count, void* handle) noexcept nogil:
    cdef Reading* reading = <Reading*>handle
    count = min(count, reading.left)
    memcpy(data, reading.content, count)
    reading.content += count
    reading.left -= count
    return count


cdef int no_error(void* handle) noexcept nogil:
    return 0


cdef SerdStatus on_error(void* handle, const SerdError* error) noexcept nogil:
    cdef Reading* reading = <Reading*>handle
    if not reading.error[0]:     # the first one tells where the file is wrong
        describe(reading.error, ERROR_ROOM, error)
    return SERD_SUCCESS


cdef SerdStatus on_base(void* handle, const SerdNode* iri) noexcept nogil:
    (<Reading*>handle).has_base = True
    return serd_env_set_base_uri((<Reading*>handle).env, iri)


cdef SerdStatus on_prefix(void* handle, const SerdNode* name, const SerdNode* iri) noexcept nogil:
    return serd_env_set_prefix((<Reading*>handle).env, name, iri)


cdef SerdStatus on_statement(void* handle, SerdStatementFlags flags, const SerdNode* graph, const SerdNode* id_node,
                             const SerdNode* key, const SerdNode* value, const SerdNode* datatype,
                             const SerdNode* language) noexcept nogil:
    cdef Reading* reading = <Reading*>handle
    cdef const SerdNode* nodes[COLUMNS]
    cdef char kind = LITERAL if value.type == SERD_LITERAL else BLANK if value.type == SERD_BLANK else IRI
    cdef SerdStatus status
    cdef int position
    if reading.stack - &kind > DEEPEST:
        snprintf(reading.error, ERROR_ROOM, "too many brackets inside each other")
        return SERD_ERR_INTERNAL
    if graph != NULL and graph.buf != NULL and not graph.n_bytes and serd_env_get_base_uri(reading.env, NULL).buf == NULL:
        snprintf(reading.error, ERROR_ROOM, "the graph <> has no name: the file declares no base")
        return SERD_ERR_INTERNAL
    nodes[ID], nodes[KEY], nodes[VALUE], nodes[DATATYPE], nodes[LANGUAGE] = id_node, key, value, datatype, language
    nodes[GRAPH] = graph
    for position in range(COLUMNS):
        status = append_node(reading, position, nodes[position])
        if status != SERD_SUCCESS:
            return status
    if append(&reading.kinds, &kind, 1):
        return SERD_SUCCESS
    reading.no_memory = True
    return SERD_ERR_INTERNAL


cdef SerdStatus keep_prefix(void* handle, const SerdNode* name, const SerdNode* iri) noexcept with gil:
    (<list>handle).append((name.buf[:name.n_bytes], iri.buf[:iri.n_bytes]))
    return SERD_SUCCESS


cdef SerdStatus read_nquads(SerdReader* reader, Reading* reading) noexcept nogil:
    """The statements one by one: serd_reader_read_source does not end at text that starts no statement. The content ends
    with a new line."""
    cdef SerdStatus status = serd_reader_start_source_stream(reader, next_bytes, no_error, reading, NULL, PAGE)
    while status == SERD_SUCCESS:
        status = serd_reader_read_chunk(reader)
    if status == SERD_FAILURE and serd_reader_skip_until_byte(reader, b"\n") == SERD_SUCCESS:     # not the end of the file
        snprintf(reading.error, ERROR_ROOM, "no statement starts after statement %zu", reading.kinds.size)
    serd_reader_end_stream(reader)
    return status


# ── Arrow arrays ──────────────────────────────────────────────────────────────

cdef class Taken:
    """Memory taken over from a column, as a Python buffer: freed when the last Arrow array on it is gone."""
    cdef Memory memory

    def __getbuffer__(self, Py_buffer* view, int flags):
        PyBuffer_FillInfo(view, self, self.memory.data, <Py_ssize_t>self.memory.size, 1, flags)

    def __dealloc__(self):
        free(self.memory.data)


cdef object taken(Memory* memory):
    import pyarrow
    cdef Taken owner = Taken()
    owner.memory = memory[0]
    memset(memory, 0, sizeof(Memory))
    return pyarrow.py_buffer(owner)


def read_statements(content, syntax, base, blank_prefix):
    """The triples of a file and its prefixes, see read_file."""
    return read_file(content, syntax, base, blank_prefix)[:2]


def read_file(bytes content, str syntax, str base, str blank_prefix):
    """The statements of a file, its prefixes, its base and its graphs:

    - a pyarrow.RecordBatch with the columns ID, KEY, VALUE, INSTANCE_ID, CONTEXT (``triplets.parser.turtle``)
    - {prefix: namespace}
    - the base that the file declares (its last one), None without one
    - {INSTANCE_ID: name}, for each graph with statements in the order of the file. The name is an IRI in full or
      ``_:label``, None for the default graph. A file without statements has the default graph.

    *syntax*: "turtle", "trig", "nt" or "nq". *base*: the IRI that relative IRIs start from; None: a relative IRI stays as
    written until the file declares a base. *blank_prefix*: put before the label of each blank node (serd names them
    b1, b2, … in every file).

    ValueError when the file is wrong, with line and column for a syntax error."""
    import pyarrow
    import pyarrow.compute

    if (syntax in ("turtle", "trig") and b"_:B" in content       # first what is fast on a large file
            and re.search(rb"_:B\d", content) and re.search(rb"_:b\d", content)):
        raise ValueError("blank nodes named as _:b1 and as _:B1 in one file: serd would make them one")
    if syntax == "nq" and not content.endswith(b"\n"):
        content += b"\n"

    cdef bytes base_text = (base or "").encode(), prefix_text = blank_prefix.encode()
    cdef SerdSyntax serd_syntax = _SYNTAXES[syntax]
    cdef SerdNode base_node = serd_node_from_string(SERD_URI, base_text)
    cdef const SerdNode* declared_base
    cdef SerdReader* reader = NULL
    cdef SerdStatus status
    cdef Reading reading
    cdef int position
    memset(&reading, 0, sizeof(Reading))
    reading.content, reading.left, reading.stack = content, len(content), <const char*>&reading
    prefixes = []
    try:
        reading.env = serd_env_new(&base_node) if base_text else serd_env_new(NULL)
        reader = serd_reader_new(serd_syntax, &reading, NULL, on_base, on_prefix, on_statement, NULL)
        serd_reader_add_blank_prefix(reader, prefix_text)
        serd_reader_set_error_sink(reader, on_error, &reading)
        with nogil:
            reading.no_memory = not append(&reading.kinds, b"", 0)
            for position in range(COLUMNS):   # an Arrow array starts with the offset 0
                reading.no_memory |= not (append(&reading.columns[position].texts, b"", 0) and end_text(&reading.columns[position]))
            if serd_syntax == SERD_NQUADS:
                status = read_nquads(reader, &reading)
            else:
                status = serd_reader_read_source(reader, next_bytes, no_error, &reading, NULL, PAGE)
        if reading.no_memory:
            raise MemoryError("Not enough memory to read the statements")
        if status > SERD_FAILURE or reading.error[0]:
            reason = <bytes>reading.error if reading.error[0] else <bytes><const char*>serd_strerror(status)
            raise ValueError(reason.decode(errors="replace").strip())
        serd_env_foreach(reading.env, keep_prefix, <void*>prefixes)
        prefixes = {name.decode(): iri.decode() for name, iri in prefixes}
        declared_base = serd_env_get_base_uri(reading.env, NULL)
        base = declared_base.buf[:declared_base.n_bytes].decode() if reading.has_base else None

        rows = reading.kinds.size
        texts = []
        for position in range(COLUMNS):
            texts.append(pyarrow.LargeStringArray.from_buffers(rows, taken(&reading.columns[position].ends),
                                                               taken(&reading.columns[position].texts)))
        kinds = pyarrow.Array.from_buffers(pyarrow.int8(), rows, [None, taken(&reading.kinds)])
    finally:
        serd_reader_free(reader)
        serd_env_free(reading.env)
        for position in range(COLUMNS):
            free(reading.columns[position].texts.data)
            free(reading.columns[position].ends.data)
        free(reading.kinds.data)

    stated = lambda column: pyarrow.compute.if_else(pyarrow.compute.equal(column, ""), None, column).dictionary_encode()  # noqa: E731
    context = pyarrow.StructArray.from_arrays(
        [pyarrow.DictionaryArray.from_arrays(kinds, VALUE_KINDS), stated(texts[DATATYPE]), stated(texts[LANGUAGE])],
        names=["rdf_value_kind", "rdf_datatype", "rdf_language"])
    graphs = texts[GRAPH].dictionary_encode()     # "" is the default graph
    names = {str(uuid.uuid4()): name or None for name in graphs.dictionary.to_pylist() or [""]}
    instance = pyarrow.DictionaryArray.from_arrays(graphs.indices, [*names])
    batch = pyarrow.RecordBatch.from_arrays([texts[ID], texts[KEY].dictionary_encode(), texts[VALUE], instance, context],
                                            names=["ID", "KEY", "VALUE", "INSTANCE_ID", "CONTEXT"])
    batch.validate(full=True)                     # serd does not check all of UTF-8
    return batch, prefixes, base, names
