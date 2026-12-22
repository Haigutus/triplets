"""Schema validation of triplet data against the export schema (rdf_map).

- ``validate_structure`` — cardinality, datatypes and enumerations of the
  scoped profiles, per instance; needs only the instance itself;
- ``validate_associations`` — the reference types of associations, per source
  instance, against target instances and profiles; needs the referenced data;
- ``validate`` — both (each can be switched off).

``compile`` / ``compile_associations`` turn the scoped profiles into the engine
IR the validators run (``triplets.validation.schema_ir``).
"""
from __future__ import annotations

from datetime import datetime, timezone

import pandas

from .._engine_detect import collected, instances
from .._keywords import forwards, pick
from ..iri import load_rdf_map
from ._core import (_TO_ENGINE, _concat_instances, _instance_triples, _instances, _present, _profile_column, _run,
                    _schema_metadata, _table_ref, _warn_absent, get_engine)
from .context import concat_violations
from .schema_ir import compile, compile_associations, schema_name
from .schema_scope import scope_sections

__all__ = ["validate", "validate_structure", "validate_associations", "compile", "compile_associations",
           "schema_name"]


@forwards(lambda: (validate_structure, validate_associations))
def validate(data, rdf_map, data_scope=None, rdf_map_scope=None, structure=True, associations=True,
             engine="auto", severity="Violation", **kwargs):
    """Validate triplet data against the export schema: ``validate_structure`` and
    ``validate_associations`` of the same instances and profiles, in one frame.

    Associations are only meaningful when the referenced instances are loaded
    too (the EQ of an SSH): for one instance or one profile on its own, pass
    ``associations=False`` (or call ``validate_structure``).

    structure : bool, default True
        Run ``validate_structure``.
    associations : bool, default True
        Run ``validate_associations``.
    ``**kwargs``
        Passed on to each of the two the keywords it takes
        (``report_undefined_keys`` to the first; ``target_data_scope``,
        ``target_rdf_map_scope``, ``report_missing_targets``, ``inheritance``,
        ``ignored_references`` to the second; engine options to both).

    The other parameters are those of the two validators.
    """
    runs = [run for run, wanted in ((validate_structure, structure), (validate_associations, associations)) if wanted]
    if not runs:
        raise ValueError("schema.validate needs structure=True or associations=True")
    data = collected(data)                               # a LazyFrame is collected once for both runs
    loaded = load_rdf_map(rdf_map)                       # a path is parsed once for both runs
    data_scope = instances(data_scope)   # an iterator would feed the first run only
    frames = [run(data, loaded, data_scope, rdf_map_scope, engine=engine, severity=severity,
                  **pick(kwargs, run, engine)) for run in runs]
    violations = frames[0] if len(frames) == 1 else concat_violations(frames)
    violations.attrs["validation"]["references"] = [schema_name(rdf_map)]
    return violations


@_TO_ENGINE
def validate_structure(data, rdf_map, data_scope=None, rdf_map_scope=None, report_undefined_keys=False,
                       engine="auto", severity="Violation", **kwargs):
    """Validate triplet data against the export schema: cardinality, datatypes and
    enumerations of the scoped profiles, per instance.

    Every instance in *data_scope* is validated on its own (cardinality never
    counts rows of another instance) against the profiles in *rdf_map_scope*,
    merged into one (``triplets.validation.schema_scope``). Class rules never
    widen to subclasses; references are checked by ``validate_associations``.

    data_scope : INSTANCE_ID or iterable of them, optional
        The instances to validate; None = every instance in *data*.
    rdf_map_scope : profile identifier or sequence of them
        Section keys and/or declared profile IRIs (``["EQ", "OP", "SC"]`` for a
        CGMES 3.0 EQ file); ``"*"`` = every section; None = the root entries.
        A scope without Class entries raises ValueError.
    report_undefined_keys : bool, default False
        Also report keys on an object that no scoped profile defines for its class.
    severity : {"Violation", "Warning", "Info"}, default "Violation"
        The SEVERITY of every finding (``triplets:lexicalForm`` stays Warning).
    ``**kwargs``
        Passed on as by ``triplets.validation.shacl.validate`` (schema validation does not run on
        pyshacl), plus ``lexical=False``: no ``triplets:lexicalForm`` Warnings.

    The PROFILE column lists the scoped section keys (``["EQ", "OP", "SC"]``); the
    INSTANCE_ID column, the instance the finding was found in.
    """
    started = datetime.now(timezone.utc)
    data = collected(data)
    engine_name, engine_mod = get_engine(engine)
    rdf_map_dict = load_rdf_map(rdf_map)
    compiled = compile(rdf_map_dict, rdf_map_scope, report_undefined_keys, severity)
    sections = scope_sections(rdf_map_dict, rdf_map_scope)
    table_name = _table_ref(data, **kwargs)

    scope = instances(data_scope)
    _warn_absent(data, scope, table_name)
    scope = _instances(data, table_name) if scope is None else scope
    # one raw engine pass per instance — the presentation pass runs ONCE on the concat
    frames = [_run(data, compiled, engine_name, engine_mod, None, [instance], **kwargs)
              .assign(INSTANCE_ID=str(instance)) for instance in scope]
    violations = _concat_instances(frames)
    violations["PROFILE"] = _profile_column(violations, sections)
    violations = _present(violations, compiled.ir, "rdfs")
    violations.attrs["validation"] = _schema_metadata(compiled, rdf_map, engine_name, started, data, table_name,
                                                     sections)
    return violations


