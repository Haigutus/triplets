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
    INSTANCE_ID = str(uuid.uuid4())      # one for the whole file

    # Rows go directly to Arrow builders, no Python list of all rows
    id_builder, key_builder, value_builder = (pa.lib.StringBuilder() for _ in range(3))
    for ID, KEY, VALUE in read_cimrdf_xml(path_or_fileobject, local_resources, default_base):
        id_builder.append(ID)
        key_builder.append(KEY)
        value_builder.append(VALUE)

    ids, keys, values = id_builder.finish(), key_builder.finish(), value_builder.finish()
    batch = pa.RecordBatch.from_arrays([ids, keys, values, pa.repeat(INSTANCE_ID, len(ids))],
                                       ["ID", "KEY", "VALUE", "INSTANCE_ID"])
    if debug:
        logger.debug("python_lxml_arrow read %d rows from %s", batch.num_rows, path_or_fileobject)
    return batch
