"""Checked keyword forwarding.

A function declares the keywords it reads itself; the ones it only passes on
arrive in ``**kwargs`` and are checked against the signatures of the functions
it passes them to. A keyword none of them names raises TypeError before the
body runs, and a keyword a lower function adds is accepted at every level above
it — there is no list of forwarded names to keep in sync.
"""

import functools
import inspect


def named(function):
    """The parameter names *function* takes by keyword (not ``*args`` / ``**kwargs``)."""
    return {parameter.name for parameter in inspect.signature(function).parameters.values()
            if parameter.kind in (parameter.POSITIONAL_OR_KEYWORD, parameter.KEYWORD_ONLY)}


def accepted(function, engine="auto"):
    """The keywords *function* takes: its own and, for a ``forwards`` function,
    every keyword its receivers take with this *engine*."""
    names = named(function)
    receivers, engine_validate = getattr(function, "_forwards", ((lambda: ()), None))
    for receiver in receivers():
        names |= accepted(receiver, engine)
    if engine_validate is not None:
        names |= named(engine_validate(engine))
    return names


def pick(kwargs, function, engine="auto"):
    """The keywords of *kwargs* that *function* takes."""
    names = accepted(function, engine)
    return {name: value for name, value in kwargs.items() if name in names}


def forwards(receivers, engine=None):
    """Check the decorated function's ``**kwargs`` against the functions it passes them to.

    receivers : zero-argument callable returning those functions (called at
        check time, so they may be defined later or in another module).
    engine : optional callable, engine name → the engine's ``validate``; its
        named parameters are accepted too (the function's ``engine`` argument
        picks the engine).
    """
    def decorate(function):
        signature = inspect.signature(function)
        rest = next(parameter.name for parameter in signature.parameters.values()
                    if parameter.kind is parameter.VAR_KEYWORD)
        default_engine = signature.parameters["engine"].default if "engine" in signature.parameters else "auto"

        @functools.wraps(function)
        def checked(*args, **kwargs):
            arguments = signature.bind(*args, **kwargs).arguments
            given = arguments.get(rest, {})
            unknown = sorted(set(given) - accepted(checked, arguments.get("engine", default_engine)))
            if unknown:
                raise TypeError(f"{function.__module__}.{function.__qualname__}() got unexpected keyword "
                                f"argument(s) {', '.join(map(repr, unknown))}")
            return function(*args, **kwargs)

        checked._forwards = (receivers, engine)
        return checked
    return decorate
