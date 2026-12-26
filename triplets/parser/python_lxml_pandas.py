"""python_lxml_pandas engine: lxml → pandas DataFrame. Requires only the core dependencies (no pyarrow)."""

import uuid
import logging
from typing import Sequence

import pandas as pd

from .utils import read_cimrdf_xml
from .._header import GRAPH_KEYS
from ..iri import TRIPLETS_NS

logger = logging.getLogger(__name__)


def load_rdf_to_dataframe(path_or_fileobject, local_resources: bool = True, default_base: str = TRIPLETS_NS,
                          graph_keys: Sequence[str] = GRAPH_KEYS) -> pd.DataFrame:
    """Parse one RDF/XML file (path or file object) to a pandas DataFrame."""
    data = pd.concat([pd.DataFrame(graph, columns=["ID", "KEY", "VALUE"]).assign(INSTANCE_ID=str(uuid.uuid4()))
                      for graph in read_cimrdf_xml(path_or_fileobject, local_resources, default_base, graph_keys)], ignore_index=True)
    logger.debug("[%s] %d rows", getattr(path_or_fileobject, "name", path_or_fileobject), len(data))
    return data
