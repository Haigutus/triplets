"""``schemas.<name>``: the path of each bundled export schema, a file name character that is no identifier character as ``_``."""
import re

from pathlib import Path
from types import SimpleNamespace

schemas = SimpleNamespace(**{re.sub(r"\W", "_", path.stem): path
                             for path in sorted(Path(__file__).resolve().parent.glob("*.json"))})

__all__ = ["schemas"]
