"""The files of the exporters: in memory, as ZIP archives, on disk.

An exporter makes ``(INSTANCE_ID, file)`` pairs, the ID None for a file of the whole
dataset; a file is a ``BytesIO`` with ``.name``.
"""
import logging
import os
import zipfile

from io import BytesIO

from .._header import named_instances

logger = logging.getLogger(__name__)


def memory_file(name, content=b""):
    """``BytesIO`` of *content* with ``.name`` = *name*."""
    file_object = BytesIO(content)
    file_object.name = name
    return file_object


def zip_file(name, files):
    """The *files* (``(INSTANCE_ID, file)`` pairs) as one ZIP archive *name*, in memory."""
    _warn_shared_names(files)
    archive = memory_file(name)
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zip_archive:
        for _, file_object in files:
            zip_archive.writestr(file_object.name, file_object.getvalue())
    archive.seek(0)
    return archive


def save_file(file_object, path):
    """Write *file_object* to *path*; missing directories are created."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(file_object.getbuffer())
    logger.info("Saved %s", path)


def export_files(files, path=None, export_to_memory=False):
    """What an exporter returns for its *files* (``(INSTANCE_ID, file)`` pairs): the files, or
    their names after writing each to *path* (None: the current directory) / its name."""
    if export_to_memory:
        return [file_object for _, file_object in files]
    _warn_shared_names(files)
    for _, file_object in files:
        save_file(file_object, os.path.join(path or "", file_object.name))
    return [file_object.name for _, file_object in files]


def export_csv_files(data, tableviews, to_csv, path, export_to_memory, single_file, base_filename):
    """What a CSV exporter returns: one file per type, of each instance or, with *single_file*, of the whole
    *data*. *tableviews*: frame → {type: table}, *to_csv*: table → text."""
    sources = ([(None, "export" if base_filename is None else base_filename, data)] if single_file
               else ((instance_id, os.path.splitext(name)[0], frame) for instance_id, name, frame in named_instances(data)))
    files = [(instance_id, memory_file(f"{base_name}_{class_type}.csv", to_csv(tableview).encode("utf-8")))
             for instance_id, base_name, frame in sources
             for class_type, tableview in tableviews(frame).items()]
    return export_files(files, path, export_to_memory)


def _warn_shared_names(files):
    """One warning per group of instances that share file names: on disk the last one overwrites
    the others, in a ZIP archive a reader finds only the last entry of a name."""
    instances, shared = {}, {}
    for instance_id, file_object in files:
        instances.setdefault(file_object.name, []).append(str(instance_id))
    for name, instance_ids in instances.items():
        shared.setdefault(tuple(instance_ids), []).append(name)
    for instance_ids, names in shared.items():
        if len(instance_ids) > 1:
            logger.warning("%s: exported by %d instances, only the last one can be read back: %s",
                           ", ".join(names), len(instance_ids), ", ".join(instance_ids))