@_TO_ENGINE
def validate_associations(data, rdf_map, data_scope=None, rdf_map_scope=None, target_data_scope=None,
                          target_rdf_map_scope=(), report_missing_targets=True, engine="auto",
                          inheritance=True, severity="Violation", ignored_references=(), **kwargs):
    """Check the reference types of the source instances' associations.

    Every instance in *data_scope* is checked on its own against the
    associations of its profiles (*rdf_map_scope*, merged); the referenced
    objects are looked up in that instance and the *target_data_scope*
    instances. A reference conforms when ANY type of its object is the range
    class or, with *inheritance*, one of its subclasses — the classes the source
    and *target_rdf_map_scope* profiles define. Findings are on source objects only.

    data_scope : INSTANCE_ID or iterable of them, optional
        The source instances; None = every instance.
    rdf_map_scope : profile identifier or sequence of them, optional
        The source profiles — their associations are checked; None = the root entries.
    target_data_scope : INSTANCE_ID or iterable of them, optional
        Instances holding the referenced objects (e.g. the EQ for an SSH);
        None = every instance, ``[]`` = none (only the source itself).
    target_rdf_map_scope : profile identifier or sequence of them, optional
        Profiles defining the referenced classes. A class no source or target
        profile defines cannot be decided: as the range class, the association
        is listed in ``skipped_shapes``; as the only types of a referenced
        object, that reference is not judged.
    report_missing_targets : bool, default True
        Report references whose object is in neither the source nor the target
        instances (``triplets:missing``); False leaves them silent.
    inheritance : bool, default True
        False accepts the range class itself only.
    severity : {"Violation", "Warning", "Info"}, default "Violation"
        The SEVERITY of every finding.
    ignored_references : str or sequence of str, default ()
        References not to check, by the association's KEY (``"isVersionOf"``) or by the
        class that holds them (``"Dataset"``: every reference of a Dataset object). A name
        the schema does not have is logged as a warning.
    ``**kwargs``
        Passed on as by ``validate_structure``.

    The INSTANCE_ID column names the source instance of each finding.
    """
    started = datetime.now(timezone.utc)
    data = collected(data)
    engine_name, engine_mod = get_engine(engine)
    rdf_map_dict = load_rdf_map(rdf_map)
    compiled = compile_associations(rdf_map_dict, rdf_map_scope, target_rdf_map_scope, report_missing_targets,
                                    inheritance, severity, ignored_references)
    sections = scope_sections(rdf_map_dict, rdf_map_scope)
    table_name = _table_ref(data, **kwargs)
    loaded = _instances(data, table_name) if data_scope is None or target_data_scope is None else None
    scope = instances(data_scope)
    _warn_absent(data, scope, table_name)
    sources = loaded if scope is None else scope
    targets = loaded if target_data_scope is None else instances(target_data_scope)
    # the association triple itself must be in the source instance — an object
    # repeated in a target file (EQ and SSH share IDs) brings the target's own rows
    own_triples = _instance_triples(data, sources, compiled.ir["path"].dropna().unique().tolist(), table_name)
    passes, frames = {}, []   # sources that see the same instances (all of them, by default) share one engine pass
    for instance in sources:
        seen = frozenset(map(str, [instance, *targets]))
        if seen not in passes:
            passes[seen] = _run(data, compiled, engine_name, engine_mod, None, list(seen), **kwargs)
        found = passes[seen]
        own = own_triples.get(str(instance), set())
        mask = [triple in own for triple in zip(found["ID"], found["KEY"], found["VALUE"])]
        frames.append(found.loc[pandas.Series(mask, index=found.index, dtype=bool)].assign(INSTANCE_ID=str(instance)))
    violations = _concat_instances(frames)
    violations["PROFILE"] = _profile_column(violations, sections)
    violations = _present(violations, compiled.ir, "rdfs")
    violations.attrs["validation"] = _schema_metadata(compiled, rdf_map, engine_name, started, data, table_name,
                                                     sections)
    violations.attrs["validation"]["inheritance"] = inheritance
    violations.attrs["validation"]["ignored_references"] = list(compiled.stats["ignored_references"])
    return violations
