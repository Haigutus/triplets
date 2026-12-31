"""Content-based identity for engine state caches.

Every SPARQL/SHACL engine keeps built state (qlever on-disk indexes, rdflib
in-memory datasets) keyed by exactly what it loaded: a content_hash over all
four triplet columns (nothing ignored — the key must match the loaded
content, or queries against ignored triples would answer from another
dataset's state), mixed with the export schema and an engine/format-version
salt. This module is engine-neutral so no engine imports another's package.

``data_unchanged=True`` lets the caller assert the data object has not been
mutated since it was last hashed, nor the rdf_map dict last passed with it:
the stored digest for that exact object is reused, without a new
content_hash of the whole data, and the stored schema digest is
reused when ``rdf_map`` is that same dict object (a path is read on every call). Digests are remembered per object
identity with a weakref eviction callback: when the object is
garbage-collected its entry (rdf_map reference included) vanishes, so a new
object reusing the same id() can never inherit a stale digest.
"""
import os
import json
import hashlib
import weakref

_HASHES = {}   # id(obj) → (weakref.ref with evict callback, content_hash digest[, rdf_map, the digest of its JSON])


def content_key(data, rdf_map, salt, data_unchanged=False):
    """Digest identifying exactly what an engine loads from (data, rdf_map)."""
    content = _content_hash(data, data_unchanged)
    if isinstance(rdf_map, (str, os.PathLike)):
        with open(rdf_map, "rb") as file:
            schema = hashlib.sha256(file.read()).digest()
    else:
        entry = _HASHES[id(data)]   # (re)set by _content_hash; a fresh entry has no schema yet
        if data_unchanged and len(entry) == 4 and entry[2] is rdf_map:
            schema = entry[3]
        else:
            schema = hashlib.sha256(json.dumps(rdf_map, sort_keys=True, default=str).encode()).digest() if rdf_map else b""
            _HASHES[id(data)] = (*entry[:2], rdf_map, schema)
    return hashlib.sha256(salt + content.encode() + schema).hexdigest()[:24]


def _content_hash(data, data_unchanged):
    entry = _HASHES.get(id(data))
    if data_unchanged and entry is not None and entry[0]() is data:
        return entry[1]
    digest = data.content_hash(ignore_types=(), columns=("ID", "KEY", "VALUE", "INSTANCE_ID"))
    oid = id(data)
    _HASHES[oid] = (weakref.ref(data, lambda _: _HASHES.pop(oid, None)), digest)
    return digest
