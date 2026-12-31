"""Engine-independent helpers of the tools engines."""
import logging
import re

logger = logging.getLogger(__name__)

# The metadata types content_hash leaves out by default: their objects change with every export of the same grid.
VOLATILE_TYPES = ("Distribution", "NamespaceMap", "FullModel", "DifferenceModel", "DifferenceSet", "Statements")


def as_list(value, column=None):
    """A single value (string, number, UUID, date) as a one-item list, any other iterable (list, set, Series, array, or
    the *column* of a frame) as a list of strings."""
    if isinstance(value, str) or not hasattr(value, "__iter__"):
        return [str(value)]
    if column is not None and column in getattr(value, "columns", ()):
        value = value[column]
    return [str(item) for item in value]


def any_pattern(patterns):
    """One regex that matches where any of *patterns* does. Flags at the start of a pattern (``(?i)``) are
    for that pattern only."""
    return patterns[0] if len(patterns) == 1 else "|".join(
        re.sub(r"(?s)^(?:\(\?([a-zA-Z]+)\))?(.*)", r"(?\1:\2)", pattern) for pattern in patterns)


def types_containing(types, contains, case_insensitive):
    """The ``types_dict`` entries whose type name contains *contains* (None: all)."""
    if contains is None:
        return types
    fold = str.casefold if case_insensitive else str
    return {name: count for name, count in types.items() if fold(contains) in fold(name)}


def warn_not_in_data(missing, count):
    """The warning of a diff that does not fit the data: *missing* of its *count* triplets to remove."""
    if missing:
        logger.warning("%d of the %d triplets to remove are not in the data", missing, count)
