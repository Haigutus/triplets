"""python_lxml_arrow engine: lxml → pyarrow RecordBatch. Requires pyarrow."""

import uuid
import logging
from typing import Sequence

import pyarrow as pa

from .utils import read_cimrdf_xml
from .._header import GRAPH_KEYS
from ..iri import TRIPLETS_NS

logger = logging.getLogger(__name__)


def load_rdf_to_dataframe(path_or_fileobject, local_resources: bool = True, default_base: str = TRIPLETS_NS,
                          graph_keys: Sequence[str] = GRAPH_KEYS) -> pa.RecordBatch:
    """Parse one RDF/XML file (path or file object) to a pyarrow RecordBatch."""
    # Rows go directly to Arrow builders, no Python list of all rows
    id_builder, key_builder, value_builder = (pa.lib.StringBuilder() for _ in range(3))
    instance_ids, rows_before = [], 0
    for graph in read_cimrdf_xml(path_or_fileobject, local_resources, default_base, graph_keys):
        for ID, KEY, VALUE in graph:
            id_builder.append(ID)
            key_builder.append(KEY)
            value_builder.append(VALUE)
        instance_ids.append(pa.repeat(str(uuid.uuid4()), len(id_builder) - rows_before))     # one for each graph
        rows_before = len(id_builder)

    batch = pa.RecordBatch.from_arrays(
        [id_builder.finish(), key_builder.finish(), value_builder.finish(), pa.concat_arrays(instance_ids)],
        ["ID", "KEY", "VALUE", "INSTANCE_ID"])
    logger.debug("[%s] %d rows", getattr(path_or_fileobject, "name", path_or_fileobject), batch.num_rows)
    return batch
