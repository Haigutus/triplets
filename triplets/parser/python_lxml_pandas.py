"""python_lxml_pandas engine: lxml → pandas DataFrame. Requires only the core dependencies (no pyarrow)."""

import uuid
import logging

import pandas as pd

from .utils import read_cimrdf_xml
from ..iri import TRIPLETS_NS

logger = logging.getLogger(__name__)


def load_rdf_to_dataframe(path_or_fileobject, debug: bool = False,
                          local_resources: bool = True, default_base: str = TRIPLETS_NS) -> pd.DataFrame:
    """Parse one RDF/XML file (path or file object) to a pandas DataFrame."""
    data = pd.DataFrame(read_cimrdf_xml(path_or_fileobject, local_resources, default_base), columns=["ID", "KEY", "VALUE"])
    data["INSTANCE_ID"] = str(uuid.uuid4())
    if debug:
        logger.debug("python_lxml_pandas read %d rows from %s", len(data), path_or_fileobject)
    return data
