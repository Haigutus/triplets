"""Engine-independent helpers of the tools engines."""


def as_list(value, column=None):
    """A string or number as a one-item list, any other iterable (list, set, Series, array, or
    the *column* of a frame) as a list of strings."""
    if isinstance(value, (str, int, float)):
        return [str(value)]
    if column is not None and column in getattr(value, "columns", ()):
        value = value[column]
    return [str(item) for item in value]


def types_containing(types, contains, case_insensitive):
    """The ``types_dict`` entries whose type name contains *contains* (None: all)."""
    if contains is None:
        return types
    fold = str.casefold if case_insensitive else str
    return {name: count for name, count in types.items() if fold(contains) in fold(name)}
