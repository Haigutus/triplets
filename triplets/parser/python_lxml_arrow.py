"""python_lxml_arrow engine: lxml → pyarrow RecordBatch. Requires pyarrow."""

import uuid
import logging

import pyarrow as pa

from .utils import read_cimrdf_xml
from ..iri import TRIPLETS_NS

logger = logging.getLogger(__name__)


def load_rdf_to_dataframe(path_or_fileobject, debug: bool = False,
                          local_resources: bool = True, default_base: str = TRIPLETS_NS) -> pa.RecordBatch:
    """Parse one RDF/XML file (path or file object) to a pyarrow RecordBatch."""
    ids, keys, values = builders = [pa.lib.StringBuilder() for _ in range(3)]   # no Python list of all rows
    for object_id, key, value in read_cimrdf_xml(path_or_fileobject, local_resources, default_base):
        ids.append(object_id)
        keys.append(key)
        values.append(value)
    columns = [builder.finish() for builder in builders]
    columns.append(pa.repeat(str(uuid.uuid4()), len(columns[0])))
    batch = pa.RecordBatch.from_arrays(columns, ["ID", "KEY", "VALUE", "INSTANCE_ID"])
    if debug:
        logger.debug("python_lxml_arrow read %d rows from %s", batch.num_rows, path_or_fileobject)
    return batch
