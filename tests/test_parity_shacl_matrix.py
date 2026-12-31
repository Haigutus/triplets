"""SHACL parity matrix: every case on pyshacl (reference) and the pandas / polars /
duckdb engines, whole canonical rows compared (ID, KEY, VALUE, VIOLATION_TYPE,
SEVERITY, SOURCE_SHAPE, authored MESSAGE). One allowance: the vectorized engines'
triplets:lexicalForm Warnings. Known divergences are strict xfails per (case, engine)
in XFAIL; cases the engines deliberately skip are the SKIPPED group.

Adding a case: one CASES entry — (shape Turtle appended to PREFIX, triplet rows) or
(shape, rows, shacl.validate kwargs over DEFAULTS: the toy schema, inheritance on).
"""
import functools

import pytest

pytest.importorskip("rdflib")
pytest.importorskip("pyshacl")

import pandas
import triplets

from triplets.export_schema import schemas

from _parity import canon_violations, is_plain

ENGINES = ["pandas", "polars", "duckdb"]
CIM = "http://iec.ch/TC57/CIM100#"
CLASS = "<http://www.w3.org/2000/01/rdf-schema#Class>"
PREFIX = """@prefix sh:  <http://www.w3.org/ns/shacl#> .
@prefix cim: <http://iec.ch/TC57/CIM100#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
cim: sh:declare [ sh:prefix "cim" ; sh:namespace "http://iec.ch/TC57/CIM100#"^^xsd:anyURI ] ,
                [ sh:prefix "rdf" ; sh:namespace "http://www.w3.org/1999/02/22-rdf-syntax-ns#"^^xsd:anyURI ] .
"""


def attribute(xsd_type):
    return {"type": "Attribute", "xsd:type": xsd_type, "namespace": CIM}


def klass(name, *ancestors):
    return {"type": "Class", "namespace": CIM, "inheritance": [CIM + name, *(CIM + a for a in ancestors)]}


# one toy schema for every case: typed literals, associations, an enum, a class tree
SCHEMA = {"EQ": {
    "Breaker": klass("Breaker", "Switch", "Equipment"),
    "Bay": klass("Bay", "EquipmentContainer"),
    "Substation": klass("Substation", "EquipmentContainer"),
    "IdentifiedObject.name": attribute("xsd:string"),
    "IdentifiedObject.description": attribute("xsd:string"),
    "IdentifiedObject.aliasName": attribute("xsd:string"),
    "Conductor.length": attribute("xsd:float"),
    "Switch.ratedCurrent": attribute("xsd:float"),
    "TransformerEnd.endNumber": attribute("xsd:integer"),
    "Switch.normalOpen": attribute("xsd:boolean"),
    "Switch.switchOnDuration": attribute("xsd:duration"),
    "Switch.switchOnTime": attribute("xsd:time"),
    "Switch.installationDate": attribute("xsd:date"),
    "Switch.retiredDate": attribute("xsd:date"),
    "Switch.lastOperated": attribute("xsd:dateTime"),
    "Switch.nextOperation": attribute("xsd:dateTime"),
    "Equipment.EquipmentContainer": {"type": "Association"},
    "Bay.VoltageLevel": {"type": "Association"},
    "Switch.kind": {"type": "Enumeration", "xsd:type": "xsd:anyURI", "namespace": CIM},
}}


def obj(object_id, type_name, *properties, instance="eq"):
    return [(object_id, "Type", type_name, instance)] + [(object_id, key, value, instance) for key, value in properties]


def breaker(object_id, *properties, instance="eq"):
    return obj(object_id, "Breaker", *properties, instance=instance)


NAME, DESC, ALIAS, CONT, LEN, CUR = ("IdentifiedObject.name", "IdentifiedObject.description", "IdentifiedObject.aliasName",
                                     "Equipment.EquipmentContainer", "Conductor.length", "Switch.ratedCurrent")

CONTAINERS = obj("bay1", "Bay", (NAME, "Bay 1")) + obj("sub1", "Substation")
# named / described / bare breakers: b1 → bay1, b2 → sub1, b3 without container
TRIO = (breaker("b1", (NAME, "B1"), (CONT, "bay1")) + breaker("b2", (DESC, "d"), (CONT, "sub1"))
        + breaker("b3") + CONTAINERS)
# breakers referencing each other (the #163 / #166 data)
RING = breaker("b1", (NAME, "n"), (CONT, "b2")) + breaker("b2", (CONT, "b1")) + breaker("b3", (DESC, "d"))
# names equal to the ID of an object: of the breaker itself, of its bay
NAMED_AS_IDS = breaker("b1", (NAME, "b1")) + breaker("b2", (NAME, "bay1"), (CONT, "bay1")) + CONTAINERS
# valid, narrower ("1" — the lexicalForm Warning) and invalid xsd:float lengths
LENGTHS = breaker("b1", (LEN, "10.5")) + breaker("b2", (LEN, "1")) + breaker("b3", (LEN, "abc"))
FLOAT = "[ sh:datatype xsd:float ]"


def valued(key, *values):
    """One breaker per value at *key*: b0, b1, …"""
    return [row for n, value in enumerate(values) for row in breaker(f"b{n}", (key, value))]


# date / dateTime range bounds: each value on its own breaker. Kept out (rdflib's lenient
# reading, the XFAIL cases range_*_text): a dateTime text under xsd:date, a date text
# under an unzoned dateTime bound.
DATE, WHEN = "Switch.installationDate", "Switch.lastOperated"
ON = '"2020-06-01"^^xsd:date'
AT_Z, AT = '"2020-06-01T12:00:00Z"^^xsd:dateTime', '"2020-06-01T12:00:00"^^xsd:dateTime'
# before, same, after; a zone on the value is ignored; not a date / not in the
# calendar / outside years 0001–9999 / not the xsd form
DATES = valued(DATE, "2020-05-31", "2020-06-01", "2020-06-02", "2020-06-02Z", "2020-05-31+02:00", "2020-06-01-14:00",
               "abc", "", "2020-02-30", "10000-01-01", "0000-01-01", " 2020-06-02", "2020-6-2")
# instants across zones and fractions (beyond µs truncated); unzoned, a leap second, a
# date, junk, an offset of 24 hours do not compare with a zoned bound. Kept out: hour 24,
# which rdflib reads from Python 3.14 on (test_shacl_engines.test_ranges_hour_24)
ZONED = valued(WHEN, "2020-06-01T11:59:59Z", "2020-06-01T12:00:00Z", "2020-06-01T14:00:00+02:00",
               "2020-06-01T13:59:59.5+02:00", "2020-06-01T12:00:00.5Z", "2020-06-01T12:00:00.000001Z",
               "2020-06-01T12:00:00.0000001Z", "2020-06-01T12:00:00+15:00", "2020-06-03T12:00:00",
               "2020-06-01T23:59:60Z", "2020-06-02", "abc", "", "2020-06-02T12:00:00+24:00")
# local times; a zoned value does not compare with an unzoned bound
LOCAL = valued(WHEN, "2020-06-01T11:00:00", "2020-06-01T12:00:00", "2020-06-01T12:00:00.5", "2020-06-03T12:00:00Z",
               "abc", "9999-12-31T23:59:59", "0001-01-01T00:00:00")
RANGES = ("minInclusive", "maxInclusive", "minExclusive", "maxExclusive")


def paired(key, other, *pairs):
    """One breaker per (value, other value) pair: b0, b1, …; None — no value at that key."""
    return [row for n, pair in enumerate(pairs)
            for row in breaker(f"b{n}", *((k, value) for k, value in zip((key, other), pair) if value is not None))]


# sh:lessThan / sh:lessThanOrEquals pairs, compared in the operands' value space
DATE2, WHEN2, UNTYPED, END = "Switch.retiredDate", "Switch.nextOperation", "Switch.plannedDate", "TransformerEnd.endNumber"
PAIRS = ("lessThan", "lessThanOrEquals")
# before, equal, after; zones ignored (equal, then across a day line). No junk: pyshacl's
# sh:lessThanOrEquals raises a TypeError on an ill-typed value (sh:lessThan reports it)
DATE_PAIRS = paired(DATE, DATE2, ("2020-01-01", "2020-02-01"), ("2020-01-01", "2020-01-01"), ("2020-03-01", "2020-02-01"),
                    ("2020-01-01Z", "2020-01-01+05:00"), ("2020-01-01+14:00", "2020-01-02-14:00"))
# instants across offsets and fractions
ZONED_PAIRS = paired(WHEN, WHEN2, ("2020-01-01T10:00:00Z", "2020-01-01T13:00:00+02:00"),
                     ("2020-01-01T11:00:00Z", "2020-01-01T13:00:00+02:00"), ("2020-01-01T12:00:00Z", "2020-01-01T13:00:00+02:00"),
                     ("2020-01-01T11:00:00.5Z", "2020-01-01T13:00:00.6+02:00"))
LOCAL_PAIRS = paired(WHEN, WHEN2, ("2020-01-01T10:00:00", "2020-01-01T13:00:00"), ("2020-01-01T10:00:00", "2020-01-01T10:00:00"),
                     ("2020-01-02T10:00:00", "2020-01-01T13:00:00"), ("2020-01-01T10:00:00.5", "2020-01-01T10:00:00.6"))
# every value against every value of the other key
MULTI_PAIRS = (breaker("b0", (DATE, "2020-01-01"), (DATE, "2020-03-01"), (DATE2, "2020-02-01"), (DATE2, "2020-04-01"))
               + breaker("b1", (DATE, "2020-01-01"), (DATE2, "2020-02-01"), (DATE2, "2019-01-01")))
NO_SCHEMA = {"rdf_map": None, "rdf_map_scope": None}

CONTAINER_NAME = "( cim:Equipment.EquipmentContainer cim:IdentifiedObject.name )"
NAME_OR_DESC = "[ sh:alternativePath ( cim:IdentifiedObject.name cim:IdentifiedObject.description ) ]"
NAMED = "cim:Named a sh:NodeShape ; sh:property [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] ."
DESCRIBED = "cim:Desc a sh:NodeShape ; sh:property [ sh:path cim:IdentifiedObject.description ; sh:minCount 1 ] ."
BOTH = """cim:Both a sh:NodeShape ;
    sh:property [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] ;
    sh:property [ sh:path cim:IdentifiedObject.description ; sh:minCount 1 ] ."""
B = "cim:B a sh:NodeShape ; sh:targetClass cim:Breaker ;"
NAME_MIN = "sh:property [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] ."
DESC_MIN = "sh:property [ sh:path cim:IdentifiedObject.description ; sh:minCount 1 ]"

CIM16 = "http://iec.ch/TC57/2013/CIM-schema-cim16#"
# class members on rdf:type, ( assoc rdf:type ) and sh:hasValue, in a namespace no schema declares
CIM16_CLASS_MEMBERS = (f"<{CIM16}S> a sh:NodeShape ; sh:targetClass <{CIM16}Breaker> ; "
                       f"sh:property [ sh:path rdf:type ; sh:in ( <{CIM16}Breaker> ) ] ; "
                       f"sh:property [ sh:path ( <{CIM16}Equipment.EquipmentContainer> rdf:type ) ; "
                       f"sh:in ( <{CIM16}Bay> <{CIM16}Substation> ) ] ; "
                       f"sh:property [ sh:path rdf:type ; sh:hasValue <{CIM16}Breaker> ] .")


def prop(body):
    return f"{B} sh:property [ {body} ] ."


def deactivated(shape):
    return shape.replace("sh:NodeShape ;", "sh:NodeShape ; sh:deactivated true ;", 1)


def sparql_target(select, body):
    return f'cim:B a sh:NodeShape ; sh:target [ a sh:SPARQLTarget ; sh:prefixes cim: ; sh:select """{select}""" ] ; {body}'


# the CGMES 3.0 export schema and UUID ids, as real data is validated
ENTSOE = {"rdf_map": schemas.ENTSOE_CGMES_3_0_0_552_ED1, "rdf_map_scope": "*"}
A1, A2, VL, SUB = (f"{n:08d}-0000-0000-0000-000000000000" for n in (1, 2, 71, 72))
WITH_MRID = breaker(A1, ("IdentifiedObject.mRID", A1), (NAME, "x"))
SEGMENTS = (obj(A1, "ACLineSegment", (CONT, VL), (NAME, "L1")) + obj(A2, "ACLineSegment", (CONT, SUB))
            + obj(VL, "VoltageLevel") + obj(SUB, "Substation"))
# breakers in two containers, one in one
TWO_CONTAINERS = (breaker(A1, (CONT, VL), (CONT, SUB)) + breaker(A2, (CONT, SUB))
                  + obj(VL, "VoltageLevel") + obj(SUB, "Substation"))

COUNT_CLASSES = """sh:sparql [ sh:prefixes cim: ;
    sh:message "The class {?class} appears {?value} times in the data graph ({$this}, {?unbound})." ;
    sh:select "SELECT $this ?class (COUNT(?instance) AS ?value) WHERE { ?instance rdf:type ?class . } GROUP BY $this ?class" ] ] ."""
HAS_CONTAINER = "SELECT DISTINCT ?this WHERE { ?this rdf:type cim:Breaker ; cim:Equipment.EquipmentContainer ?c . }"
# sh:sparql on the focus nodes: a focus node bound as a urn:uuid: IRI is a finding (URN); one that
# is not, a finding (NOT_URN) — a value node bound as an object IRI shows in either
URN = "sh:sparql [ sh:select 'SELECT $this WHERE { FILTER (STRSTARTS(STR($this), \"urn:uuid:\")) }' ]"
NOT_URN = "sh:sparql [ sh:select 'SELECT $this WHERE { FILTER (!STRSTARTS(STR($this), \"urn:uuid:\")) }' ]"


# an Association whose values are IRIs in a namespace of their own
EX_BAY1 = "sh:sparql [ sh:select 'SELECT $this WHERE { FILTER (STR($this) = \"http://ex.org/bay1\") }' ]"
EX_PREFIXED = {"EQ": {**SCHEMA["EQ"], CONT: {"type": "Association", "attrib": {"value_prefix": "http://ex.org/"}}}}


NAME_PREFIXED = {"EQ": {**SCHEMA["EQ"], "Ref.property": {"type": "Association", "attrib": {"value_prefix": ""}}}}
ID_PREFIXED = {"EQ": {**EX_PREFIXED["EQ"], **{name: {**SCHEMA["EQ"][name], "attrib": {
    "attribute": "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about", "value_prefix": "http://ex.org/"}} for name in ("Bay", "Substation")}}}


def sparql_below(path, constraint=f"sh:node [ {URN} ]"):
    """A sh:sparql judging the value nodes of *path*, below *constraint* of a property shape."""
    return prop(f"sh:path {path} ; {constraint}")


# a constraint component of the shapes graph's own: cim:maximum N, the longest text
MAXIMUM = """ cim:Maximum a sh:ConstraintComponent ;
    sh:parameter [ sh:path cim:maximum ] , [ sh:path cim:note ; sh:optional true ] ;
    sh:validator [ a sh:SPARQLAskValidator ; sh:ask "ASK { FILTER (STRLEN(STR($value)) <= $maximum) }" ] ."""

SHARED = """cim:P a sh:PropertyShape ; sh:path cim:IdentifiedObject.name ; {constraint} .
    cim:B a sh:NodeShape ; sh:targetClass cim:Breaker ; sh:property cim:P .
    cim:S a sh:NodeShape ; sh:targetClass cim:{target} ; sh:property cim:P ."""

CASES = {
    # ── targets ──────────────────────────────────────────────────────────
    "target_class": (f"{B} {NAME_MIN}", TRIO),
    "target_class_two": (f"cim:B a sh:NodeShape ; sh:targetClass cim:Breaker, cim:Bay ; {NAME_MIN}", TRIO),
    "target_class_inherited": (f"cim:B a sh:NodeShape ; sh:targetClass cim:Switch ; {NAME_MIN}", TRIO),
    "target_class_inheritance_off": (f"cim:B a sh:NodeShape ; sh:targetClass cim:Switch ; {NAME_MIN}", TRIO,
                                     {"inheritance": False}),
    "target_subjects_of": (f"cim:B a sh:NodeShape ; sh:targetSubjectsOf cim:Equipment.EquipmentContainer ; {NAME_MIN}", TRIO),
    "target_objects_of": (f"cim:B a sh:NodeShape ; sh:targetObjectsOf cim:Equipment.EquipmentContainer ; {NAME_MIN}", TRIO),
    "target_objects_of_dangling": (f"cim:B a sh:NodeShape ; sh:targetObjectsOf cim:Equipment.EquipmentContainer ; {NAME_MIN}",
                                   TRIO + breaker("b4", (CONT, "dangling"))),
    "target_objects_of_literal": (f"cim:B a sh:NodeShape ; sh:targetObjectsOf cim:IdentifiedObject.name ; {NAME_MIN}", TRIO),
    "target_node_present": (f"cim:B a sh:NodeShape ; sh:targetNode <urn:uuid:b3> ; {NAME_MIN}", TRIO),
    "target_node_absent": (f"cim:B a sh:NodeShape ; sh:targetNode <urn:uuid:ghost> ; {NAME_MIN}", TRIO),
    # the ENTSO-E idiom: a class IRI in no data gives a dataset-wide sh:sparql its focus
    "target_node_virtual_iri_sparql": ('''cim:V a sh:NodeShape ; sh:targetNode cim:IDuniqueness ;
        sh:property [ sh:path rdf:type ; sh:sparql [ a sh:SPARQLConstraint ; sh:message "no name" ;
            sh:select """SELECT $this ?value WHERE { ?value a <http://iec.ch/TC57/CIM100#Breaker> .
                FILTER NOT EXISTS { ?value <http://iec.ch/TC57/CIM100#IdentifiedObject.name> ?n } }""" ] ] .''', TRIO),
    # the class as focus node: its instances are the values of the inverse rdf:type path
    "target_node_class_instances": ("cim:V a sh:NodeShape ; sh:targetNode cim:Bay, cim:Substation, cim:VoltageLevel ; "
                                    "sh:property [ sh:path [ sh:inversePath rdf:type ] ; sh:minCount 1 ; sh:maxCount 2 ] .",
                                    TRIO + obj("sub2", "Substation") + obj("sub3", "Substation")),
    "target_node_class_instances_no_schema": ("cim:V a sh:NodeShape ; sh:targetNode cim:Bay, cim:VoltageLevel ; "
                                              "sh:property [ sh:path [ sh:inversePath rdf:type ] ; sh:minCount 1 ] .",
                                              TRIO, NO_SCHEMA),
    # a class of that name in another namespace has no instance
    "target_node_class_other_namespace": ("cim:V a sh:NodeShape ; sh:targetNode <http://other.example/ns#Bay> ; "
                                          "sh:property [ sh:path [ sh:inversePath rdf:type ] ; sh:minCount 1 ] .", TRIO),
    "target_node_enum_value": ("cim:V a sh:NodeShape ; sh:targetNode cim:SwitchKind.breaker, cim:SwitchKind.fuse ; "
                               "sh:property [ sh:path [ sh:inversePath cim:Switch.kind ] ; sh:minCount 1 ] .",
                               TRIO + [("b1", "Switch.kind", "SwitchKind.breaker", "eq")]),
    # the classes and enumeration values in use as focus nodes: the IRIs the VALUEs stand for
    "target_objects_of_type": ("cim:O a sh:NodeShape ; sh:targetObjectsOf rdf:type ; "
                               f"sh:property [ sh:path [ sh:inversePath rdf:type ] ; sh:minCount 2 ] ; {NAME_MIN}", TRIO),
    "target_objects_of_type_no_schema": ("cim:O a sh:NodeShape ; sh:targetObjectsOf rdf:type ; "
                                         "sh:property [ sh:path [ sh:inversePath rdf:type ] ; sh:maxCount 1 ] .",
                                         TRIO, NO_SCHEMA),
    "target_objects_of_enum": ("cim:O a sh:NodeShape ; sh:targetObjectsOf cim:Switch.kind ; "
                               "sh:property [ sh:path [ sh:inversePath cim:Switch.kind ] ; sh:minCount 2 ] .",
                               TRIO + [("b1", "Switch.kind", "SwitchKind.breaker", "eq"), ("b2", "Switch.kind", "SwitchKind.breaker", "eq"),
                                       ("b3", "Switch.kind", "SwitchKind.fuse", "eq")]),
    # node-level sh:in / sh:hasValue on focus nodes that are names: the IRIs they stand for
    "target_objects_of_enum_in": ("cim:O a sh:NodeShape ; sh:targetObjectsOf cim:Switch.kind ; sh:in ( cim:SwitchKind.breaker ) .",
                                  TRIO + [("b1", "Switch.kind", "SwitchKind.breaker", "eq"), ("b3", "Switch.kind", "SwitchKind.fuse", "eq")]),
    "target_objects_of_enum_has_value": ("cim:O a sh:NodeShape ; sh:targetObjectsOf cim:Switch.kind ; sh:hasValue cim:SwitchKind.breaker .",
                                         TRIO + [("b1", "Switch.kind", "SwitchKind.breaker", "eq"), ("b3", "Switch.kind", "SwitchKind.fuse", "eq")]),
    "target_objects_of_type_in": ("cim:O a sh:NodeShape ; sh:targetObjectsOf rdf:type ; sh:in ( cim:Breaker cim:Bay ) .", TRIO),
    "target_node_enum_in": ("cim:V a sh:NodeShape ; sh:targetNode cim:SwitchKind.breaker, cim:SwitchKind.fuse ; sh:in ( cim:SwitchKind.breaker ) .",
                            TRIO),
    "target_objects_of_literal_in": ('cim:O a sh:NodeShape ; sh:targetObjectsOf cim:IdentifiedObject.name ; sh:in ( "B1" ) .',
                                     TRIO + breaker("b4", (NAME, "B4"))),
    # a row without a VALUE names no node
    "target_objects_of_null_value": (f"cim:O a sh:NodeShape ; sh:targetObjectsOf rdf:type, cim:Equipment.EquipmentContainer ; {NAME_MIN}",
                                     TRIO + [("z1", "Type", None, "eq"), ("b3", CONT, None, "eq")]),
    "target_objects_of_type_data_scope": ("cim:O a sh:NodeShape ; sh:targetObjectsOf rdf:type ; "
                                          "sh:property [ sh:path [ sh:inversePath rdf:type ] ; sh:minCount 2 ] .",
                                          TRIO + breaker("x1", instance="other") + obj("l1", "Line", instance="other"),
                                          {"data_scope": ["eq"]}),
    # a reference and a class in another namespace stay whole in VALUE, on pyshacl too
    "value_reference_other_namespace": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:class cim:Bay"),
                                        TRIO + breaker("b4", (CONT, "http://example.org/ns#vl1"))),
    "value_type_other_namespace": ("cim:A a sh:NodeShape ; sh:targetSubjectsOf rdf:type ; "
                                   "sh:property [ sh:path rdf:type ; sh:in ( cim:Breaker cim:Bay ) ] .",
                                   TRIO + obj("t1", "http://other.example/ns#Thing")),
    "target_sparql": (sparql_target(HAS_CONTAINER, NAME_MIN), TRIO),
    "target_sparql_plus_class": (sparql_target(HAS_CONTAINER, f"sh:targetClass cim:Breaker ; {NAME_MIN}"), TRIO),
    "target_sparql_node": (sparql_target(HAS_CONTAINER, "sh:node cim:Named .") + NAMED, TRIO),
    "target_sparql_or": (sparql_target(HAS_CONTAINER, "sh:or ( cim:Named cim:Desc ) .") + NAMED + DESCRIBED, TRIO),
    "target_sparql_sparql_constraint": (sparql_target(HAS_CONTAINER, """sh:property [ sh:path cim:IdentifiedObject.name ;
        sh:sparql [ sh:select 'SELECT $this ?value WHERE { $this $PATH ?value }' ] ] ."""), TRIO),
    "target_class_and_subjects_of": (f"{B} sh:targetSubjectsOf cim:Equipment.EquipmentContainer ; {NAME_MIN}", TRIO),
    # a property shape with its own target, also as a part of a node shape with another title
    "target_on_property_shape": ("cim:P a sh:PropertyShape ; sh:targetClass cim:Breaker ; "
                                 "sh:path cim:IdentifiedObject.name ; sh:minCount 1 .", TRIO),
    "target_on_shared_property_shape": (
        f"cim:P sh:targetClass cim:Breaker ; sh:path cim:Equipment.EquipmentContainer ; sh:maxCount 1 ; sh:class cim:Bay . "
        f'{B} sh:name "Container" ; sh:property cim:P .', TWO_CONTAINERS),
    "target_sparql_on_property_shape": (sparql_target(HAS_CONTAINER, "sh:path cim:IdentifiedObject.name ; sh:minCount 1 .")
                                        .replace("sh:NodeShape", "sh:PropertyShape"), TRIO),
    "target_on_property_shape_sparql": (
        "cim:P sh:targetSubjectsOf cim:IdentifiedObject.name ; sh:path cim:IdentifiedObject.name ; "
        "sh:sparql [ sh:select 'SELECT $this ?value WHERE { $this $PATH ?value }' ] .", TRIO),
    # a target makes the shape: no declared sh:NodeShape
    "target_without_type": (f"cim:X sh:targetClass cim:Breaker ; {NAME_MIN}", TRIO),
    # a shape that is a class is its own target
    "target_implicit_class": (f"cim:Breaker a sh:NodeShape , {CLASS} ; {NAME_MIN}", TRIO),
    "target_implicit_class_inherited": (f"cim:Switch a {CLASS} ; {NAME_MIN}", TRIO),
    "target_implicit_owl_class": (f"cim:Breaker a sh:NodeShape , <http://www.w3.org/2002/07/owl#Class> ; {NAME_MIN}", TRIO),
    # one property shape on a parent and a child node shape: one finding per Breaker
    "shared_property_shape": (SHARED.format(constraint="sh:minCount 1", target="Switch"), TRIO),
    # one property shape under two node shapes with the same target counts each value once
    "shared_property_shape_maxCount": (SHARED.format(constraint="sh:maxCount 1", target="Breaker"), breaker("b1", (NAME, "n"))),
    "shared_property_shape_minCount": (SHARED.format(constraint="sh:minCount 2", target="Breaker"), breaker("b1", (NAME, "n"))),
    "data_scope_target_node": (f"cim:B a sh:NodeShape ; sh:targetNode <urn:uuid:b1> ; {NAME_MIN}",
                               breaker("b1", (NAME, "n")) + [("b1", "Type", "Breaker", "other")], {"data_scope": ["other"]}),
    "data_scope_target_objects_of": (f"cim:B a sh:NodeShape ; sh:targetObjectsOf cim:Equipment.EquipmentContainer ; {NAME_MIN}",
                                     breaker("b1", (CONT, "bay1")) + breaker("b2", (CONT, "bay2"), instance="other"),
                                     {"data_scope": ["other"]}),
    "data_scope_empty": (f"{B} {NAME_MIN}", TRIO, {"data_scope": []}),
    # ── value components, property level ─────────────────────────────────
    "minCount": (prop("sh:path cim:IdentifiedObject.name ; sh:minCount 1"), TRIO),
    "maxCount": (prop("sh:path cim:IdentifiedObject.name ; sh:maxCount 1"),
                 breaker("b1", (NAME, "a"), (NAME, "b")) + breaker("b2", (NAME, "c"))),
    # an ID typed in two instances is one focus, its one name counted once: guards the
    # class-membership join, which multiplies the path rows unless the Type rows are a set
    # (inheritance off: no ancestor rows, the membership is the Type rows alone)
    "count_typed_in_two_instances": (prop("sh:path cim:IdentifiedObject.name ; sh:minCount 2 ; sh:maxCount 1"),
                                     breaker("b1", (NAME, "n")) + [("b1", "Type", "Breaker", "other")],
                                     {"inheritance": False}),
    # a referenced object typed in two instances yields its type once on a ( assoc rdf:type ) path
    "via_type_count_typed_in_two_instances": (
        prop("sh:path ( cim:Equipment.EquipmentContainer rdf:type ) ; sh:minCount 2 ; sh:maxCount 1"),
        breaker("b1", (CONT, "bay1")) + obj("bay1", "Bay") + [("bay1", "Type", "Bay", "other")]),
    # the same triples stated in two instances are one value node each (RDF merge): a Bay and
    # a Breaker repeated in an SSH-like instance count once on every path form
    # a row without a VALUE is no value node (no triple)
    "count_null_value": (prop("sh:path cim:IdentifiedObject.name ; sh:minCount 1 ; sh:maxCount 1"),
                         breaker("b1", (NAME, None)) + breaker("b2", (NAME, "B2"), (NAME, None))),
    "value_checks_null_value": (
        "cim:C a sh:NodeShape ; sh:targetClass cim:Breaker ; "
        "sh:property [ sh:path cim:Switch.kind ; sh:in ( cim:SwitchKind.open ) ] ; "
        'sh:property [ sh:path cim:IdentifiedObject.name ; sh:in ( "B1" ) ; sh:pattern "^B" ; sh:minLength 2 ] ; '
        "sh:property [ sh:path cim:Switch.normalOpen ; sh:datatype xsd:boolean ] .",
        breaker("b1", ("Switch.kind", None), (NAME, None), ("Switch.normalOpen", None))
        + breaker("b2", ("Switch.kind", "SwitchKind.closed"), (NAME, "x"), ("Switch.normalOpen", None))),
    "count_identical_triples_in_two_instances": (
        "cim:C a sh:NodeShape ; sh:targetClass cim:Bay ; "
        "sh:property [ sh:path cim:IdentifiedObject.name ; sh:minCount 2 ; sh:maxCount 1 ] ; "
        "sh:property [ sh:path [ sh:inversePath cim:Equipment.EquipmentContainer ] ; sh:minCount 2 ; sh:maxCount 1 ] . "
        "cim:T a sh:NodeShape ; sh:targetNode cim:Bay ; sh:property [ sh:path [ sh:inversePath rdf:type ] ; "
        "sh:minCount 2 ; sh:maxCount 1 ] . "
        + prop("sh:path ( cim:Equipment.EquipmentContainer rdf:type ) ; sh:minCount 2 ; sh:maxCount 1"),
        [row for instance in ("eq", "ssh")
         for row in obj("bay1", "Bay", (NAME, "Bay 1"), instance=instance)
         + breaker("b1", (CONT, "bay1"), instance=instance)]),
    # the same wrong triple in two instances (twice in the first) is a finding for each; b3's is
    # in one of them, and the absent name and the inverse path's value are one finding each (sub1's
    # own reference to b1, in ssh, is another triple than the b1 → sub1 the inverse path found)
    "wrong_in_two_instances": (
        f"{B} sh:property [ sh:path cim:IdentifiedObject.description ; sh:pattern \"^ok\" ] , "
        "[ sh:path cim:Conductor.length ; sh:datatype xsd:float ] , "
        "[ sh:path cim:Equipment.EquipmentContainer ; sh:class cim:Bay ] , "
        "[ sh:path cim:Switch.kind ; sh:in ( cim:SwitchKind.open ) ] , [ sh:path rdf:type ; sh:in ( cim:Bay ) ] , "
        "[ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] . "
        "cim:C a sh:NodeShape ; sh:targetClass cim:Substation ; "
        "sh:property [ sh:path [ sh:inversePath cim:Equipment.EquipmentContainer ] ; sh:class cim:Bay ] .",
        [row for instance in ("eq", "eq", "ssh")
         for row in breaker("b1", (DESC, "bad"), (LEN, "abc"), (CONT, "sub1"), ("Switch.kind", "SwitchKind.shut"),
                            instance=instance)]
        + breaker("b3", (DESC, "bad"), instance="ssh") + obj("sub1", "Substation")
        + [("sub1", CONT, "b1", "ssh")]),
    # "1" is the lexicalForm allowance
    "datatype_float": (prop("sh:path cim:Conductor.length ; sh:datatype xsd:float"),
                       breaker("b1", (LEN, "10.5")) + breaker("b2", (LEN, "abc")) + breaker("b3", (LEN, "1"))),
    "datatype_integer": (prop("sh:path cim:TransformerEnd.endNumber ; sh:datatype xsd:integer"),
                         breaker("b1", ("TransformerEnd.endNumber", "1")) + breaker("b2", ("TransformerEnd.endNumber", "1.5"))),
    # well-formed values only: rdflib loads an ill-formed boolean as false, a VALUE that is not in the data
    "datatype_boolean": (prop("sh:path cim:Switch.normalOpen ; sh:datatype xsd:boolean"),
                         breaker("b1", ("Switch.normalOpen", "true")) + breaker("b2", ("Switch.normalOpen", "false"))
                         + breaker("b3", ("Switch.normalOpen", "1"))),
    # kept out: rdflib accepts "PT", "P1DT", "P1W", "12:00", "T12:00:00" (the engines reject them)
    # and rejects "25:00:00" (the engines check the form, not the field ranges, as for dateTime)
    "datatype_duration": (prop("sh:path cim:Switch.switchOnDuration ; sh:datatype xsd:duration"),
                          [row for n, value in enumerate(("PT15M", "-P1D", "P1Y2M3DT4H5M6.5S", "15M", "P", "PT.5S"))
                           for row in breaker(f"b{n}", ("Switch.switchOnDuration", value))]),
    "datatype_time": (prop("sh:path cim:Switch.switchOnTime ; sh:datatype xsd:time"),
                      [row for n, value in enumerate(("12:00:00", "12:00:00.5", "12:00:00+02:00", "abc", "12:00:00."))
                       for row in breaker(f"b{n}", ("Switch.switchOnTime", value))]),
    "class": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:class cim:Bay"), TRIO),
    "class_inherited": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:class cim:EquipmentContainer"),
                        TRIO + breaker("b4", (CONT, "b1"))),
    "minInclusive": (prop("sh:path cim:Conductor.length ; sh:minInclusive 0.0"),
                     breaker("b1", (LEN, "-5.0")) + breaker("b2", (LEN, "0.0")) + breaker("b3", (LEN, "3.0"))),
    "maxInclusive": (prop("sh:path cim:Conductor.length ; sh:maxInclusive 1.0"),
                     breaker("b1", (LEN, "-5.0")) + breaker("b2", (LEN, "1.0")) + breaker("b3", (LEN, "3.0"))),
    "minExclusive": (prop("sh:path cim:Conductor.length ; sh:minExclusive 0.0"),
                     breaker("b1", (LEN, "-5.0")) + breaker("b2", (LEN, "0.0")) + breaker("b3", (LEN, "3.0"))),
    "maxExclusive": (prop("sh:path cim:Conductor.length ; sh:maxExclusive 1.0"),
                     breaker("b1", (LEN, "-5.0")) + breaker("b2", (LEN, "1.0")) + breaker("b3", (LEN, "3.0"))),
    "range_non_numeric": (prop("sh:path cim:Conductor.length ; sh:minInclusive 0.0"),
                          breaker("b1", (LEN, "abc")) + breaker("b2", (LEN, "3.0"))),
    "range_non_numeric_max": (prop("sh:path cim:Conductor.length ; sh:maxInclusive 1.0"),
                              breaker("b1", (LEN, "abc")) + breaker("b2", (LEN, "3.0")) + breaker("b3", (LEN, "0.5"))),
    **{f"range_date_{term}": (prop(f"sh:path cim:{DATE} ; sh:{term} {ON}"), DATES) for term in RANGES},
    **{f"range_dateTime_zoned_{term}": (prop(f"sh:path cim:{WHEN} ; sh:{term} {AT_Z}"), ZONED) for term in RANGES},
    **{f"range_dateTime_local_{term}": (prop(f"sh:path cim:{WHEN} ; sh:{term} {AT}"), LOCAL) for term in RANGES},
    # a number beyond the range of a float
    **{f"range_beyond_float_{term}": (prop(f"sh:path cim:{END} ; sh:{term} {'9' * 400}"), valued(END, "1", "2")) for term in RANGES},
    "in_integer_beyond_float": (prop(f"sh:path cim:{END} ; sh:in ( 1 {'9' * 400} )"), valued(END, "1", "2", "9" * 400, "INF")),
    "range_date_zoned_bound": (prop(f'sh:path cim:{DATE} ; sh:minInclusive "2020-06-01+02:00"^^xsd:date'), DATES),
    "range_dateTime_offset_bound": (prop(f'sh:path cim:{WHEN} ; sh:minInclusive "2020-06-01T14:00:00+02:00"^^xsd:dateTime'),
                                    ZONED),
    "range_dateTime_fraction_bound": (prop(f'sh:path cim:{WHEN} ; sh:maxExclusive "2020-06-01T12:00:00.5Z"^^xsd:dateTime'),
                                      ZONED),
    # a date and a dateTime never compare, either way round
    "range_date_value_dateTime_bound": (prop(f"sh:path cim:{DATE} ; sh:minInclusive {AT_Z}"),
                                        valued(DATE, "2020-05-31", "2020-06-01", "2020-06-02")),
    "range_dateTime_value_date_bound": (prop(f"sh:path cim:{WHEN} ; sh:maxInclusive {ON}"),
                                        valued(WHEN, "2020-05-31T12:00:00Z", "2020-06-01T00:00:00", "2020-06-02T12:00:00Z")),
    # nested members compare the same way (the pandas builders, on every engine)
    "range_date_in_or": (prop(f'sh:path cim:{DATE} ; sh:or ( [ sh:minInclusive {ON} ] [ sh:maxInclusive "2000-01-01"^^xsd:date ] )'),
                         valued(DATE, "1999-01-01", "2010-01-01", "2021-01-01", "abc")),
    "range_dateTime_in_and": (prop(f'sh:path cim:{WHEN} ; sh:and ( [ sh:minInclusive {AT_Z} ] '
                                   f'[ sh:maxExclusive "2020-06-02T00:00:00+02:00"^^xsd:dateTime ] )'), ZONED),
    "range_date_in_not": (f"{B} sh:not [ sh:path cim:{DATE} ; sh:minExclusive {ON} ] .", DATES),
    # accepted divergences (XFAIL): rdflib reads a dateTime text as an xsd:date and a date
    # text as an xsd:dateTime midnight; pyshacl types a value from the schema, so an
    # xsd:string never compares; it reads no xsd:dateTimeStamp value
    "range_date_dateTime_text": (prop(f"sh:path cim:{DATE} ; sh:minInclusive {ON}"), valued(DATE, "2020-06-02T00:00:00")),
    "range_dateTime_date_text": (prop(f"sh:path cim:{WHEN} ; sh:minInclusive {AT}"), valued(WHEN, "2020-06-02")),
    "range_date_on_string": (prop(f"sh:path cim:IdentifiedObject.description ; sh:minInclusive {ON}"),
                             valued(DESC, "2020-05-31", "2020-06-02")),
    "range_dateTimeStamp_bound": (prop(f'sh:path cim:{WHEN} ; sh:minInclusive "2020-06-01T12:00:00Z"^^xsd:dateTimeStamp'),
                                  valued(WHEN, "2020-06-01T11:00:00Z", "2020-06-01T13:00:00Z")),
    "pattern": (prop('sh:path cim:IdentifiedObject.name ; sh:pattern "^B"'),
                breaker("b1", (NAME, "B1")) + breaker("b2", (NAME, "xB")) + breaker("b3", (NAME, "x"))),
    "pattern_flags": (prop('sh:path cim:IdentifiedObject.name ; sh:pattern "^b" ; sh:flags "i"'),
                      breaker("b1", (NAME, "B1")) + breaker("b2", (NAME, "x"))),
    "minLength": (prop("sh:path cim:IdentifiedObject.name ; sh:minLength 2"),
                  breaker("b1", (NAME, "B1")) + breaker("b2", (NAME, "x"))),
    "maxLength": (prop("sh:path cim:IdentifiedObject.name ; sh:maxLength 2"),
                  breaker("b1", (NAME, "B1")) + breaker("b2", (NAME, "long"))),
    "nodeKind_iri": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:nodeKind sh:IRI"), TRIO),
    "nodeKind_literal": (prop("sh:path cim:IdentifiedObject.name ; sh:nodeKind sh:Literal"), TRIO),
    "nodeKind_literal_on_association": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:nodeKind sh:Literal"), TRIO),
    # no VALUE is a blank node: the kinds that allow one besides IRIs or literals ask for the other
    "nodeKind_blank_or_iri": (prop("sh:path cim:IdentifiedObject.name ; sh:nodeKind sh:BlankNodeOrIRI"), TRIO),
    "nodeKind_blank_or_iri_on_association": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:nodeKind sh:BlankNodeOrIRI"), TRIO),
    "nodeKind_blank_or_literal": (prop("sh:path cim:IdentifiedObject.name ; sh:nodeKind sh:BlankNodeOrLiteral"), TRIO),
    "nodeKind_blank_or_literal_on_association": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:nodeKind sh:BlankNodeOrLiteral"), TRIO),
    "nodeKind_iri_or_literal": (prop("sh:path cim:IdentifiedObject.name ; sh:nodeKind sh:IRIOrLiteral ; sh:minCount 1"), TRIO),
    "nodeKind_iri_or_literal_in_not": (prop("sh:path cim:IdentifiedObject.name ; sh:not [ sh:nodeKind sh:IRIOrLiteral ]"), TRIO),
    "nodeKind_iri_or_literal_in_or": (prop('sh:path cim:IdentifiedObject.name ; sh:or ( [ sh:nodeKind sh:IRIOrLiteral ] [ sh:pattern "^x" ] )'), TRIO),
    "node_level_nodeKind_blank_or_iri": (f"{B} sh:nodeKind sh:BlankNodeOrIRI .", TRIO),
    "node_level_nodeKind_blank_or_literal": (f"{B} sh:nodeKind sh:BlankNodeOrLiteral .", TRIO),
    "node_level_nodeKind_iri_or_literal": (f"{B} sh:nodeKind sh:IRIOrLiteral ; {NAME_MIN}", TRIO),
    "hasValue_literal": (prop('sh:path cim:IdentifiedObject.name ; sh:hasValue "B1"'), TRIO),
    "hasValue_iri": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:hasValue <urn:uuid:bay1>"), TRIO),
    "in_literals": (prop('sh:path cim:IdentifiedObject.name ; sh:in ( "B1" "B2" )'),
                    breaker("b1", (NAME, "B1")) + breaker("b2", (NAME, "other"))),
    # a number on a KEY of a number type is compared as a number, whatever its text; any other value as a text
    # (the values that violate have rdflib's normal text, "3.0", which pyshacl reports)
    "in_number_texts": (prop('sh:path cim:Conductor.length ; sh:in ( "1"^^xsd:float "2.50"^^xsd:float "INF"^^xsd:float )'),
                        valued(LEN, "1", "1.0", "01", "1e0", "2.5", "INF", "3.0", "abc", "")),
    "in_integer_texts": (prop("sh:path cim:TransformerEnd.endNumber ; sh:in ( 1 9007199254740992 )"),
                         valued(END, "1", "01", "+1", "2", "9007199254740992")),
    "in_integer_other_forms": (prop("sh:path cim:TransformerEnd.endNumber ; sh:in ( 1 )"), valued(END, "1", "1.0")),
    "in_integer_above_float": (prop("sh:path cim:TransformerEnd.endNumber ; sh:in ( 9007199254740992 )"), valued(END, "9007199254740993")),
    "in_number_reads_no_text": (prop('sh:path cim:Conductor.length ; sh:in ( "1"^^xsd:float "abc" )'), valued(LEN, "1.0", "2.0")),
    "in_numbers_as_texts": (prop('sh:path cim:IdentifiedObject.name ; sh:in ( "1" )'), valued(NAME, "1", "1.0", "01")),
    "in_number_or": (prop('sh:path cim:Conductor.length ; sh:or ( [ sh:in ( "1"^^xsd:float ) ] [ sh:pattern "^9" ] )'),
                     valued(LEN, "1", "1.0", "2.0", "9.0")),
    "hasValue_number_texts": (prop('sh:path cim:Conductor.length ; sh:hasValue "1"^^xsd:float'),
                              valued(LEN, "1", "1.0", "2.0") + breaker("two", (LEN, "2.0"), (LEN, "1.00")) + breaker("none")),
    "hasValue_integer_texts": (prop("sh:path cim:TransformerEnd.endNumber ; sh:hasValue 1"), valued(END, "1", "01", "2")),
    "node_level_in_number_texts": ('cim:O a sh:NodeShape ; sh:targetObjectsOf cim:Conductor.length ; sh:in ( "1"^^xsd:float ) .',
                                   valued(LEN, "1", "2.0")),
    "node_level_hasValue_number_texts": ('cim:O a sh:NodeShape ; sh:targetObjectsOf cim:Conductor.length ; sh:hasValue "1"^^xsd:float .',
                                         valued(LEN, "1", "2.0")),
    "in_number_target_subjects_of": ("cim:O a sh:NodeShape ; sh:targetSubjectsOf cim:Conductor.length ; sh:property "
                                     '[ sh:path cim:Conductor.length ; sh:in ( "1"^^xsd:float ) ] .', valued(LEN, "1", "2.0")),
    "in_number_on_path_sequence": (prop("sh:path ( cim:Equipment.EquipmentContainer cim:Conductor.length ) ; "
                                        'sh:in ( "1"^^xsd:float ) ; sh:hasValue "1"^^xsd:float'),
                                   breaker("b1", (CONT, "bay1")) + breaker("b2", (CONT, "bay2")) + obj("bay1", "Bay", (LEN, "1"))
                                   + obj("bay2", "Bay", (LEN, "2.0"))),
    # a literal that looks like an ID form is compared as it is
    "in_literals_like_ids": (prop('sh:path cim:IdentifiedObject.name ; sh:in ( "#1" "_2" "ok" )'),
                             breaker("b1", (NAME, "#1")) + breaker("b2", (NAME, "_2")) + breaker("b3", (NAME, "1"))
                             + breaker("b4", (NAME, "2")) + breaker("b5", (NAME, "ok"))),
    "in_enum": (prop("sh:path cim:Switch.kind ; sh:in ( cim:SwitchKind.open )"),
                breaker("b1", ("Switch.kind", "SwitchKind.open")) + breaker("b2", ("Switch.kind", "SwitchKind.closed"))),
    # a "/"-only IRI stays whole, member and VALUE
    "in_enum_slash_iri": (prop("sh:path cim:Switch.kind ; sh:in ( <http://example.org/kinds/a> )"),
                          breaker("b1", ("Switch.kind", "http://example.org/kinds/a"))
                          + breaker("b2", ("Switch.kind", "http://example.org/kinds/b"))),
    "in_empty": (prop("sh:path cim:IdentifiedObject.name ; sh:in ()"), TRIO),
    # patterns only Python's regex reads; every engine evaluates them
    **{f"pattern_{name}": (prop(f'sh:path cim:IdentifiedObject.name ; sh:pattern "{pattern}"'),
                           valued(NAME, "AB", "BB", "xx", "ab"))
       for name, pattern in {"lookahead": "^(?!A)", "lookbehind": "(?<=A)B", "backreference": r"^(.)\\1$",
                             "named_backreference": "^(?P<a>.)(?P=a)$", "end_of_text": r"B\\Z"}.items()},
    "equals": (prop("sh:path cim:IdentifiedObject.name ; sh:equals cim:IdentifiedObject.description"),
               breaker("b1", (NAME, "x"), (DESC, "x")) + breaker("b2", (NAME, "x"), (DESC, "y")) + breaker("b3", (NAME, "x"))),
    "disjoint": (prop("sh:path cim:IdentifiedObject.name ; sh:disjoint cim:IdentifiedObject.description"),
                 breaker("b1", (NAME, "x"), (DESC, "x")) + breaker("b2", (NAME, "x"), (DESC, "y"))),
    "lessThan": (prop("sh:path cim:Conductor.length ; sh:lessThan cim:Switch.ratedCurrent"),
                 breaker("b1", (LEN, "1.0"), (CUR, "2.0")) + breaker("b2", (LEN, "2.0"), (CUR, "2.0"))
                 + breaker("b3", (LEN, "3.0"), (CUR, "2.0"))),
    "lessThanOrEquals": (prop("sh:path cim:Conductor.length ; sh:lessThanOrEquals cim:Switch.ratedCurrent"),
                         breaker("b1", (LEN, "1.0"), (CUR, "2.0")) + breaker("b2", (LEN, "2.0"), (CUR, "2.0"))
                         + breaker("b3", (LEN, "3.0"), (CUR, "2.0"))),
    **{f"pair_date_{term}": (prop(f"sh:path cim:{DATE} ; sh:{term} cim:{DATE2}"), DATE_PAIRS) for term in PAIRS},
    **{f"pair_dateTime_zoned_{term}": (prop(f"sh:path cim:{WHEN} ; sh:{term} cim:{WHEN2}"), ZONED_PAIRS) for term in PAIRS},
    **{f"pair_dateTime_local_{term}": (prop(f"sh:path cim:{WHEN} ; sh:{term} cim:{WHEN2}"), LOCAL_PAIRS) for term in PAIRS},
    # a zoned dateTime does not compare with an unzoned one
    "pair_dateTime_zoned_unzoned": (prop(f"sh:path cim:{WHEN} ; sh:lessThan cim:{WHEN2}"),
                                    paired(WHEN, WHEN2, ("2020-01-01T10:00:00Z", "2020-01-05T10:00:00"),
                                           ("2020-01-05T10:00:00Z", "2020-01-01T10:00:00"))),
    # a path value that is not a date or dateTime violates
    "pair_junk": (f"{B} sh:property [ sh:path cim:{DATE} ; sh:lessThan cim:{DATE2} ] , "
                  f"[ sh:path cim:{WHEN} ; sh:lessThan cim:{WHEN2} ] .",
                  paired(DATE, DATE2, ("abc", "2020-01-01")) + breaker("b9", (WHEN, "abc"), (WHEN2, "2020-01-01T00:00:00Z"))),
    "pair_date_multi_valued": (prop(f"sh:path cim:{DATE} ; sh:lessThan cim:{DATE2}"), MULTI_PAIRS),
    "pair_date_missing_other": (prop(f"sh:path cim:{DATE} ; sh:lessThan cim:{DATE2}"),
                                paired(DATE, DATE2, ("2020-01-01", None), (None, "2020-01-01"), ("2020-03-01", "2020-02-01"))),
    # nested members compare the same way (the pandas builders, on every engine)
    "pair_date_in_or": (f"{B} sh:or ( [ sh:path cim:{DATE} ; sh:lessThan cim:{DATE2} ] [ sh:path cim:{DATE} ; sh:maxCount 0 ] ) .",
                        DATE_PAIRS + breaker("b9", (DATE2, "2020-01-01"))),
    "pair_date_in_not": (f"{B} sh:not [ sh:path cim:{DATE} ; sh:lessThanOrEquals cim:{DATE2} ] .", DATE_PAIRS),
    # operands in different spaces never compare: every pair violates
    "pair_number_date": (prop(f"sh:path cim:{LEN} ; sh:lessThan cim:{DATE}"), paired(LEN, DATE, ("1.0", "2020-01-01"))),
    "pair_string_number": (prop(f"sh:path cim:{DESC} ; sh:lessThan cim:{LEN}"), paired(DESC, LEN, ("1", "2"), ("3", "2"))),
    # numbers: an xsd:float against an xsd:integer; untyped operands compare as numbers
    "pair_number_integer": (prop(f"sh:path cim:{LEN} ; sh:lessThan cim:{END}"),
                            paired(LEN, END, ("9.5", "10"), ("10.5", "10"), ("10", "10"))),
    "pair_number_no_schema": (prop(f"sh:path cim:{LEN} ; sh:lessThanOrEquals cim:{CUR}"),
                              paired(LEN, CUR, ("1.0", "2.0"), ("2.0", "2.0"), ("3.0", "2.0")), NO_SCHEMA),
    # divergences from pyshacl (XFAIL): it reports nothing for an unzoned dateTime against a
    # zoned one, a date against a dateTime, most ill-typed values; it reads an untyped value as
    # xsd:string (never compared with a date) and compares strings as text
    "pair_dateTime_unzoned_zoned": (prop(f"sh:path cim:{WHEN} ; sh:lessThan cim:{WHEN2}"),
                                    paired(WHEN, WHEN2, ("2020-01-01T10:00:00", "2020-01-05T10:00:00Z"),
                                           ("2020-01-05T10:00:00", "2020-01-01T10:00:00Z"))),
    "pair_date_dateTime": (prop(f"sh:path cim:{DATE} ; sh:lessThan cim:{WHEN}"),
                           paired(DATE, WHEN, ("2020-01-01", "2020-02-01T00:00:00Z"), ("2020-03-01", "2020-02-01T00:00:00Z"))),
    "pair_date_ill_typed": (prop(f"sh:path cim:{DATE} ; sh:lessThan cim:{DATE2}"),
                            paired(DATE, DATE2, ("2020-02-30", "2020-03-01"), ("", "2020-01-01"), ("2020-01-01", "abc"))),
    "pair_number_ill_typed": (prop(f"sh:path cim:{LEN} ; sh:lessThan cim:{END}"), paired(LEN, END, ("abc", "10"))),
    "pair_date_one_side_typed": (prop(f"sh:path cim:{DATE} ; sh:lessThan cim:{UNTYPED}"),
                                 paired(DATE, UNTYPED, ("2020-01-01", "2020-02-01"), ("2020-03-01", "2020-02-01"))),
    "pair_date_shape_datatype": (prop(f"sh:path cim:{UNTYPED} ; sh:datatype xsd:date ; sh:lessThan cim:{DATE2}"),
                                 paired(UNTYPED, DATE2, ("2020-01-01", "2020-02-01"), ("2020-03-01", "2020-02-01"))),
    "pair_number_no_schema_text": (prop(f"sh:path cim:{LEN} ; sh:lessThan cim:{CUR}"), paired(LEN, CUR, ("9", "10")), NO_SCHEMA),
    "pair_strings": (prop(f"sh:path cim:{NAME} ; sh:lessThan cim:{DESC}"), paired(NAME, DESC, ("9", "10"), ("a", "b"))),
    "closed": (f"{B} sh:closed true ; sh:ignoredProperties ( rdf:type ) ; sh:property [ sh:path cim:IdentifiedObject.name ] .", TRIO),
    # every sh:ignoredProperties list counts: bay1's name and description are both allowed
    "closed_two_ignored_lists": ("cim:C a sh:NodeShape ; sh:targetClass cim:Bay ; sh:closed true ; sh:ignoredProperties "
                                 "( rdf:type cim:IdentifiedObject.name ), ( rdf:type cim:IdentifiedObject.description ) .",
                                 TRIO + [("bay1", DESC, "bd", "eq")]),
    "sparql_constraint": (prop("""sh:path cim:IdentifiedObject.name ;
        sh:sparql [ sh:select 'SELECT $this ?value WHERE { $this $PATH ?value . FILTER (str(?value) = "B1") }' ]"""), TRIO),
    "sparql_constraint_message": (prop("""sh:path cim:IdentifiedObject.name ;
        sh:sparql [ sh:message "no B1" ;
                    sh:select 'SELECT $this ?value WHERE { $this $PATH ?value . FILTER (str(?value) = "B1") }' ]"""), TRIO),
    # the APL ClassCount form: one solution per class, told apart by ?class in the message only
    "sparql_constraint_message_variables": (
        "cim:C a sh:NodeShape ; sh:targetClass cim:Bay ; sh:property [ sh:path rdf:type ; sh:severity sh:Info ; " + COUNT_CLASSES,
        TRIO + breaker("b4") + breaker("b5") + obj("vl1", "VoltageLevel") + obj("vl2", "VoltageLevel")
        + obj("l1", "Line") + obj("l2", "Line") + obj("t1", "Terminal") + obj("j1", "Junction") + obj("bs1", "BusbarSection")
        + obj("g1", "GeographicalRegion")),
    # a solution without ?value: the focus node on a node shape, the placeholder as written on a property shape
    "sparql_constraint_message_unbound_value": (
        """cim:N a sh:NodeShape ; sh:targetClass cim:Breaker ; sh:sparql [ sh:prefixes cim: ; sh:message "v={?value} n={?n}" ;
            sh:select "SELECT $this ?value ?n WHERE { $this rdf:type ?t . OPTIONAL { $this cim:IdentifiedObject.name ?n } OPTIONAL { $this cim:IdentifiedObject.description ?value } }" ] .
        cim:M a sh:NodeShape ; sh:targetClass cim:Bay ; sh:sparql [ sh:prefixes cim: ; sh:message "v={?value} c={?c}" ;
            sh:select "SELECT $this ?c WHERE { $this rdf:type ?c }" ] .
        cim:P a sh:NodeShape ; sh:targetClass cim:Substation ; sh:property [ sh:path cim:IdentifiedObject.name ;
            sh:sparql [ sh:prefixes cim: ; sh:message "v={?value} c={?c}" ; sh:select "SELECT $this ?c WHERE { $this rdf:type ?c }" ] ] .""",
        TRIO),
    # the ?value of a check on rdf:type is whatever the query binds: a class, a node
    "sparql_constraint_type_values": (prop("sh:path rdf:type ; sh:sparql [ sh:prefixes cim: ; sh:select "
                                           "'SELECT $this ?value WHERE { { $this $PATH ?value } UNION "
                                           "{ $this cim:Equipment.EquipmentContainer ?value } }' ]"), TRIO),
    # a literal ?value keeps its text and stays a literal, also when it reads as a node or an IRI
    "sparql_constraint_literal_values": (prop("sh:path cim:IdentifiedObject.description ; sh:sparql [ sh:prefixes cim: ; "
                                              "sh:select 'SELECT $this ?value WHERE { $this $PATH ?value }' ]"),
                                         breaker("b1", (DESC, "urn:uuid:b1")) + breaker("b2", (DESC, "http://example.org/x#y"))
                                         + breaker("b3", (DESC, "d"))),
    # the class Breaker and the literal "Breaker" are two values of one solution set
    "sparql_constraint_same_text_two_kinds": (prop("sh:path rdf:type ; sh:sparql [ sh:prefixes cim: ; sh:select "
                                                   "'SELECT $this ?value WHERE { { $this rdf:type ?value } UNION "
                                                   "{ $this rdf:type ?t . BIND(\"Breaker\" AS ?value) } }' ]"),
                                              breaker("b1")),
    "sparql_constraint_node_level": (f"{B} sh:sparql [ sh:prefixes cim: ; "
                                     "sh:select 'SELECT $this WHERE { $this cim:IdentifiedObject.name ?n }' ] .", TRIO),
    # an OPTIONAL / BIND opening the group sees each focus node: b2 and b3 have no name, b1 has
    "sparql_constraint_optional_first": (f"{B} sh:sparql [ sh:prefixes cim: ; sh:select "
                                         "'SELECT $this WHERE { OPTIONAL { $this cim:IdentifiedObject.name ?v } "
                                         "FILTER (!bound(?v)) }' ] .", TRIO),
    "sparql_constraint_bind_exists_first": (f"{B} sh:sparql [ sh:prefixes cim: ; sh:select "
                                            "'SELECT $this WHERE { BIND (EXISTS { $this cim:IdentifiedObject.name ?n } "
                                            "AS ?named) FILTER (!?named) }' ] .", TRIO),
    # ── paths ────────────────────────────────────────────────────────────
    "path_inverse": ("cim:C a sh:NodeShape ; sh:targetClass cim:Bay, cim:Substation ; "
                     "sh:property [ sh:path [ sh:inversePath cim:Equipment.EquipmentContainer ] ; sh:minCount 2 ] .", TRIO),
    "path_inverse_class": ("cim:C a sh:NodeShape ; sh:targetClass cim:Bay ; "
                           "sh:property [ sh:path [ sh:inversePath cim:Equipment.EquipmentContainer ] ; sh:class cim:Switch ] .",
                           TRIO + obj("x1", "Bay", (CONT, "bay1"))),
    # the value nodes of an inverse rdf:type / enumeration path are the instances
    "path_inverse_type_class": ("cim:V a sh:NodeShape ; sh:targetNode cim:Bay ; "
                                "sh:property [ sh:path [ sh:inversePath rdf:type ] ; sh:class cim:Substation ] .", TRIO),
    "path_inverse_enum_class": ("cim:V a sh:NodeShape ; sh:targetNode cim:SwitchKind.breaker ; "
                                "sh:property [ sh:path [ sh:inversePath cim:Switch.kind ] ; sh:class cim:Bay ] .",
                                TRIO + [("b1", "Switch.kind", "SwitchKind.breaker", "eq")]),
    # forward and inverse rules on one KEY in one component: the container's count and the breaker's
    "path_inverse_and_forward_maxCount": ("cim:C a sh:NodeShape ; sh:targetClass cim:Bay, cim:Substation ; "
                                          "sh:property [ sh:path [ sh:inversePath cim:Equipment.EquipmentContainer ] ; "
                                          "sh:maxCount 1 ] . " + prop("sh:path cim:Equipment.EquipmentContainer ; sh:maxCount 1"),
                                          TRIO + breaker("b4", (CONT, "bay1"), (CONT, "sub1"))),
    "path_via_type": (prop("sh:path ( cim:Equipment.EquipmentContainer rdf:type ) ; sh:in ( cim:Bay )"), TRIO),
    # a referenced object with two Type rows (a stub typed by its parent class beside the concrete
    # class) is two value nodes: each type not allowed is a finding of its own
    "path_via_type_two_types": (prop("sh:path ( cim:Equipment.EquipmentContainer rdf:type ) ; sh:in ( cim:VoltageLevel )"),
                                TRIO + [("bay1", "Type", "EquipmentContainer", "eq")]),
    # a class member in another namespace than the schema's for that name (the NC lists name
    # cim16: / cim17: classes, the data a third CIM namespace): the engines match it by name
    "path_via_type_in_other_namespace": (
        prop("sh:path ( cim:Equipment.EquipmentContainer rdf:type ) ; "
             "sh:in ( <http://iec.ch/TC57/2013/CIM-schema-cim16#Bay> cim:Substation )"), TRIO),
    # a string literal member is no IRI, also when its text reads as one: no class matches it
    "in_literal_reading_as_iri": (prop(f"sh:path rdf:type ; sh:in ( '{CIM}Breaker' )"), TRIO),
    "has_value_literal_reading_as_iri": (prop(f"sh:path rdf:type ; sh:hasValue '{CIM}Breaker'"), TRIO),
    "in_enum_other_namespace": (prop("sh:path cim:Switch.kind ; sh:in ( <http://example.org/other#SwitchKind.breaker> )"),
                                TRIO + [("b1", "Switch.kind", "SwitchKind.breaker", "eq")]),
    "has_value_class_other_namespace": (prop("sh:path rdf:type ; sh:hasValue <http://example.org/other#Breaker>"), TRIO),
    # a referenced object without a Type row yields no value node
    "path_via_type_untyped_minCount": (prop("sh:path ( cim:Equipment.EquipmentContainer rdf:type ) ; sh:minCount 1"),
                                       TRIO + breaker("b4", (CONT, "ghost"))),
    # the ENTSO-E profiles' form: one property in several CIM namespaces is one KEY
    "path_alternative_same_key": ("cim:C a sh:NodeShape ; sh:targetClass cim:Bay, cim:Substation ; sh:property [ sh:path "
                                  "[ sh:alternativePath ( [ sh:inversePath cim:Equipment.EquipmentContainer ] [ sh:inversePath "
                                  "<http://iec.ch/TC57/2013/CIM-schema-cim16#Equipment.EquipmentContainer> ] ) ] ; "
                                  "sh:minCount 2 ] .", TRIO),
    # several steps: from VALUE to ID, one KEY after the other
    "path_sequence": (prop(f"sh:path {CONTAINER_NAME} ; sh:minCount 1"), TRIO),
    "path_sequence_three_steps": (prop("sh:path ( cim:Equipment.EquipmentContainer cim:Bay.VoltageLevel rdf:type ) ; "
                                       "sh:in ( cim:VoltageLevel )"), TRIO + [("bay1", "Bay.VoltageLevel", "sub1", "eq")]),
    "path_sequence_pattern": (prop(f'sh:path {CONTAINER_NAME} ; sh:pattern "^Sub" ; sh:nodeKind sh:IRI'), TRIO),
    "path_sequence_datatype": (prop("sh:path ( cim:Equipment.EquipmentContainer cim:Conductor.length ) ; sh:datatype xsd:float"),
                               TRIO + [("bay1", LEN, "long", "eq"), ("sub1", LEN, "1.5", "eq")]),
    "path_sequence_minInclusive": (prop("sh:path ( cim:Equipment.EquipmentContainer cim:Conductor.length ) ; sh:minInclusive 2"),
                                   TRIO + [("bay1", LEN, "2.5", "eq"), ("sub1", LEN, "1.5", "eq")]),
    "path_sequence_class": (prop("sh:path ( cim:Equipment.EquipmentContainer cim:Equipment.EquipmentContainer ) ; "
                                 "sh:class cim:Bay ; sh:nodeKind sh:Literal"), RING + breaker("b4", (CONT, "b5")) + breaker("b5", (CONT, "bay1")) + CONTAINERS),
    "path_sequence_equals": (prop(f"sh:path {CONTAINER_NAME} ; sh:equals cim:IdentifiedObject.name"),
                             TRIO + breaker("b4", (NAME, "Bay 1"), (CONT, "bay1"))),
    # a value found on two ways is one value node, two values are two
    "path_sequence_maxCount": (prop(f"sh:path {CONTAINER_NAME} ; sh:maxCount 1"),
                               CONTAINERS + obj("bay2", "Bay", (NAME, "Bay 1")) + obj("bay3", "Bay", (NAME, "Bay 3"))
                               + breaker("b1", (CONT, "bay1"), (CONT, "bay2")) + breaker("b2", (CONT, "bay1"), (CONT, "bay3"))),
    "path_sequence_stated_in_two_instances": (prop(f"sh:path {CONTAINER_NAME} ; sh:maxCount 1 ; sh:pattern '^Sub'"),
                                              TRIO + [(*row[:3], "ssh") for row in TRIO]),
    "path_sequence_sh_node": (prop("sh:path ( cim:Equipment.EquipmentContainer cim:Bay.VoltageLevel ) ; sh:node cim:Named")
                              + " " + NAMED, TRIO + [("bay1", "Bay.VoltageLevel", "sub1", "eq")]),
    "path_sequence_in_sh_or": (f"{B} sh:or ( [ sh:path {CONTAINER_NAME} ; sh:minCount 1 ] "
                               "[ sh:path cim:IdentifiedObject.description ; sh:minCount 1 ] ) .", TRIO),
    "path_sequence_sparql": (prop(f"sh:path {CONTAINER_NAME} ; sh:sparql [ sh:select "
                                  "'SELECT $this ?value WHERE { $this $PATH ?value }' ]"), TRIO),
    "path_sequence_from_nested_property": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:property [ "
                                                f"sh:path ( [ sh:inversePath cim:Equipment.EquipmentContainer ] cim:IdentifiedObject.name ) ; "
                                                "sh:minCount 1 ]"), TRIO),
    # an Attribute's VALUE is no object: without a schema the step is followed and finds nothing
    "path_sequence_from_literal": (prop("sh:path ( cim:IdentifiedObject.name cim:IdentifiedObject.description ) ; sh:minCount 1"),
                                   TRIO, NO_SCHEMA),
    # the breakers of a container by name, and the other breakers of a breaker's container
    "path_inverse_then_name": ("cim:C a sh:NodeShape ; sh:targetClass cim:Bay, cim:Substation ; sh:property [ sh:path "
                               "( [ sh:inversePath cim:Equipment.EquipmentContainer ] cim:IdentifiedObject.name ) ; "
                               "sh:minCount 1 ; sh:pattern '^C' ] .", TRIO),
    "path_sequence_then_inverse": (prop("sh:path ( cim:Equipment.EquipmentContainer [ sh:inversePath cim:Equipment.EquipmentContainer ] ) ; "
                                        "sh:maxCount 1"), TRIO + breaker("b4", (CONT, "bay1"))),
    # the inverse of a sequence is its steps backwards: from the class to the breakers in its instances
    "path_inverse_of_sequence": ("cim:C a sh:NodeShape ; sh:targetClass cim:Bay ; sh:targetNode cim:Substation ; sh:property [ "
                                 "sh:path [ sh:inversePath ( cim:Equipment.EquipmentContainer rdf:type ) ] ; sh:minCount 1 ; "
                                 "sh:maxCount 1 ] .", TRIO + breaker("b4", (CONT, "sub1"))),
    "path_sequence_of_inverses": ("cim:C a sh:NodeShape ; sh:targetClass cim:Bay ; sh:targetNode cim:Substation ; sh:property [ "
                                  "sh:path ( [ sh:inversePath rdf:type ] [ sh:inversePath cim:Equipment.EquipmentContainer ] ) ; "
                                  "sh:minCount 1 ; sh:maxCount 1 ] .", TRIO + breaker("b4", (CONT, "sub1"))),
    # alternatives: the values of every one, a value of both once (b4 has two values, b5 one)
    "path_alternative_minCount": (prop(f"sh:path {NAME_OR_DESC} ; sh:minCount 1"), TRIO),
    "path_alternative_maxCount": (prop(f"sh:path {NAME_OR_DESC} ; sh:maxCount 1"),
                                  TRIO + breaker("b4", (NAME, "x"), (DESC, "y")) + breaker("b5", (NAME, "x"), (DESC, "x"))),
    "path_alternative_inverse": ("cim:C a sh:NodeShape ; sh:targetClass cim:Bay ; sh:property [ sh:path [ sh:alternativePath "
                                 "( [ sh:inversePath cim:Equipment.EquipmentContainer ] cim:Bay.VoltageLevel ) ] ; sh:minCount 3 ] .",
                                 TRIO + [("bay1", "Bay.VoltageLevel", "sub1", "eq")]),
    # two ways that end in one KEY: every rule runs
    "path_alternative_one_end": (prop("sh:path ( [ sh:alternativePath ( cim:Equipment.EquipmentContainer cim:Bay.VoltageLevel ) ] "
                                      "cim:IdentifiedObject.name ) ; sh:pattern '^Sub' ; sh:minCount 1 ; sh:nodeKind sh:IRI"),
                                 TRIO + [("b2", "Bay.VoltageLevel", "bay1", "eq")]),
    # the alternatives end in a class and in an object
    "path_alternative_different_ends": (prop("sh:path [ sh:alternativePath ( ( cim:Equipment.EquipmentContainer rdf:type ) "
                                             "cim:Equipment.EquipmentContainer ) ] ; sh:minCount 3"), TRIO),
    "path_alternative_in_sequence": (prop(f"sh:path ( cim:Equipment.EquipmentContainer {NAME_OR_DESC} ) ; sh:minCount 1"),
                                     TRIO + breaker("b4", (CONT, "sub2")) + obj("sub2", "Substation", (DESC, "d"))),
    "path_alternative_sh_not": (f"{B} sh:not [ sh:path {NAME_OR_DESC} ; sh:minCount 1 ] .", TRIO),
    "path_alternative_sparql": (prop(f"sh:path {NAME_OR_DESC} ; sh:sparql [ sh:select "
                                     "'SELECT $this ?value WHERE { $this $PATH ?value }' ]"), TRIO),
    # sh:closed allows the KEY of a property shape whose path is this KEY alone
    "path_sequence_in_closed": (f"{B} sh:closed true ; sh:ignoredProperties ( rdf:type cim:IdentifiedObject.name ) ; sh:property "
                                "[ sh:path ( cim:Equipment.EquipmentContainer rdf:type ) ; sh:minCount 1 ] , "
                                "[ sh:path cim:IdentifiedObject.description ; sh:maxCount 1 ] .", TRIO),
    # a name that only one object has: over the name and back
    "path_unique_name": (prop("sh:path ( cim:IdentifiedObject.name [ sh:inversePath cim:IdentifiedObject.name ] ) ; sh:maxCount 1"),
                         breaker("b1", (NAME, "x")) + breaker("b2", (NAME, "x")) + breaker("b3", (NAME, "y"))),
    "path_unique_name_of_targets": ("cim:C a sh:NodeShape ; sh:targetObjectsOf cim:IdentifiedObject.name ; sh:property [ "
                                    "sh:path [ sh:inversePath cim:IdentifiedObject.name ] ; sh:maxCount 1 ] .",
                                    breaker("b1", (NAME, "x")) + breaker("b2", (NAME, "x")) + breaker("b3", (NAME, "y"))),
    # the last KEY's schema type decides how a pair compares: dates, not numbers
    "path_sequence_lessThan": (prop("sh:path ( cim:Equipment.EquipmentContainer cim:Switch.installationDate ) ; "
                                    "sh:lessThan cim:Switch.retiredDate"),
                               breaker("b1", (CONT, "b2"), (DATE2, "2020-02-01")) + breaker("b2", (DATE, "2020-01-01"))
                               + breaker("b3", (CONT, "b2"), (DATE2, "2019-02-01"))),
    # the class has an ID prefix: the steps meet at the IRIs of the export
    "path_sequence_id_prefix": (prop(f"sh:path {CONTAINER_NAME} ; sh:minCount 1 ; sh:pattern '^Sub'"), TRIO, {"rdf_map": ID_PREFIXED}),
    # a sh:sparql literal ?value with the text of the focus ID is a value of its own
    "sparql_value_is_focus_text": (f"{B} sh:sparql [ sh:prefixes cim: ; sh:select "
                                   "'SELECT $this ?value WHERE { $this cim:IdentifiedObject.name ?value }' ] .",
                                   breaker("b1", (NAME, "b1")) + breaker("b2", (NAME, "B2"))),
    # a class IRI of the focus ID's text (object "Breaker" of class Breaker) is another term
    "sparql_value_class_is_focus_id": (f"{B} sh:sparql [ sh:prefixes cim: ; sh:select "
                                       "'SELECT $this ?value WHERE { $this a ?value }' ] .",
                                       breaker("Breaker") + breaker("b2")),
    # a sh:sparql on object focus nodes: an Association's values (also in a namespace of their
    # own), an inverse path's subjects, a sh:targetObjectsOf Association KEY; a KEY the schema
    # does not type holds objects, with a schema or without (here UUIDs, which the export
    # writes as nodes)
    "sparql_below_association": (sparql_below("cim:Equipment.EquipmentContainer"), TRIO),
    "sparql_below_association_value_prefix": (sparql_below("cim:Equipment.EquipmentContainer", f"sh:node [ {EX_BAY1} ]"),
                                              TRIO, {"rdf_map": EX_PREFIXED}),
    "sparql_target_objects_of_undeclared_key": (f"cim:B a sh:NodeShape ; sh:targetObjectsOf cim:{UNTYPED} ; {URN} .",
                                                breaker(A1, (UNTYPED, VL)) + obj(VL, "VoltageLevel")),
    "sparql_target_objects_of_undeclared_key_no_schema": (
        f"cim:B a sh:NodeShape ; sh:targetObjectsOf cim:{UNTYPED} ; {URN} .",
        breaker(A1, (UNTYPED, VL)) + obj(VL, "VoltageLevel"), NO_SCHEMA),
    "sparql_below_association_not": (sparql_below("cim:Equipment.EquipmentContainer", f"sh:not [ {NOT_URN} ]"), TRIO),
    "sparql_below_inverse": ("cim:C a sh:NodeShape ; sh:targetClass cim:Bay ; sh:property [ "
                             f"sh:path [ sh:inversePath cim:Equipment.EquipmentContainer ] ; sh:node [ {URN} ] ] .", TRIO),
    "sparql_target_objects_of_association": (
        f"cim:B a sh:NodeShape ; sh:targetObjectsOf cim:Equipment.EquipmentContainer ; {URN} .", TRIO),
    # a sh:targetObjectsOf class or enumeration value is the IRI it stands for
    "sparql_target_objects_of_type": (f"cim:B a sh:NodeShape ; sh:targetObjectsOf rdf:type ; {NOT_URN} .", TRIO),
    "sparql_target_objects_of_enum": (f"cim:B a sh:NodeShape ; sh:targetObjectsOf cim:Switch.kind ; {NOT_URN} .",
                                      TRIO + [("b1", "Switch.kind", "SwitchKind.breaker", "eq")]),
    "sparql_target_objects_of_no_schema": (
        f"cim:B a sh:NodeShape ; sh:targetObjectsOf cim:Equipment.EquipmentContainer ; {URN} .", TWO_CONTAINERS, NO_SCHEMA),
    # ── value components, node level: the value node is the focus node ───
    # subject focus (an ID)
    "node_level_in": (f"{B} sh:in ( <urn:uuid:b1> ) .", TRIO),
    # a shape below a property shape's sh:node judges that path's value nodes (#296)
    "node_level_under_path_class": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:node cim:T")
                                    + " cim:T a sh:NodeShape ; sh:class cim:Bay .", TRIO),
    "node_level_under_path_in": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:node cim:T")
                                 + " cim:T a sh:NodeShape ; sh:in ( <urn:uuid:bay1> ) .", TRIO),
    "node_level_under_path_hasValue": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:node cim:T")
                                       + " cim:T a sh:NodeShape ; sh:hasValue <urn:uuid:bay1> .", TRIO),
    # a SPARQL target's focus kind is unknown, its path's values are not
    "node_level_under_path_of_sparql_target": (
        sparql_target(HAS_CONTAINER, "sh:property [ sh:path cim:Equipment.EquipmentContainer ; sh:node cim:T ] .")
        + " cim:T a sh:NodeShape ; sh:in ( <urn:uuid:bay1> ) .", TRIO),
    "node_level_hasValue": (f"{B} sh:hasValue <urn:uuid:b1> .", TRIO),
    "node_level_class": ("cim:S a sh:NodeShape ; sh:targetSubjectsOf cim:IdentifiedObject.name ; sh:class cim:Switch .", TRIO),
    "node_level_nodeKind_iri": (f"{B} sh:nodeKind sh:IRI .", TRIO),
    "node_level_nodeKind_literal": (f"{B} sh:nodeKind sh:Literal .", TRIO),
    "node_level_datatype_on_iri": (f"{B} sh:datatype xsd:string .", TRIO),
    "node_level_minLength_on_iri": (f"{B} sh:minLength 10 .", TRIO),
    "node_level_maxLength_on_iri": (f"{B} sh:maxLength 5 .", TRIO),
    "node_level_pattern_on_iri": (f'{B} sh:pattern "^urn:uuid:" .', TRIO),
    "node_level_literal_member_on_iri": (f'{B} sh:in ( "b1" ) .', TRIO),
    "node_level_class_on_literal_id": ("cim:O a sh:NodeShape ; sh:targetObjectsOf cim:IdentifiedObject.name ; sh:class cim:Breaker .",
                                       breaker("b1", (NAME, "b2")) + breaker("b2")),
    # sh:targetNode
    "node_level_target_node_class": ("cim:V a sh:NodeShape ; sh:targetNode <urn:uuid:b1>, <urn:uuid:bay1> ; "
                                     "sh:class cim:Breaker .", TRIO),
    "node_level_target_node_in": ("cim:V a sh:NodeShape ; sh:targetNode <urn:uuid:b1>, <urn:uuid:b2> ; sh:in ( <urn:uuid:b2> ) .",
                                  TRIO),
    "node_level_target_node_has_value": ("cim:V a sh:NodeShape ; sh:targetNode cim:SwitchKind.fuse ; "
                                         "sh:hasValue cim:SwitchKind.breaker .", TRIO),
    # sh:targetObjectsOf a reference, an enumeration, rdf:type
    "node_level_reference_class": ("cim:O a sh:NodeShape ; sh:targetObjectsOf cim:Equipment.EquipmentContainer ; "
                                   "sh:class cim:Bay .", TRIO + breaker("b4", (CONT, "ghost"))),
    "node_level_reference_in": ("cim:O a sh:NodeShape ; sh:targetObjectsOf cim:Equipment.EquipmentContainer ; "
                                "sh:in ( <urn:uuid:bay1> ) .", TRIO),
    "node_level_reference_nodeKind": ("cim:O a sh:NodeShape ; sh:targetObjectsOf cim:Equipment.EquipmentContainer ; "
                                      "sh:nodeKind sh:Literal .", TRIO + breaker("b4", (CONT, "ghost"))),
    "node_level_enum_class": ("cim:O a sh:NodeShape ; sh:targetObjectsOf cim:Switch.kind ; sh:class cim:SwitchKind .",
                              breaker("b1", ("Switch.kind", "SwitchKind.breaker"))),
    "node_level_enum_pattern": ('cim:O a sh:NodeShape ; sh:targetObjectsOf cim:Switch.kind ; sh:pattern "breaker$" .',
                                breaker("b1", ("Switch.kind", "SwitchKind.breaker"))
                                + breaker("b2", ("Switch.kind", "SwitchKind.fuse"))),
    "node_level_enum_datatype": ("cim:O a sh:NodeShape ; sh:targetObjectsOf cim:Switch.kind ; sh:datatype xsd:string .",
                                 breaker("b1", ("Switch.kind", "SwitchKind.breaker"))),
    "node_level_enum_nodeKind": ("cim:O a sh:NodeShape ; sh:targetObjectsOf cim:Switch.kind ; sh:nodeKind sh:IRI .",
                                 breaker("b1", ("Switch.kind", "SwitchKind.breaker"))),
    "node_level_type_has_value": ("cim:O a sh:NodeShape ; sh:targetObjectsOf rdf:type ; sh:hasValue cim:Breaker .", TRIO),
    # sh:targetObjectsOf an attribute: literal focus nodes
    "node_level_literal_has_value": ('cim:O a sh:NodeShape ; sh:targetObjectsOf cim:IdentifiedObject.name ; sh:hasValue "B1" .',
                                     TRIO + breaker("b4", (NAME, "Feeder 7"))),
    "node_level_literal_pattern": ('cim:O a sh:NodeShape ; sh:targetObjectsOf cim:IdentifiedObject.name ; sh:pattern "^B" .',
                                   TRIO + breaker("b4", (NAME, "Feeder 7"))),
    "node_level_literal_lengths": ("cim:O a sh:NodeShape ; sh:targetObjectsOf cim:IdentifiedObject.name ; "
                                   "sh:minLength 3 ; sh:maxLength 5 .", TRIO + breaker("b4", (NAME, "Feeder 7"))),
    "node_level_literal_datatype": ("cim:O a sh:NodeShape ; sh:targetObjectsOf cim:Conductor.length ; sh:datatype xsd:float .",
                                    LENGTHS),
    "node_level_literal_ranges": ("cim:O a sh:NodeShape ; sh:targetObjectsOf cim:Conductor.length ; sh:minInclusive 0.0 ; "
                                  "sh:maxInclusive 4.0 ; sh:minExclusive -1.0 ; sh:maxExclusive 5.0 .",
                                  valued(LEN, "-5.0", "-1.0", "0.0", "3.0", "4.5", "5.0")),
    "node_level_literal_range_date": (f"cim:O a sh:NodeShape ; sh:targetObjectsOf cim:{DATE} ; sh:minInclusive {ON} .",
                                      valued(DATE, "2020-05-31", "2020-06-01", "2020-06-02")),
    "node_level_literal_nodeKind": ("cim:O a sh:NodeShape ; sh:targetObjectsOf cim:IdentifiedObject.name ; sh:nodeKind sh:IRI .",
                                    TRIO),
    "node_level_literal_class": ("cim:O a sh:NodeShape ; sh:targetObjectsOf cim:IdentifiedObject.name ; sh:class cim:Bay .",
                                 TRIO),
    # in logical members and a sh:node target, which judge the same focus node
    "node_level_in_or": (f"{B} sh:or ( [ sh:in ( <urn:uuid:b1> ) ] cim:Desc ) ." + DESCRIBED, TRIO),
    "node_level_in_not": (f"{B} sh:not [ sh:in ( <urn:uuid:b1> ) ] .", TRIO),
    "node_level_class_node": ("cim:O a sh:NodeShape ; sh:targetObjectsOf cim:Equipment.EquipmentContainer ; sh:node cim:T . "
                              "cim:T a sh:NodeShape ; sh:class cim:Bay .", TRIO),
    # ── logical operators, node level ────────────────────────────────────
    "node_or_paths": (f"{B} sh:or ( [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] "
                      "[ sh:path cim:IdentifiedObject.description ; sh:minCount 1 ] ) .", TRIO),
    "node_and_paths": (f"{B} sh:and ( [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] "
                       "[ sh:path cim:IdentifiedObject.description ; sh:minCount 1 ] ) .", TRIO),
    "node_xone_paths": (f"{B} sh:xone ( [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] "
                        "[ sh:path cim:IdentifiedObject.description ; sh:minCount 1 ] ) .",
                        TRIO + breaker("b4", (NAME, "n"), (DESC, "d"))),
    "node_not_path": (f"{B} sh:not [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] .", TRIO),
    "node_or_shapes": (f"{B} sh:or ( cim:Named cim:Desc ) ." + NAMED + DESCRIBED, TRIO),
    "node_and_shape": (f"{B} sh:and ( cim:Both ) ." + BOTH, TRIO),
    "node_and_shapes": (f"{B} sh:and ( cim:Named cim:Desc ) ." + NAMED + DESCRIBED, TRIO),
    "node_xone_shapes": (f"{B} sh:xone ( cim:Named cim:Desc ) ." + NAMED + DESCRIBED, TRIO + breaker("b4", (NAME, "n"), (DESC, "d"))),
    "node_not_shape": (f"{B} sh:not cim:Named ." + NAMED, TRIO),
    "node_or_nested_and": (f"{B} sh:or ( [ sh:and ( cim:Named cim:Desc ) ] [ sh:path cim:Conductor.length ; sh:minCount 1 ] ) ."
                           + NAMED + DESCRIBED, TRIO + breaker("b4", (NAME, "n"), (DESC, "d")) + breaker("b5", (LEN, "1.0"))),
    "node_not_or": (f"{B} sh:not [ sh:or ( cim:Named cim:Desc ) ] ." + NAMED + DESCRIBED, TRIO),
    "node_or_with_node": (f"{B} sh:or ( [ sh:node cim:Named ] cim:Desc ) ." + NAMED + DESCRIBED, TRIO),
    "node_and_inverse_member": ("cim:C a sh:NodeShape ; sh:targetClass cim:Bay, cim:Substation ; "
                                "sh:and ( [ sh:path [ sh:inversePath cim:Equipment.EquipmentContainer ] ; sh:minCount 2 ] ) .", TRIO),
    # ── logical operators, property level, path-less members (value tests) ──
    "prop_or_values": (prop('sh:path cim:IdentifiedObject.name ; sh:or ( [ sh:pattern "^A" ] [ sh:pattern "Z$" ] )'),
                       breaker("b1", (NAME, "AZ"), (NAME, "xx"), (NAME, "Ax"))),
    "prop_or_each_value_passes": (prop('sh:path cim:IdentifiedObject.name ; sh:or ( [ sh:in ( "A" ) ] [ sh:pattern "^B" ] )'),
                                  breaker("b1", (NAME, "A"), (NAME, "Bx")) + breaker("b2", (NAME, "A"), (NAME, "C"))),
    "prop_and_values": (prop("sh:path cim:IdentifiedObject.name ; sh:and ( [ sh:minLength 2 ] [ sh:maxLength 3 ] )"),
                        breaker("b1", (NAME, "ab"), (NAME, "x"), (NAME, "long"))),
    "prop_xone_values": (prop('sh:path cim:IdentifiedObject.name ; sh:xone ( [ sh:pattern "^A" ] [ sh:pattern "Z$" ] )'),
                         breaker("b1", (NAME, "AZ"), (NAME, "xx"), (NAME, "Ax"))),
    "prop_not_value": (prop('sh:path cim:IdentifiedObject.name ; sh:not [ sh:in ( "B1" ) ]'),
                       breaker("b1", (NAME, "B1"), (NAME, "x"))),
    "prop_or_nested_and_values": (prop('sh:path cim:IdentifiedObject.name ; '
                                       'sh:or ( [ sh:and ( [ sh:minLength 2 ] [ sh:pattern "^A" ] ) ] [ sh:pattern "Z$" ] )'),
                                  breaker("b1", (NAME, "AZ"), (NAME, "xx"), (NAME, "Ax"), (NAME, "A"))),
    # a nested datatype check decides on the lexical space: "1" satisfies xsd:float
    "prop_and_datatype": (prop(f"sh:path cim:Conductor.length ; sh:and ( {FLOAT} )"), LENGTHS),
    "prop_or_datatype": (prop(f"sh:path cim:Conductor.length ; sh:or ( {FLOAT} )"), LENGTHS),
    "prop_xone_datatype": (prop(f"sh:path cim:Conductor.length ; sh:xone ( {FLOAT} )"), LENGTHS),
    # node level: under a path pyshacl reports the value as rdflib's canonical "1.0"
    "node_not_datatype": (f"{B} sh:not [ sh:path cim:Conductor.length ; sh:datatype xsd:float ] .", LENGTHS),
    "node_node_datatype": (f"{B} sh:node [ sh:property [ sh:path cim:Conductor.length ; sh:datatype xsd:float ] ] .", LENGTHS),
    "node_and_property_datatype": (f"{B} sh:and ( [ sh:property [ sh:path cim:Conductor.length ; sh:datatype xsd:float ] ] ) .",
                                   LENGTHS),
    # ── property level, members with their own sh:path ───────────────────
    "prop_or_member_path": (prop("sh:path cim:Equipment.EquipmentContainer ; "
                                 "sh:or ( [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] )"), RING),
    "prop_and_member_path": (prop("sh:path cim:Equipment.EquipmentContainer ; "
                                  "sh:and ( [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] )"), RING),
    "prop_xone_member_path": (prop("sh:path cim:Equipment.EquipmentContainer ; "
                                   "sh:xone ( [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] "
                                   "[ sh:path cim:IdentifiedObject.description ; sh:minCount 1 ] )"), RING),
    "prop_not_member_path": (prop("sh:path cim:Equipment.EquipmentContainer ; "
                                  "sh:not [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ]"), RING),
    # ── property level, NodeShape members with sh:property ───────────────
    "prop_or_node_shape": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:or ( cim:Named [ sh:hasValue <urn:uuid:sub1> ] )")
                           + NAMED, TRIO),
    "prop_and_node_shape": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:and ( cim:Named )") + NAMED, TRIO),
    "prop_xone_node_shapes": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:xone ( cim:Named cim:Desc )") + NAMED + DESCRIBED,
                              TRIO + [("bay1", DESC, "d", "eq")]),
    "prop_not_node_shape": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:not cim:Named") + NAMED, TRIO),
    # ── sh:node ──────────────────────────────────────────────────────────
    "prop_node": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:node cim:Named") + NAMED, TRIO),
    "prop_node_two_values": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:node cim:Named, cim:Desc") + NAMED + DESCRIBED, RING),
    "node_node": (f"{B} sh:node cim:Named ." + NAMED, TRIO),
    "node_node_two_values": (f"{B} sh:node cim:Named, cim:Desc ." + NAMED + DESCRIBED, TRIO),
    "node_node_chain": (f"{B} sh:node cim:Mid . cim:Mid a sh:NodeShape ; sh:node cim:Named ." + NAMED, TRIO),
    "node_node_two_findings": (f"{B} sh:node cim:Both ." + BOTH, TRIO),
    "node_node_plus_own_property": (f"{B} sh:node cim:Named ; {DESC_MIN} ." + NAMED, TRIO),
    "prop_node_chain": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:node cim:Mid")
                        + "cim:Mid a sh:NodeShape ; sh:node cim:Named ." + NAMED, TRIO),
    "prop_node_referenced_or": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:node cim:Either")
                                + "cim:Either a sh:NodeShape ; sh:or ( cim:Named cim:Desc ) ." + NAMED + DESCRIBED, TRIO),
    "prop_node_referenced_inverse": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:node cim:Busy")
                                     + "cim:Busy a sh:NodeShape ; sh:property [ sh:path [ sh:inversePath "
                                       "cim:Equipment.EquipmentContainer ] ; sh:minCount 2 ] .", TRIO),
    "prop_node_in_or_member": (prop("sh:path cim:Equipment.EquipmentContainer ; "
                                    "sh:or ( [ sh:node cim:Named ] [ sh:hasValue <urn:uuid:sub1> ] )") + NAMED, TRIO),
    # one value node referenced twice: one row per referring focus
    "prop_node_value_node_two_refs": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:node cim:Named") + NAMED,
                                      TRIO + breaker("b4", (CONT, "sub1"))),
    "prop_node_with_own_property": (prop("sh:path cim:Equipment.EquipmentContainer ; "
                                         "sh:property [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ]"), TRIO),
    # bay1 carries a property the closed property shape does not declare
    "closed_on_property_shape": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:closed true ; "
                                      "sh:ignoredProperties ( rdf:type ) ; sh:property [ sh:path cim:IdentifiedObject.name ]"),
                                 TRIO + [("bay1", DESC, "bd", "eq")]),
    # each focus node that refers to it has the finding
    "closed_on_property_shape_two_refs": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:closed true ; sh:ignoredProperties ( rdf:type )"),
                                          TRIO + breaker("b4", (CONT, "bay1"), (CONT, "sub1"))),
    # a text has no properties, also when it is equal to the ID of an object
    "closed_on_texts": (prop("sh:path cim:IdentifiedObject.name ; sh:closed true"), NAMED_AS_IDS),
    "closed_on_texts_not": (prop("sh:path cim:IdentifiedObject.name ; sh:not [ sh:closed true ]"), NAMED_AS_IDS),
    "closed_on_texts_alternatives": (prop("sh:path [ sh:alternativePath ( cim:IdentifiedObject.name cim:IdentifiedObject.description ) ] ; "
                                          "sh:closed true"), NAMED_AS_IDS),
    "closed_on_texts_target_objects": ("cim:C a sh:NodeShape ; sh:targetObjectsOf cim:IdentifiedObject.name ; sh:closed true .", NAMED_AS_IDS),
    "closed_on_texts_mRID": (prop("sh:path cim:IdentifiedObject.mRID ; sh:closed true"), WITH_MRID, ENTSOE),
    "closed_on_texts_mRID_not": (prop("sh:path cim:IdentifiedObject.mRID ; sh:not [ sh:closed true ]"), WITH_MRID, ENTSOE),
    "closed_on_inverse_path": ("cim:C a sh:NodeShape ; sh:targetClass cim:Bay, cim:Substation ; sh:property [ "
                               "sh:path [ sh:inversePath cim:Equipment.EquipmentContainer ] ; sh:closed true ; "
                               "sh:ignoredProperties ( rdf:type cim:Equipment.EquipmentContainer ) ] .", TRIO),
    "closed_on_path_sequence": (prop("sh:path ( cim:Equipment.EquipmentContainer cim:Equipment.EquipmentContainer ) ; sh:closed true ; "
                                     "sh:ignoredProperties ( rdf:type cim:Equipment.EquipmentContainer )"),
                                breaker("b1", (NAME, "n"), (CONT, "b2")) + breaker("b2", (CONT, "bay1")) + CONTAINERS),
    "closed_on_alternative_path": (prop("sh:path [ sh:alternativePath ( cim:Equipment.EquipmentContainer cim:Bay.VoltageLevel ) ] ; "
                                        "sh:closed true ; sh:ignoredProperties ( rdf:type )"), TRIO + [("b1", "Bay.VoltageLevel", "sub1", "eq")]),
    "closed_on_property_shape_not": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:not [ sh:closed true ; sh:ignoredProperties ( rdf:type ) ]"),
                                     TRIO),
    "closed_in_node_below_path": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:node cim:C") + " cim:C a sh:NodeShape ; sh:closed true ; "
                                  "sh:ignoredProperties ( rdf:type ) .", TRIO + breaker("b4", (CONT, "bay1"))),
    "closed_on_property_shape_in_property": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:property [ sh:path cim:Bay.VoltageLevel ; "
                                                  "sh:closed true ; sh:ignoredProperties ( rdf:type ) ]"),
                                             TRIO + [("bay1", "Bay.VoltageLevel", "vl1", "eq")] + obj("vl1", "Substation", (NAME, "V"))),
    # ── deactivation ─────────────────────────────────────────────────────
    "deactivated_node_shape": (deactivated(f"{B} {NAME_MIN}"), TRIO),
    "deactivated_property_shape": (f"{B} sh:property [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ; sh:deactivated true ] ; "
                                   f"{DESC_MIN} .", TRIO),
    # the NC profiles' form: a standalone property shape switched off
    "deactivated_standalone_property_shape": ("cim:P a sh:PropertyShape ; sh:path cim:IdentifiedObject.name ; sh:minCount 1 ; "
                                              f"sh:deactivated true . {B} sh:property cim:P ; {DESC_MIN} .", TRIO),
    "deactivated_node_target": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:node cim:Named") + deactivated(NAMED), TRIO),
    "deactivated_node_target_node_level": (f"{B} sh:node cim:Named ." + deactivated(NAMED), TRIO),
    "deactivated_or_member": (f"{B} sh:or ( [ sh:deactivated true ; sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] cim:Desc ) ."
                              + DESCRIBED, TRIO),
    "deactivated_and_member": (f"{B} sh:and ( [ sh:deactivated true ; {NAME_MIN[:-2]} ] ) .", TRIO),
    "deactivated_xone_member": (f"{B} sh:xone ( [ sh:deactivated true ; {DESC_MIN} ] [ {NAME_MIN[:-2]} ] ) .", TRIO),
    # a switched-off negated shape conforms for every focus: sh:not flags them all
    "deactivated_not_member": (f"{B} sh:not cim:Named ." + deactivated(NAMED), TRIO),
    # the path of a deactivated property shape is still declared, so sh:closed allows it
    "deactivated_closed_path": (f"{B} sh:closed true ; sh:ignoredProperties ( rdf:type cim:Equipment.EquipmentContainer "
                                f"cim:IdentifiedObject.name ) ; {DESC_MIN} ; "
                                "sh:property [ sh:path cim:IdentifiedObject.aliasName ; sh:maxCount 0 ; sh:deactivated true ] .",
                                TRIO + breaker("b4", (ALIAS, "a"), (DESC, "d"))),
    "deactivated_parameter": (f"{B} sh:node cim:Named ; {DESC_MIN} ." + NAMED, TRIO, {"deactivated_shapes": [CIM + "Named"]}),
    "deactivated_parameter_reenables": (deactivated(f"{B} {NAME_MIN}"), TRIO, {"deactivated_shapes": []}),
    "deactivated_parameter_replaces_declared": (
        "cim:N a sh:PropertyShape ; sh:path cim:IdentifiedObject.name ; sh:minCount 1 . "
        "cim:D a sh:PropertyShape ; sh:path cim:IdentifiedObject.description ; sh:minCount 1 ; sh:deactivated true . "
        f"{B} sh:property cim:N, cim:D .", TRIO, {"deactivated_shapes": [CIM + "N"]}),
    "deactivated_shared_property_shape": (SHARED.format(constraint="sh:minCount 1", target="Bay"), TRIO,
                                          {"deactivated_shapes": [CIM + "P"]}),
    "deactivated_node_shape_keeps_shared": (SHARED.format(constraint="sh:minCount 1", target="Breaker"), TRIO,
                                            {"deactivated_shapes": [CIM + "B"]}),
    "deactivated_declared_false": ('cim:X a sh:PropertyShape ; sh:path cim:IdentifiedObject.name ; sh:minCount 1 ; '
                                   f'sh:deactivated "false"^^xsd:boolean . {B} sh:property cim:X ; {DESC_MIN} .', TRIO,
                                   {"deactivated_shapes": [CIM + "X"]}),
    # an ill-typed sh:deactivated literal has no value: the shape stays on
    "deactivated_ill_typed_flag": ('cim:X a sh:PropertyShape ; sh:path cim:IdentifiedObject.name ; sh:minCount 1 ; '
                                   f'sh:deactivated "abc"^^xsd:integer . {B} sh:property cim:X .', TRIO),
    "deactivated_sparql_target": (sparql_target(HAS_CONTAINER, NAME_MIN), TRIO, {"deactivated_shapes": [CIM + "B"]}),
    # ── severity / message ───────────────────────────────────────────────
    "severity_warning_message": (prop('sh:path cim:IdentifiedObject.name ; sh:minCount 1 ; sh:severity sh:Warning ; '
                                      'sh:message "needs a name"'), TRIO),
    # a node shape's severity and message do not reach its property shape's rows
    "severity_info_on_node_shape": (f'{B} sh:severity sh:Info ; sh:message "outer" ; {NAME_MIN}', TRIO),
    "message_on_node_level_node": (f'{B} sh:node cim:Named ; sh:message "must be Named" .' + NAMED, TRIO),
    "message_on_outer_vs_member": (prop('sh:path cim:IdentifiedObject.name ; sh:message "outer" ; sh:severity sh:Warning ; '
                                        'sh:or ( [ sh:pattern "^A" ; sh:message "inner" ; sh:severity sh:Info ] [ sh:pattern "Z$" ] )'),
                                   breaker("b1", (NAME, "xx"))),
    "message_on_node_target_property": (prop('sh:path cim:Equipment.EquipmentContainer ; sh:node cim:Named ; sh:message "outer"')
                                        + NAMED.replace("sh:minCount 1", 'sh:minCount 1 ; sh:message "inner" ; sh:severity sh:Warning'),
                                        TRIO),
    "message_two_values": (prop('sh:path cim:IdentifiedObject.name ; sh:minCount 1 ; sh:message "beta", "alpha"'), TRIO),
    # ── a parameter given twice ──────────────────────────────────────────
    "twice_or_lists": (f"{B} sh:or ( cim:Named ), ( cim:Desc ) ." + NAMED + DESCRIBED, TRIO),
    "twice_and_lists": (f"{B} sh:and ( cim:Named ), ( cim:Desc ) ." + NAMED + DESCRIBED, TRIO),
    "twice_xone_lists": (f"{B} sh:xone ( cim:Named ), ( cim:Desc ) ." + NAMED + DESCRIBED, TRIO),
    "twice_not": (f"{B} sh:not cim:Named, cim:Desc ." + NAMED + DESCRIBED, TRIO),
    "twice_pattern": (prop('sh:path cim:IdentifiedObject.name ; sh:pattern "^B", "1$"'),
                      breaker("b1", (NAME, "B1")) + breaker("b2", (NAME, "B2")) + breaker("b3", (NAME, "x1"))),
    "twice_class": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:class cim:Bay, cim:Substation"), TRIO),
    "twice_hasValue": (prop('sh:path cim:IdentifiedObject.name ; sh:hasValue "B1", "B2"'),
                       breaker("b1", (NAME, "B1")) + breaker("b2", (NAME, "B2")) + breaker("b3", (NAME, "B1"), (NAME, "B2"))),
    "twice_sparql": (prop("""sh:path cim:IdentifiedObject.name ;
        sh:sparql [ sh:select 'SELECT $this ?value WHERE { $this $PATH ?value . FILTER (str(?value) = "B1") }' ] ,
                  [ sh:select 'SELECT $this ?value WHERE { $this $PATH ?value . FILTER (str(?value) = "B2") }' ]"""),
                     breaker("b1", (NAME, "B1")) + breaker("b2", (NAME, "B2"))),
    "twice_property_same_path": (f"{B} sh:property [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] ; "
                                 "sh:property [ sh:path cim:IdentifiedObject.name ; sh:maxLength 1 ] .", TRIO),
    # ── the CGMES 3.0 export schema, UUID ids ────────────────────────────
    "entsoe_class": ("cim:L a sh:NodeShape ; sh:targetClass cim:ACLineSegment ; "
                     "sh:property [ sh:path cim:Equipment.EquipmentContainer ; sh:class cim:VoltageLevel ] .", SEGMENTS, ENTSOE),
    "entsoe_target_objects_of": (f"cim:C a sh:NodeShape ; sh:targetObjectsOf cim:Equipment.EquipmentContainer ; {NAME_MIN}",
                                 SEGMENTS, ENTSOE),
    "entsoe_path_via_type": ("cim:L a sh:NodeShape ; sh:targetClass cim:ACLineSegment ; "
                             "sh:property [ sh:path ( cim:Equipment.EquipmentContainer rdf:type ) ; sh:in ( cim:VoltageLevel ) ] .",
                             SEGMENTS, ENTSOE),
    # below a property shape's sh:node, with the schema: a reference, a literal and a via-type path (#296)
    "entsoe_node_level_under_path": ("cim:L a sh:NodeShape ; sh:targetClass cim:ACLineSegment ; "
                                     "sh:property [ sh:path cim:Equipment.EquipmentContainer ; sh:node cim:T ] ; "
                                     "sh:property [ sh:path cim:IdentifiedObject.name ; sh:node cim:N ] ; "
                                     "sh:property [ sh:path ( cim:Equipment.EquipmentContainer rdf:type ) ; sh:node cim:C ] . "
                                     f"cim:T a sh:NodeShape ; sh:in ( <urn:uuid:{VL}> ) ; sh:nodeKind sh:IRI . "
                                     'cim:N a sh:NodeShape ; sh:in ( "L2" ) ; sh:nodeKind sh:Literal ; sh:pattern "^L" . '
                                     "cim:C a sh:NodeShape ; sh:in ( cim:Substation ) .", SEGMENTS, ENTSOE),
    # a property shape's logical operator judges each value node: a member sh:hasValue
    # holds for the one value that is it, not for the focus that has it
    **{f"entsoe_{operator}_hasValue_on_path": (
        prop(f"sh:path cim:Equipment.EquipmentContainer ; {body}"), TWO_CONTAINERS, ENTSOE)
       for operator, body in (("not", f"sh:not [ sh:hasValue <urn:uuid:{VL}> ]"),
                              ("or", f"sh:or ( [ sh:hasValue <urn:uuid:{VL}> ] [ sh:class cim:Bay ] )"),
                              ("and", f"sh:and ( [ sh:hasValue <urn:uuid:{VL}> ] )"),
                              ("xone", f"sh:xone ( [ sh:hasValue <urn:uuid:{VL}> ] [ sh:class cim:VoltageLevel ] )"))},
    # the types under rdf:type are IRIs
    "entsoe_nodeKind_on_type": (prop("sh:path rdf:type ; sh:nodeKind sh:IRI"), TWO_CONTAINERS, ENTSOE),
    "entsoe_nodeKind_literal_on_type": (prop("sh:path rdf:type ; sh:nodeKind sh:Literal"), TWO_CONTAINERS, ENTSOE),
    # an inverse path's values are the subjects: IRIs, also over an Attribute
    **{f"entsoe_nodeKind_{kind}_on_inverse_attribute": (
        "cim:O a sh:NodeShape ; sh:targetObjectsOf cim:IdentifiedObject.name ; "
        f"sh:property [ sh:path [ sh:inversePath cim:IdentifiedObject.name ] ; sh:nodeKind sh:{kind} ] .", SEGMENTS, ENTSOE)
       for kind in ("IRI", "Literal")},
    # ── more components and forms ────────────────────────────────────────
    # a declared sh:deactivated switched back on, so pyshacl validates a copy of the shapes graph
    "deactivated_parameter_reenables_inverse_path": (
        "cim:C a sh:NodeShape ; sh:targetClass cim:Bay, cim:Substation ; "
        "sh:property [ sh:path [ sh:inversePath cim:Equipment.EquipmentContainer ] ; sh:minCount 2 ] . "
        + deactivated(f"cim:D a sh:NodeShape ; sh:targetClass cim:Bay ; {DESC_MIN} ."), TRIO, {"deactivated_shapes": []}),
    "maxCount_zero": (prop("sh:path cim:IdentifiedObject.aliasName ; sh:maxCount 0"), TRIO + breaker("b4", (ALIAS, "a"))),
    "class_on_literal": (prop("sh:path cim:IdentifiedObject.name ; sh:class cim:Bay"), TRIO),
    "in_numeric": (prop("sh:path cim:Conductor.length ; sh:in ( 1.0 2.0 )"), breaker("b1", (LEN, "1.0")) + breaker("b2", (LEN, "3.0"))),
    "lessThan_missing_comparand": (prop("sh:path cim:Conductor.length ; sh:lessThan cim:Switch.ratedCurrent"),
                                   breaker("b1", (LEN, "1.0")) + breaker("b2", (LEN, "3.0"), (CUR, "2.0"))),
    "minLength_on_iri": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:minLength 10"), TRIO),
    # sh:pattern / sh:maxLength read an object value as the IRI the export writes
    "pattern_on_reference": (prop('sh:path cim:Equipment.EquipmentContainer ; sh:pattern "^urn:uuid:bay"'), TRIO),
    "maxLength_on_reference": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:maxLength 12"), TRIO),
    "pattern_on_inverse_path": ("cim:C a sh:NodeShape ; sh:targetClass cim:Bay, cim:Substation ; sh:property [ "
                                'sh:path [ sh:inversePath cim:Equipment.EquipmentContainer ] ; sh:pattern "b1$" ] .', TRIO),
    "pattern_on_type": (prop('sh:path rdf:type ; sh:pattern "CIM100#B"'), TRIO),
    "pattern_on_enum": (prop('sh:path cim:Switch.kind ; sh:pattern "#SwitchKind[.]b"'),
                        TRIO + [("b1", "Switch.kind", "SwitchKind.breaker", "eq"), ("b3", "Switch.kind", "SwitchKind.fuse", "eq")]),
    # a KEY the schema lacks: a UUID reads as urn:uuid:, any other text as it is
    "pattern_on_undefined_key": (prop('sh:path cim:Custom.ref ; sh:pattern "^urn:uuid:"'),
                                 breaker("b1", ("Custom.ref", A1)) + breaker("b2", ("Custom.ref", "abc"))),
    # one KEY in two namespaces: sh:closed reads a sh:path that is an IRI only
    "closed_beside_alternatives": (f"{B} sh:closed true ; sh:ignoredProperties ( rdf:type ) ; sh:property [ sh:path "
                                   "[ sh:alternativePath ( cim:IdentifiedObject.name <http://iec.ch/TC57/CIM17#IdentifiedObject.name> ) ] ] .", TRIO),
    "closed_shared_property_shape": ("cim:P a sh:PropertyShape ; sh:path cim:IdentifiedObject.name . "
                                     f"{B} sh:closed true ; sh:ignoredProperties ( rdf:type ) ; sh:property cim:P .", TRIO),
    "sparql_inverse_path": ("cim:C a sh:NodeShape ; sh:targetClass cim:Bay, cim:Substation ; sh:property [ "
                            "sh:path [ sh:inversePath cim:Equipment.EquipmentContainer ] ; "
                            "sh:sparql [ sh:select 'SELECT $this ?value WHERE { $this $PATH ?value }' ] ] .", TRIO),
    "sparql_alternative_path": (prop(f"sh:path [ sh:alternativePath ( cim:Equipment.EquipmentContainer "
                                     f"<{CIM16}Equipment.EquipmentContainer> ) ] ; "
                                     "sh:sparql [ sh:select 'SELECT $this ?value WHERE { $this ?PATH ?value }' ]"), TRIO),
    "sparql_via_type_path": (prop("sh:path ( cim:Equipment.EquipmentContainer rdf:type ) ; "
                                  "sh:sparql [ sh:select 'SELECT $this ?value WHERE { $this $PATH ?value }' ]"), TRIO),
    "node_inside_not": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:not [ sh:node cim:Named ]") + NAMED, TRIO),
    "deactivated_sparql_constraint": (prop("""sh:path cim:IdentifiedObject.name ; sh:sparql [ sh:deactivated true ;
        sh:select 'SELECT $this ?value WHERE { $this $PATH ?value }' ]"""), TRIO),
    "target_class_not_in_schema": (f"cim:B a sh:NodeShape ; sh:targetClass cim:Disconnector ; {NAME_MIN}",
                                   TRIO + obj("d1", "Disconnector")),
}

# the engines evaluate nothing of these shapes; the note is the run metadata's
# skipped_shapes / skipped_components entry naming it
SKIPPED = {
    # no fixed number of steps
    "path_zero_or_more": (prop("sh:path [ sh:zeroOrMorePath cim:Equipment.EquipmentContainer ] ; sh:minCount 3"),
                          TRIO, "unsupported sh:path form"),
    "path_zero_or_more_in_sequence": (
        prop("sh:path ( cim:Equipment.EquipmentContainer [ sh:oneOrMorePath cim:Bay.VoltageLevel ] ) ; sh:minCount 1"),
        TRIO, "unsupported sh:path form"),
    # a step on from the VALUE of an Attribute: nested content, which the parsers do not read
    "path_into_nested_content": (prop("sh:path ( cim:IdentifiedObject.name cim:IdentifiedObject.description ) ; sh:minCount 1"),
                                 TRIO, "step IdentifiedObject.description from a VALUE (literal)"),
    "path_alternative_into_nested_content": (
        prop("sh:path [ sh:alternativePath ( cim:IdentifiedObject.description "
             "( cim:IdentifiedObject.name cim:IdentifiedObject.description ) ) ] ; sh:minCount 1"),
        TRIO, "step IdentifiedObject.description from a VALUE (literal)"),
    # alternatives of different KEYs: the counts run, a rule that reads the VALUEs does not
    "path_alternative_in": (prop(f'sh:path {NAME_OR_DESC} ; sh:in ( "B1" "x" )'),
                            TRIO + breaker("b4", (NAME, "x"), (DESC, "y")), "on alternatives of different KEYs"),
    "path_alternative_pattern": (prop(f"sh:path {NAME_OR_DESC} ; sh:pattern '^B' ; sh:minLength 2 ; sh:nodeKind sh:IRI"),
                                 TRIO + breaker("b4", (NAME, "x"), (DESC, "y")), "on alternatives of different KEYs"),
    "path_alternative_hasValue": (prop(f'sh:path {NAME_OR_DESC} ; sh:hasValue "d"'), TRIO, "on alternatives of different KEYs"),
    "path_alternative_datatype": (prop("sh:path [ sh:alternativePath ( cim:Conductor.length cim:Switch.ratedCurrent ) ] ; "
                                       "sh:datatype xsd:float"),
                                  breaker("b1", (LEN, "long"), (CUR, "1.5")) + breaker("b2", (CUR, "high")), "on alternatives of different KEYs"),
    "path_alternative_class": (prop("sh:path [ sh:alternativePath ( cim:Equipment.EquipmentContainer cim:Bay.VoltageLevel ) ] ; "
                                    "sh:class cim:Bay ; sh:nodeKind sh:Literal"),
                               TRIO + [("b1", "Bay.VoltageLevel", "sub1", "eq")], "on alternatives of different KEYs"),
    "path_alternative_in_sh_or": (f"{B} sh:or ( [ sh:path {NAME_OR_DESC} ; sh:minLength 9 ] "
                                  "[ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ] ) .", TRIO, "holds a part that was not evaluated"),
    # an ID with the text of a name is not that name
    "path_inverse_of_attribute": (prop("sh:path [ sh:inversePath cim:IdentifiedObject.name ] ; sh:maxCount 0"),
                                  breaker("b1", (NAME, "b1")), "step ^IdentifiedObject.name from a VALUE (reference)"),
    "path_sequence_to_inverse_of_attribute": (prop("sh:path ( cim:Equipment.EquipmentContainer [ sh:inversePath cim:IdentifiedObject.name ] ) ; "
                                                   "sh:maxCount 0"), breaker("b1", (CONT, "b2")) + breaker("b2", (NAME, "b2")),
                                              "step ^IdentifiedObject.name from a VALUE (reference)"),
    # the same in a shape below a path
    "path_below_nested_content": (prop("sh:path cim:IdentifiedObject.name ; sh:node [ sh:property [ sh:path "
                                       "cim:IdentifiedObject.description ; sh:minCount 1 ] ]"), TRIO,
                                  "step IdentifiedObject.description from a VALUE (literal)"),
    "path_below_enumeration": (prop("sh:path cim:Switch.kind ; sh:node [ sh:property [ sh:path "
                                    "[ sh:inversePath cim:Switch.kind ] ; sh:maxCount 1 ] ]"),
                               TRIO + [(b, "Switch.kind", "SwitchKind.breaker", "eq") for b in ("b1", "b2")],
                               "step ^Switch.kind from a VALUE (enum)"),
    # a step on from a class or an enumeration value: the VALUE is no reference
    "path_on_from_class": (prop("sh:path ( rdf:type [ sh:inversePath rdf:type ] ) ; sh:maxCount 1"), TRIO, "step ^Type from a VALUE (class)"),
    "path_on_from_enumeration": (prop("sh:path ( cim:Switch.kind [ sh:inversePath cim:Switch.kind ] ) ; sh:maxCount 1"),
                                 TRIO + [(b, "Switch.kind", "SwitchKind.breaker", "eq") for b in ("b1", "b2")], "step ^Switch.kind from a VALUE (enum)"),
    # an xsd:time bound is valid SHACL in no value space the engines compare: pyshacl compares the times (#215)
    "range_time_bound": (prop('sh:path cim:Switch.switchOnTime ; sh:minInclusive "12:00:00"^^xsd:time'),
                         valued("Switch.switchOnTime", "11:00:00", "13:00:00"),
                         'sh:minInclusive "12:00:00"^^xsd:time not evaluated'),
    # node-level sh:equals: the focus node against a property's values (pyshacl: a finding per value)
    "member_equals_on_path": (prop("sh:path cim:IdentifiedObject.name ; sh:or ( [ sh:equals cim:IdentifiedObject.description ] )"),
                              TRIO, "node-level sh:equals not evaluated"),
    "node_level_equals": (f"{B} sh:equals cim:IdentifiedObject.name .", TRIO, "node-level sh:equals not evaluated"),
    # a literal sh:targetNode and a SPARQL target give focus nodes whose term kind the rows lack
    "node_level_literal_target_node": ('cim:V a sh:NodeShape ; sh:targetNode "B1" ; sh:datatype xsd:string ; sh:nodeKind sh:IRI .',
                                       TRIO, "node-level sh:datatype not evaluated"),
    "node_level_sparql_target": (sparql_target("SELECT DISTINCT ?this WHERE { ?s cim:IdentifiedObject.name ?this }",
                                               "sh:nodeKind sh:IRI ."), TRIO, "node-level sh:nodeKind not evaluated"),
    # no VALUE is a blank node (pyshacl: every value violates)
    "nodeKind_blank_node": (prop("sh:path cim:Equipment.EquipmentContainer ; sh:nodeKind sh:BlankNode"), TRIO,
                            "sh:nodeKind sh:BlankNode not evaluated"),
    "node_level_nodeKind_blank_node": (f"{B} sh:nodeKind sh:BlankNode .", TRIO, "sh:nodeKind sh:BlankNode not evaluated"),
    "qualified": (prop('sh:path cim:IdentifiedObject.name ; sh:qualifiedValueShape [ sh:pattern "^B" ] ; sh:qualifiedMinCount 1'),
                  TRIO, "sh:qualifiedMinCount"),
    # pyshacl rejects a bare-IRI sh:target (ShapeLoadError)
    "target_without_select": (f"cim:B a sh:NodeShape ; sh:target cim:SomeTarget ; {NAME_MIN}", TRIO, "sh:target not walked"),
    "or_over_unknown": (f"{B} sh:or ( [ sh:path cim:IdentifiedObject.name ; sh:uniqueLang true ] cim:Desc ) ." + DESCRIBED,
                        TRIO, "uses sh:uniqueLang"),
    # what only pyshacl evaluates, also below a logical operator (which would fire on every node)
    "expression": (f"{B} sh:expression [ sh:path cim:Switch.normalOpen ] .", TRIO, "sh:expression not evaluated"),
    "expression_in_not": (f"{B} sh:not [ sh:expression [ sh:path cim:Switch.normalOpen ] ] .", TRIO,
                          "holds a part that was not evaluated"),
    "constraint_component": (prop("sh:path cim:IdentifiedObject.name ; cim:maximum 1") + MAXIMUM, TRIO,
                             f"constraint component {CIM}Maximum not evaluated"),
    # variables without a value: $shapesGraph and $PATH on a node shape have none on pyshacl either
    "sparql_current_shape": (f"{B} sh:sparql [ sh:select 'SELECT $this ?value WHERE {{ BIND($currentShape AS ?value) }}' ] .",
                             TRIO, "sh:sparql with $currentShape not evaluated"),
    "sparql_shapes_graph": (f"{B} sh:sparql [ sh:select 'SELECT $this WHERE {{ GRAPH $shapesGraph {{ ?s ?p ?o }} }}' ] .",
                            TRIO, "sh:sparql with $shapesGraph not evaluated"),
    "sparql_path_on_node_shape": (f"{B} sh:sparql [ sh:select 'SELECT $this ?value WHERE {{ $this $PATH ?value }}' ] .",
                                  TRIO, "sh:sparql with $PATH not evaluated"),
    # a shape that refers back to itself: an operator over the reference is not evaluated
    "cycle_not": (f"{B} sh:not cim:B .", TRIO, "shape reference cycle"),
    "cycle_or": (f"{B} sh:or ( cim:B ) .", TRIO, "holds a part that was not evaluated"),
    "cycle_and_xone": (f"{B} sh:and ( cim:C ) . cim:C a sh:NodeShape ; sh:xone ( cim:B ) .", TRIO,
                       "holds a part that was not evaluated"),
    # a sh:sparql on value nodes that are no objects: literals, enumeration values, classes, a
    # literal sh:targetNode (pyshacl binds $this to the value itself)
    "sparql_below_literal": (sparql_below("cim:IdentifiedObject.name"), TRIO, "sh:sparql on value nodes"),
    "sparql_below_literal_not": (sparql_below("cim:IdentifiedObject.name", f"sh:not [ {NOT_URN} ]"), TRIO,
                                 "sh:sparql on value nodes"),
    "sparql_below_literal_property": (sparql_below("cim:IdentifiedObject.name", f"sh:node [ sh:property [ sh:path rdf:type ; "
                                                   f"{URN} ] ]"), TRIO, "step Type from a VALUE (literal)"),
    "sparql_below_enum": (sparql_below("cim:Switch.kind"), TRIO + [("b1", "Switch.kind", "SwitchKind.breaker", "eq")],
                          "sh:sparql on value nodes"),
    "sparql_below_type": (sparql_below("rdf:type"), TRIO, "sh:sparql on value nodes"),
    "sparql_below_via_type": (sparql_below("( cim:Equipment.EquipmentContainer rdf:type )"), TRIO,
                              "sh:sparql on value nodes"),
    # a text under a KEY the schema lacks, and one that a SPARQL target gives: only the data tells
    "sparql_below_undefined_text": (sparql_below("cim:Custom.note"), breaker("b1", ("Custom.note", "a note")), "sh:sparql on value nodes"),
    "sparql_below_undefined_text_not": (sparql_below("cim:Custom.note", f"sh:not [ {NOT_URN} ]"),
                                        breaker("b1", ("Custom.note", "a note")), "sh:sparql on value nodes"),
    "sparql_target_objects_of_undefined_text": (f"cim:B a sh:NodeShape ; sh:targetObjectsOf cim:Custom.note ; {URN} .",
                                                breaker("b1", ("Custom.note", "a note")), "sh:sparql on value nodes"),
    "sparql_target_of_texts": (sparql_target("SELECT DISTINCT ?this WHERE { ?s cim:IdentifiedObject.name ?this }", f"{URN} ."),
                               TRIO, "sh:sparql on value nodes"),
    "sparql_target_node_literal": (f'cim:B a sh:NodeShape ; sh:targetNode "B1" ; {URN} .', TRIO,
                                   "sh:sparql on value nodes"),
    "sparql_target_objects_of_literal": (f"cim:B a sh:NodeShape ; sh:targetObjectsOf cim:IdentifiedObject.name ; {URN} .",
                                         TRIO, "sh:sparql on value nodes"),
}


def known(reason, *cases):
    """One divergence, on every engine."""
    return {(case, engine): reason for case in cases for engine in ENGINES}


XFAIL = {
    **known("accepted: the datatype of a sh:in member is ignored, a decimal member is the number of an xsd:float value "
            "(pyshacl: two datatypes are never equal)", "in_numeric"),
    **known("accepted: numbers are compared as floats, 1.0 on an xsd:integer KEY too (pyshacl: no xsd:integer)",
            "in_integer_other_forms", "in_integer_above_float"),
    **known("accepted: a class member matches by its local name, also in another namespace than the schema's "
            "(pyshacl compares the IRIs)", "path_via_type_in_other_namespace", "has_value_class_other_namespace"),
    **known("open: a literal sh:in member matches an IRI by its local id, as on a reference path (pyshacl: no match)",
            "node_level_literal_member_on_iri"),
    **known("open: a literal that is an object's ID passes sh:class, as on a literal path (pyshacl: a literal has no class)",
            "node_level_class_on_literal_id"),
    **known("#186 pyshacl compares non-numeric values as text (accepted literal divergence)", "range_non_numeric"),
    **known("accepted: rdflib reads a dateTime text as an xsd:date, a date text as an xsd:dateTime midnight",
            "range_date_dateTime_text", "range_dateTime_date_text"),
    **known("accepted: pyshacl types the values from the schema, an xsd:string never compares with a date",
            "range_date_on_string"),
    **known("pyshacl (rdflib) reads no xsd:dateTimeStamp value: every value violates", "range_dateTimeStamp_bound"),
    **known("spec: the inverse of A/B is ^B/^A (pyshacl follows ^A/^B)", "path_inverse_of_sequence"),
    # SHACL: a pair whose comparison is not true violates — pyshacl reports none of these
    **known("spec: an unzoned dateTime does not compare with a zoned one (pyshacl: nothing; zoned vs unzoned: violation)",
            "pair_dateTime_unzoned_zoned"),
    **known("spec: a date does not compare with a dateTime (pyshacl: nothing)", "pair_date_dateTime"),
    **known("spec: a day the calendar lacks, an empty value, an other value that is not a date do not compare "
            "(pyshacl: nothing)", "pair_date_ill_typed"),
    **known("spec: a value that is not a number does not compare (pyshacl: nothing)", "pair_number_ill_typed"),
    **known("accepted: pyshacl reads a value the schema does not type as xsd:string, never compared with a date; "
            "the engines read it in the typed operand's space", "pair_date_one_side_typed"),
    **known("accepted: pyshacl types values from the schema only — an untyped value fails sh:datatype xsd:date and never "
            "compares with a date; the engines take the shape's sh:datatype as the path operand's space",
            "pair_date_shape_datatype"),
    **known("#186 pyshacl compares untyped values as text (accepted literal divergence)", "pair_number_no_schema_text"),
    **known("open: two xsd:string operands compare as numbers (pyshacl: as text)", "pair_strings"),
    # rdflib's evalLeftJoin re-checks an unmatched OPTIONAL without the left side's
    # variables, which inline VALUES do not declare (_vars), so another node's match drops the row
    **(known("rdflib SPARQL engine: OPTIONAL after VALUES drops the unmatched focus node",
             "sparql_constraint_optional_first") if triplets.sparql.get_engine("auto")[0] == "rdflib" else {}),
}


@functools.cache
def compiled(name):
    """One CompiledShapes per case for all four runs: blank-node labels (SOURCE_SHAPE
    of anonymous shapes) are new on every parse of the Turtle."""
    return triplets.validation.shacl.compile(parsed({**CASES, **SKIPPED}[name][0]))


def parsed(shape):
    import rdflib
    return rdflib.Graph().parse(data=PREFIX + shape, format="turtle")


# every case runs with the toy schema and its class tree, unless the case says otherwise
DEFAULTS = {"rdf_map": SCHEMA, "rdf_map_scope": "*", "inheritance": True}


def frame(rows):
    return pandas.DataFrame(rows, columns=["ID", "KEY", "VALUE", "INSTANCE_ID"])


def run(name, engine, **extra):
    """The case's canonical rows on *engine*."""
    _, rows, *rest = CASES[name]
    kwargs = {**DEFAULTS, **(rest[0] if rest else {}), **extra}
    return canon_violations(triplets.validation.shacl.validate(frame(rows), compiled(name), engine=engine, **kwargs))


# the date and dateTime range cases and the pair cases, whose values rdflib's literal
# normalisation rewrites (Z → +00:00, a date's zone dropped, fractions to six digits):
# pyshacl reads them with the lexical form kept
LEXICAL_VALUES = {case for case in CASES if case.startswith(("range_date_", "range_dateTime", "pair_"))}


@functools.cache
def reference(name):
    """pyshacl, pure: lexical=False (the supplement would repeat the pandas datatype rows).
    A LEXICAL_VALUES case loads its rows afresh with the normalisation off, in a cache
    scope: a normalised load of the same rows is not reused, its own load is not kept."""
    import rdflib
    if name not in LEXICAL_VALUES:
        return run(name, "pyshacl", lexical=False)
    normalize, rdflib.NORMALIZE_LITERALS = rdflib.NORMALIZE_LITERALS, False
    try:
        with triplets.cache_scope():
            triplets.clear_caches()
            return run(name, "pyshacl", lexical=False)
    finally:
        rdflib.NORMALIZE_LITERALS = normalize


def matrix():
    return [pytest.param(case, engine, id=f"{case}-{engine}",
                         marks=[pytest.mark.xfail(strict=True, reason=XFAIL[case, engine])] if (case, engine) in XFAIL else [])
            for case in CASES for engine in ENGINES]


@pytest.mark.parametrize("case, engine", matrix())
def test_matrix(case, engine):
    if engine != "pandas":
        pytest.importorskip(engine)
    assert run(case, engine) == reference(case)


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("case", [case for case in CASES if "nodeKind_blank_or_" in case or "nodeKind_iri_or_" in case
                                  or case.startswith(("closed_on_texts", "range_beyond_float"))])
def test_no_shape_is_skipped(case, engine):
    """The rows of these cases are the same without the rule: skipped_shapes shows that it ran."""
    if engine != "pandas":
        pytest.importorskip(engine)
    _, rows, *rest = CASES[case]
    found = triplets.validation.shacl.validate(frame(rows), compiled(case), engine=engine, **{**DEFAULTS, **(rest[0] if rest else {})})
    assert found.attrs["validation"]["skipped_shapes"] == []


@pytest.mark.parametrize("engine", ENGINES)
def test_bound_no_float_reads(engine):
    """rdflib reads sNaN as a decimal: the rule is left out and named, the others of the shape run."""
    if engine != "pandas":
        pytest.importorskip(engine)
    shapes = parsed(prop(f'sh:path cim:{END} ; sh:minInclusive "sNaN"^^xsd:decimal ; sh:maxInclusive 1'))
    found = triplets.validation.shacl.validate(frame(valued(END, "1", "2")), shapes, engine=engine, **DEFAULTS)
    assert list(zip(found["ID"], found["VIOLATION_TYPE"])) == [("b1", "sh:maxInclusive")]
    (skipped,) = found.attrs["validation"]["skipped_shapes"]
    assert 'sh:minInclusive "sNaN"^^xsd:decimal not evaluated' in skipped


@pytest.mark.parametrize("engine", ENGINES)
def test_inverse_path_beside_a_pattern_on_names(engine):
    """VALUEs that are KEY names (value_prefix ""): the pattern reads each as the IRI of the KEY, the inverse
    path beside it goes from the VALUE as it is."""
    pytest.importorskip(engine)
    shapes = parsed("cim:C a sh:NodeShape ; sh:targetObjectsOf cim:Ref.property ; sh:property [ "
                    "sh:path [ sh:inversePath cim:Ref.property ] ; sh:minCount 2 ] . "
                    + prop("sh:path cim:Ref.property ; sh:pattern '^http.*name$'"))
    rows = [row for name, key in (("b1", NAME), ("b2", NAME), ("b3", LEN)) for row in breaker(name, ("Ref.property", key))]
    found = triplets.validation.shacl.validate(frame(rows), shapes, engine=engine, rdf_map=NAME_PREFIXED, rdf_map_scope="*")
    assert set(zip(found["ID"], found["VIOLATION_TYPE"])) == {(LEN, "sh:minCount"), ("b3", "sh:pattern")}


@pytest.mark.parametrize("flavor", ["pandas", "duckdb"])
@pytest.mark.parametrize("engine", ENGINES)
def test_category_columns(engine, flavor):
    """IDs and VALUEs in a pandas category or DuckDB ENUM column: every target and step meets the same texts."""
    pytest.importorskip(engine)
    duckdb = pytest.importorskip("duckdb")
    for case in ("path_inverse", "path_sequence", "path_via_type", "path_sequence_then_inverse", "path_alternative_inverse",
                 *(case for case in CASES if case.startswith("target_"))):
        _, rows, *options = CASES[case]
        data = frame(rows).astype("category")
        if flavor == "duckdb":
            connection = duckdb.connect()
            connection.register("_rows", data)
            connection.execute("CREATE TABLE triplets AS SELECT * FROM _rows")   # the categories are ENUM columns
            data = connection
        found = triplets.validation.shacl.validate(data, compiled(case), engine=engine, **DEFAULTS | dict(*options))
        assert canon_violations(found) == reference(case)


@pytest.mark.parametrize("engine", ENGINES)
def test_target_node_without_data(engine):
    """No row, and rows without a VALUE: the columns of the data have no text type."""
    pytest.importorskip(engine)
    shapes = parsed(f"cim:B a sh:NodeShape ; sh:targetNode <urn:uuid:b9> ; {NAME_MIN}")
    for rows in ([], [("b1", NAME, None, "eq")]):
        found = triplets.validation.shacl.validate(frame(rows), shapes, engine=engine, **DEFAULTS)
        assert list(zip(found["ID"], found["VIOLATION_TYPE"])) == [("b9", "sh:minCount")]


@pytest.mark.parametrize("engine", ENGINES)
def test_count_beyond_int64(engine):
    pytest.importorskip(engine)
    for target in (B, f"cim:B a sh:NodeShape ; sh:targetSubjectsOf cim:{NAME} ;"):
        shapes = parsed(f"{target} sh:property [ sh:path cim:{NAME} ; sh:maxCount 99999999999999999999 ] ; "
                        f"sh:property [ sh:path cim:{NAME} ; sh:minCount 99999999999999999999 ] .")
        found = triplets.validation.shacl.validate(frame(breaker("b1", (NAME, "x"))), shapes, engine=engine, **DEFAULTS)
        assert list(zip(found["ID"], found["VIOLATION_TYPE"])) == [("b1", "sh:minCount")]


@pytest.mark.parametrize("engine", ENGINES)
def test_finding_per_instance(engine):
    """A finding of a stated triple is one row per instance that states it; every other one row."""
    if engine != "pandas":
        pytest.importorskip(engine)
    found = {}
    for object_id, key, _, violation_type, *_, instance in run("wrong_in_two_instances", engine):
        found.setdefault((object_id, key, violation_type), set()).add(instance)
    both = {"eq", "ssh"}
    assert found == {
        ("b1", DESC, "sh:pattern"): both, ("b1", LEN, "sh:datatype"): both, ("b1", CONT, "sh:class"): both,
        ("b1", "Switch.kind", "sh:in"): both, ("b1", "Type", "sh:in"): both, ("b1", NAME, "sh:minCount"): {None},
        ("b3", DESC, "sh:pattern"): {"ssh"}, ("b3", "Type", "sh:in"): {"ssh"}, ("b3", NAME, "sh:minCount"): {None},
        ("sub1", CONT, "sh:class"): {None}}


@pytest.mark.parametrize("engine", ["pyshacl", *ENGINES])
@pytest.mark.parametrize("shape, found", [
    # the bay in i2 has the name, the breaker in ID has the same one in i1
    (prop("sh:path cim:Equipment.EquipmentContainer ; sh:closed true ; sh:ignoredProperties ( rdf:type cim:Bay.VoltageLevel )"), ("b1", None)),
    (prop("sh:path cim:Equipment.EquipmentContainer ; sh:property [ sh:path cim:Bay.VoltageLevel ; sh:closed true ; "
          "sh:ignoredProperties ( rdf:type ) ]"), ("bay1", None)),
    # on a node shape the name is of the object in ID
    (f"{B} sh:closed true ; sh:ignoredProperties ( rdf:type cim:Equipment.EquipmentContainer ) .", ("b1", "i1"))],
    ids=["path", "path_below_a_path", "node_shape"])
def test_instance_of_a_closed_finding(engine, shape, found):
    """KEY and VALUE of a sh:closed finding on a path are of the value node: INSTANCE_ID stays empty, also when the
    object in ID has the same KEY and VALUE."""
    pytest.importorskip(engine)
    rows = (breaker("b1", (NAME, "same"), (CONT, "bay1"), instance="i1")
            + obj("bay1", "Bay", (NAME, "same"), ("Bay.VoltageLevel", "vl1"), instance="i2")
            + obj("vl1", "Substation", (NAME, "same"), instance="i2"))
    violations = triplets.validation.shacl.validate(frame(rows), parsed(shape), engine=engine, **DEFAULTS)
    row = violations.astype(object).where(violations.notna(), None)
    assert list(zip(row["ID"], row["KEY"], row["VALUE"], row["VIOLATION_TYPE"], row["INSTANCE_ID"])) == [
        (found[0], NAME, "same", "sh:closed", found[1])]


def test_xfail_entries_name_cases():
    assert {case for case, _ in XFAIL} <= set(CASES)


def test_pyshacl_names_the_qualified_components():
    _, rows, _ = SKIPPED["qualified"]
    violations = triplets.validation.shacl.validate(frame(rows), compiled("qualified"), engine="pyshacl",
                                                    rdf_map=SCHEMA,
                                                    rdf_map_scope="*", lexical=False)
    assert set(violations["VIOLATION_TYPE"]) == {"sh:qualifiedMinCount"}


@pytest.mark.parametrize("case, found", [("expression", {"b1", "b2", "b3"}), ("constraint_component", {"b1"}),
                                         ("sparql_current_shape", {"b1", "b2", "b3"}), ("sparql_shapes_graph", set()),
                                         ("sparql_path_on_node_shape", set()), ("cycle_or", set()), ("cycle_and_xone", set())])
def test_pyshacl_on_what_the_engines_leave_out(case, found):
    """pyshacl evaluates sh:expression, constraint components and $currentShape; the queries it
    has no value for and the operators over a reference back are left out and named, not an error
    that stops its run."""
    _, rows, note = SKIPPED[case]
    violations = triplets.validation.shacl.validate(frame(rows), compiled(case), engine="pyshacl", rdf_map=SCHEMA,
                                                    rdf_map_scope="*", lexical=False)
    assert set(violations["ID"]) == found
    assert {note in entry for entry in violations.attrs["validation"]["skipped_shapes"]} == (set() if found else {True})


def test_pyshacl_lexical_supplement_node_level():
    """The supplement's node-level sh:datatype finding repeats pyshacl's: one row."""
    _, rows = CASES["node_level_literal_datatype"]
    violations = triplets.validation.shacl.validate(frame(rows), compiled("node_level_literal_datatype"),
                                                    engine="pyshacl",
                                                    rdf_map=SCHEMA, rdf_map_scope="*")
    assert sorted(zip(violations["ID"], violations["VALUE"], violations["VIOLATION_TYPE"])) == [
        ("1", None, "triplets:lexicalForm"), ("abc", None, "sh:datatype")]
    # nor does it judge a focus node of unknown term kind: pyshacl's own finding only
    _, rows, _ = SKIPPED["node_level_literal_target_node"]
    violations = triplets.validation.shacl.validate(frame(rows), compiled("node_level_literal_target_node"),
                                                    engine="pyshacl",
                                                    rdf_map=SCHEMA, rdf_map_scope="*")
    assert list(violations["VIOLATION_TYPE"]) == ["sh:nodeKind"]


def test_pyshacl_lexical_supplement_names_no_skipped_shape():
    """The supplement runs on the pandas engine. What that engine leaves out, pyshacl evaluates: nothing is skipped."""
    shapes = parsed(prop(f"sh:path ( cim:{NAME} cim:{LEN} ) ; sh:datatype xsd:float"))
    skipped = {engine: triplets.validation.shacl.validate(frame(TRIO), shapes, engine=engine, **DEFAULTS)
               .attrs["validation"]["skipped_shapes"] for engine in ("pyshacl", "pandas")}
    assert skipped["pyshacl"] == []
    assert [f"sh:path step {LEN} from a VALUE (literal) not evaluated" in entry for entry in skipped["pandas"]] == [True]


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("case", SKIPPED)
def test_skipped(case, engine):
    """The engine reports nothing for the shape and names it in the run metadata."""
    if engine != "pandas":
        pytest.importorskip(engine)
    _, rows, note = SKIPPED[case]
    violations = triplets.validation.shacl.validate(frame(rows), compiled(case), engine=engine, rdf_map=SCHEMA,
                                                    rdf_map_scope="*")
    assert violations.empty
    meta = violations.attrs["validation"]
    if note:
        assert any(note in entry for entry in meta["skipped_shapes"] + meta["skipped_components"])


@pytest.mark.parametrize("engine", ["pyshacl", *ENGINES])
def test_run_metadata_is_plain(engine):
    """attrs["validation"] holds builtin values only — the violated shapes' definitions
    as text — and the SHACL report embeds the same definitions, blank nodes included."""
    import rdflib
    from rdflib.compare import isomorphic
    if engine != "pandas":
        pytest.importorskip(engine)
    case = "class"
    violations = triplets.validation.shacl.validate(frame(CASES[case][1]), compiled(case), engine=engine,
                                                    rdf_map=SCHEMA,
                                                    rdf_map_scope="*")
    meta = violations.attrs["validation"]
    assert len(violations) and meta["source_shapes"] and is_plain(violations.attrs)
    report = triplets.validation.shacl_report.violations_to_report_graph(violations)
    for shape in violations["SOURCE_SHAPE"].unique():   # an anonymous property shape
        node = rdflib.BNode(shape)
        assert (None, rdflib.URIRef("http://www.w3.org/ns/shacl#sourceShape"), node) in report
        assert isomorphic(report.cbd(node), compiled(case).graph.cbd(node))


# the objects the parsers add to every file; the namespace IRI is what a dangling-reference query finds
METADATA = (obj("d1", "Distribution", ("label", "grid/eq.xml"), ("fileName", "eq.xml"))
            + obj("n1", "NamespaceMap", ("cim", CIM), ("md", "http://iec.ch/TC57/61970-552/ModelDescription/1#")))
ONLY_MODEL_CLASSES = f"""cim:A a sh:NodeShape ; sh:targetSubjectsOf rdf:type ;
    sh:property [ sh:path rdf:type ; sh:in ( cim:Breaker cim:Bay ) ] .
cim:S a sh:NodeShape ; sh:targetClass cim:Bay ; sh:sparql [ sh:prefixes cim: ;
    sh:select 'SELECT $this ?value WHERE {{ ?value rdf:type ?class . FILTER (?class IN (cim:Distribution, cim:NamespaceMap)) }}' ] .
cim:T a sh:NodeShape ; sh:target [ a sh:SPARQLTarget ; sh:prefixes cim: ;
    sh:select 'SELECT DISTINCT ?this WHERE {{ ?this rdf:type ?class }}' ] ; {NAME_MIN}"""


@pytest.mark.parametrize("scope", [None, ["eq"]])
@pytest.mark.parametrize("engine", ["pyshacl", *ENGINES])
def test_parser_metadata_is_not_validated(engine, scope):
    """Distribution and NamespaceMap objects are no focus node, no value node and in no
    query's graph (targets, sh:in on rdf:type, sh:sparql, SPARQL target); the run still
    names the file from the Distribution label."""
    import rdflib
    if engine != "pandas":
        pytest.importorskip(engine)
    shapes = triplets.validation.shacl.compile(rdflib.Graph().parse(data=PREFIX + ONLY_MODEL_CLASSES, format="turtle"))
    violations = triplets.validation.shacl.validate(frame(TRIO + METADATA), shapes, engine=engine, rdf_map=SCHEMA,
                                                    rdf_map_scope="*", data_scope=scope, lexical=False)
    assert set(zip(violations["ID"], violations["VIOLATION_TYPE"])) == {
        ("sub1", "sh:in"), ("b2", "sh:minCount"), ("b3", "sh:minCount"), ("sub1", "sh:minCount")}
    assert violations.attrs["validation"]["source"] == ["grid/eq.xml"]


@pytest.mark.parametrize("schema", [NO_SCHEMA, DEFAULTS], ids=["no_schema", "schema"])
@pytest.mark.parametrize("engine", ENGINES)
def test_class_members_match_by_name(engine, schema):
    """The cim16 classes of every class constraint match the data's classes by name, also
    where the schema declares those names in the CIM100 namespace: every breaker is a focus
    node of the cim16 sh:targetClass (the sh:minCount finds the two without a description),
    none breaks sh:in / sh:hasValue, and sh:class cim16:Bay finds only the breaker in a
    substation. Engines only: pyshacl compares the IRIs and finds no focus node of these
    shapes (docs/validation.md, known limitations)."""
    if engine != "pandas":
        pytest.importorskip(engine)
    import rdflib
    shape = CIM16_CLASS_MEMBERS[:-1] + (f"; sh:property [ sh:path <{CIM16}IdentifiedObject.description> ; sh:minCount 1 ] "
                                        f"; sh:property [ sh:path <{CIM16}Equipment.EquipmentContainer> ; "
                                        f"sh:class <{CIM16}Bay> ] .")
    violations = triplets.validation.shacl.validate(frame(TRIO),
                                                    rdflib.Graph().parse(data=PREFIX + shape, format="turtle"),
                                                    engine=engine, **schema)
    assert sorted(zip(violations["ID"], violations["VIOLATION_TYPE"])) == [
        ("b1", "sh:minCount"), ("b2", "sh:class"), ("b3", "sh:minCount")]


@pytest.mark.parametrize("sparql_engine", ["rdflib", "oxigraph", "qlever"])
@pytest.mark.parametrize("engine", ["pyshacl", *ENGINES])
def test_sparql_values_keep_their_term_kind(engine, sparql_engine, monkeypatch):
    """The ?value bindings keep their term kind on every SPARQL engine, with and without
    max_workers: literals with their full text, a node and a class shortened."""
    pytest.importorskip({"pandas": "pandas", "pyshacl": "pyshacl", "polars": "polars", "duckdb": "duckdb"}[engine])
    if sparql_engine != "rdflib":
        pytest.importorskip({"oxigraph": "pyoxigraph", "qlever": "triplets.sparql._qlever"}[sparql_engine])
    monkeypatch.setattr(triplets.sparql._REGISTRY, "auto", [sparql_engine])
    expected = [("b1", "urn:uuid:b1", "literal"), ("b2", "http://example.org/x#y", "literal"), ("b3", "d", "literal")]
    for case, rows in (("sparql_constraint_literal_values", expected),
                       ("sparql_constraint_same_text_two_kinds", [("b1", "Breaker", "class"), ("b1", "Breaker", "literal")]),
                       ("sparql_constraint_type_values", [("b1", "Breaker", "class"), ("b1", "bay1", "reference"),
                                                          ("b2", "Breaker", "class"), ("b2", "sub1", "reference"),
                                                          ("b3", "Breaker", "class")])):
        for workers in (None, 2):
            violations = triplets.validation.shacl.validate(frame(CASES[case][1]), compiled(case), engine=engine,
                                                            lexical=False, **DEFAULTS,
                                                            **({} if engine == "pyshacl" else {"max_workers": workers}))
            assert sorted(zip(violations["ID"], violations["VALUE"], violations["VALUE_KIND"])) == rows


def test_sparql_results_are_read_as_terms(monkeypatch):
    """The results of a sh:sparql constraint and of a SPARQL target query tell a node from a text."""
    query, calls = triplets.sparql.query, []
    monkeypatch.setattr(triplets.sparql, "query", lambda data, text, **kwargs: (
        calls.append(("VALUES ?this" in text, kwargs.get("terms", False))) or query(data, text, **kwargs)))
    shape = sparql_target(HAS_CONTAINER, "sh:property [ sh:path cim:IdentifiedObject.name ; sh:sparql [ sh:prefixes cim: ; "
                                         "sh:select 'SELECT $this ?value WHERE { $this $PATH ?value }' ] ] .")
    import rdflib
    triplets.validation.shacl.validate(frame(TRIO), rdflib.Graph().parse(data=PREFIX + shape, format="turtle"),
                                       engine="pandas", **DEFAULTS)
    assert sorted(set(calls)) == [(False, True), (True, True)]   # (constraint query, terms)


@pytest.mark.parametrize("engine", ENGINES)
def test_sparql_on_texts_without_a_schema(engine):
    """Without an rdf_map the data tells which VALUEs are texts: the sh:sparql on them is left out and named
    once, the one on objects (an ID of the data, a UUID) and the other rules of the shape run."""
    if engine != "pandas":
        pytest.importorskip(engine)
    fails = "sh:sparql [ sh:select 'SELECT $this WHERE { }' ]"
    shapes = parsed(f"cim:T a sh:NodeShape ; sh:targetObjectsOf cim:IdentifiedObject.name ; {fails} ; sh:in ( 'B1' ) . "
                    f"cim:O a sh:NodeShape ; sh:targetObjectsOf cim:Equipment.EquipmentContainer ; {fails} . "
                    + prop(f"sh:path cim:IdentifiedObject.name ; sh:node [ {fails} ] ; sh:minCount 1"))
    rows = breaker("b1", (NAME, "B1"), (CONT, "bay1")) + breaker("b2", (NAME, "B2"), (CONT, A1)) + obj("bay1", "Bay")
    found = triplets.validation.shacl.validate(frame(rows), shapes, engine=engine, **NO_SCHEMA)
    assert sorted(zip(found["ID"], found["VIOLATION_TYPE"])) == [(A1, "sh:sparql"), ("B2", "sh:in"), ("bay1", "sh:sparql")]
    skipped = found.attrs["validation"]["skipped_shapes"]
    assert sum("sh:sparql on value nodes" in entry for entry in skipped) == 2   # cim:T and the sh:node shape
    # a reference to an object that is missing, with an ID that is no UUID, reads as a text: the whole KEY is left out
    found = triplets.validation.shacl.validate(frame(rows + breaker("b3", (CONT, "ghost"))), shapes, engine=engine, **NO_SCHEMA)
    assert "sh:sparql" not in set(found["VIOLATION_TYPE"])
    assert any(entry.startswith(f"{CIM}O: sh:sparql on value nodes") for entry in found.attrs["validation"]["skipped_shapes"])
    assert not triplets.validation.shacl.validate(frame(rows), shapes, engine=engine, **NO_SCHEMA,
                                                  components=["sh:sparql"], abort_on_first=True).empty


@pytest.mark.parametrize("engine", ["pyshacl", *ENGINES])
def test_sparql_solutions_are_findings_with_their_message(engine):
    """Nine classes, nine solutions, nine findings: the counts 1 and 2 repeat and
    only the class in the message tells those solutions apart."""
    if engine != "pandas":
        pytest.importorskip(engine)
    case = "sparql_constraint_message_variables"
    violations = triplets.validation.shacl.validate(frame(CASES[case][1]), compiled(case), engine=engine,
                                                    rdf_map=SCHEMA,
                                                    rdf_map_scope="*", lexical=False)
    assert len(violations) == 9 and set(violations["MESSAGE_SOURCE"]) == {"shacl"}
    assert sorted(violations["VALUE"].astype(str)) == ["1"] * 6 + ["2"] * 2 + ["5"]
    assert (f"The class {CIM}Breaker appears 5 times in the data graph (urn:uuid:bay1, {{?unbound}})."
            in set(violations["MESSAGE"]))


def test_pyshacl_validation_failure_is_a_note_row():
    """A query pyshacl does not accept (pre-bound $this missing from a nested SELECT) stops its
    run: one triplets:validationFailure Violation with pyshacl's reason, no crash; no data Violation."""
    import rdflib
    shape = PREFIX + """cim:V a sh:NodeShape ; sh:targetClass cim:Bay ; sh:sparql [ sh:prefixes cim: ; sh:select
        'SELECT $this ?value WHERE { { SELECT ?class (COUNT(?s) AS ?value) WHERE { ?s rdf:type ?class } GROUP BY ?class } }' ] ."""
    shapes = triplets.validation.shacl.compile(rdflib.Graph().parse(data=shape, format="turtle"))
    violations = triplets.validation.shacl.validate(frame(TRIO), shapes, engine="pyshacl", rdf_map=SCHEMA,
                                                    rdf_map_scope="*")
    assert violations[["ID", "VIOLATION_TYPE", "SEVERITY"]].values.tolist() == [[None, "triplets:validationFailure", "Violation"]]
    assert "pre-bound variables must be selected" in violations["MESSAGE"][0]
    assert not triplets.validation.report.has_violation(violations)
    assert violations.attrs["validation"]["skipped_shapes"] == [violations["MESSAGE"][0]]       # the run is partial
    import json
    run = json.loads(violations.validation.report.to_sarif(export_to_memory=True).read())["runs"][0]
    assert "pre-bound" in run["invocations"][0]["toolConfigurationNotifications"][0]["message"]["text"]
    back = triplets.validation.shacl_report.report_to_violations(
        triplets.validation.shacl_report.violations_to_report_graph(violations))
    assert list(back["VIOLATION_TYPE"]) == ["triplets:validationFailure"]


DCAT = "http://www.w3.org/ns/dcat#"
DCAT_SCHEMA = {"MD": {"Dataset": {"type": "Class", "namespace": DCAT}, "Distribution": {"type": "Class", "namespace": DCAT},
                      "distribution": {"type": "Association", "namespace": DCAT},
                      "title": attribute("xsd:string"), "license": attribute("xsd:string")}}
REAL_DISTRIBUTIONS = f"""@prefix dcat: <{DCAT}> .
cim:D a sh:NodeShape ; sh:targetClass dcat:Distribution ; sh:property [ sh:path cim:license ; sh:minCount 1 ] .
cim:S a sh:NodeShape ; sh:targetClass dcat:Dataset ;
    sh:property [ sh:path dcat:distribution ; sh:class dcat:Distribution ; sh:minCount 1 ] ;
    sh:sparql [ sh:prefixes cim: ; sh:select
        'SELECT $this ?value WHERE {{ $this <{DCAT}distribution> ?value . FILTER NOT EXISTS {{ ?value ?key ?object }} }}' ] ."""


@pytest.mark.parametrize("scope", [None, ["eq"]])
@pytest.mark.parametrize("engine", ["pyshacl", *ENGINES])
def test_distributions_of_the_data_are_validated(engine, scope):
    """A dcat:Distribution of the data is data: one with other properties than the parser
    writes, and one with a label only that a Dataset references. The parser's own object,
    which nothing references, is left out."""
    import rdflib
    if engine != "pandas":
        pytest.importorskip(engine)
    rows = (obj("ds1", "Dataset", ("title", "ds"), ("distribution", "real1"), ("distribution", "real2"))
            + obj("real1", "Distribution", ("title", "a manifest entry")) + obj("real2", "Distribution", ("label", "x.xml"))
            + METADATA)
    shapes = triplets.validation.shacl.compile(rdflib.Graph().parse(data=PREFIX + REAL_DISTRIBUTIONS, format="turtle"))
    violations = triplets.validation.shacl.validate(frame(rows), shapes, engine=engine, rdf_map=DCAT_SCHEMA,
                                                    rdf_map_scope="*", data_scope=scope, lexical=False)
    assert set(zip(violations["ID"], violations["VIOLATION_TYPE"])) == {("real1", "sh:minCount"), ("real2", "sh:minCount")}


@pytest.mark.parametrize("engine", ENGINES)
def test_metadata_row_without_id(engine, monkeypatch):
    """A Type row without an ID does not empty the run (duckdb: no NOT IN over a NULL),
    and a run that raises leaves no temp object on the connection."""
    if engine != "pandas":
        pytest.importorskip(engine)
    data = frame(TRIO + METADATA + [(None, "Type", "Distribution", "eq")])
    violations = triplets.validation.shacl.validate(data, compiled("target_class"), engine=engine, rdf_map=SCHEMA,
                                                    rdf_map_scope="*")
    assert set(violations["ID"]) == {"b2", "b3"}
    if engine == "duckdb":
        from _parity import make_duckdb
        connection = make_duckdb(frame(TRIO))
        from triplets.validation import shacl_duckdb
        monkeypatch.setattr(shacl_duckdb, "_create_names_table", lambda *args: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            triplets.validation.shacl.validate(connection, compiled("target_class"), engine="duckdb", data_scope=["eq"])
        left = connection.execute("SELECT table_name FROM information_schema.tables WHERE table_name LIKE '_shacl%'").fetchall()
        assert left == []


@pytest.mark.parametrize("engine", ENGINES)
def test_pair_of_no_xsd_numbers_never_compares(engine):
    """NaN and 1_0 (duckdb casts it to 10, and so does Python, which pyshacl goes by) compare
    with nothing, neither with another KEY's value nor with a bound: each is a finding."""
    if engine != "pandas":
        pytest.importorskip(engine)
    data = frame(paired(LEN, CUR, ("NaN", "1"), ("1", "NaN"), ("1_0", "20"), ("1", "2")))
    shapes = parsed(prop("sh:path cim:Conductor.length ; sh:lessThan cim:Switch.ratedCurrent"))
    found = triplets.validation.shacl.validate(data, shapes, engine=engine)
    assert sorted(found["ID"]) == ["b0", "b1", "b2"]
    shapes = parsed(prop("sh:path cim:Conductor.length ; sh:maxInclusive 20.0"))
    assert sorted(triplets.validation.shacl.validate(data, shapes, engine=engine)["ID"]) == ["b0", "b2"]


@pytest.mark.parametrize("engine", [*ENGINES, "pyshacl"])
def test_scope_is_one_id_or_several(engine, caplog):
    """One INSTANCE_ID, a list with a repeated one and the ID as another type give the same
    findings; an ID the data does not hold is logged."""
    if engine != "pandas":
        pytest.importorskip(engine)
    data = frame(breaker("b1", instance="7") + breaker("b2", instance="8"))
    shapes = parsed(prop("sh:path cim:IdentifiedObject.name ; sh:minCount 1"))
    for scope in ("7", ["7", "7"], [7]):
        assert triplets.validation.shacl.validate(data, shapes, data_scope=scope, engine=engine)["ID"].tolist() == ["b1"]
    assert not caplog.records
    assert triplets.validation.shacl.validate(data, shapes, data_scope=["9"], engine=engine).empty
    assert "no INSTANCE_ID 9 in the data" in caplog.text


@pytest.mark.parametrize("engine", ENGINES)
def test_narrower_form_has_its_own_message(engine):
    """The sh:message of a sh:datatype shape is about an invalid value; a narrower form keeps the built-in text."""
    if engine != "pandas":
        pytest.importorskip(engine)
    shapes = parsed(prop('sh:path cim:Conductor.length ; sh:datatype xsd:float ; sh:message "not a number"'))
    found = triplets.validation.shacl.validate(frame(LENGTHS), shapes, engine=engine).set_index("ID")["MESSAGE"]
    assert found["b3"] == "not a number" and "narrower" in found["b2"]


@pytest.mark.parametrize("engine", [*ENGINES, "pyshacl"])
def test_rows_with_a_null_id_or_value_change_no_finding(engine):
    """A null is no ID to refer to, no focus node and no value to compare."""
    if engine != "pandas":
        pytest.importorskip(engine)
    shapes = parsed(f'''{B} sh:property [ sh:path cim:Local.kind ; sh:nodeKind sh:IRI ] ,
        [ sh:path cim:IdentifiedObject.aliasName ; sh:hasValue "x" ] ,
        [ sh:path cim:IdentifiedObject.name ; sh:equals cim:IdentifiedObject.description ] ,
        [ sh:path cim:Conductor.length ; sh:lessThan cim:Switch.ratedCurrent ] ,
        [ sh:path cim:Equipment.EquipmentContainer ; sh:closed true ] .''')
    rows = breaker("b1", ("Local.kind", "plain"), (NAME, "a"), (DESC, "b"), (LEN, "3"), (CUR, "2"))
    nulls = [(None, "Type", "Breaker", "eq"), (None, NAME, "n", "eq")] + breaker("b2", (ALIAS, "x"), (NAME, None), (LEN, None), (CUR, "1"), (CONT, None))
    for data in (rows, rows + nulls):
        found = triplets.validation.shacl.validate(frame(data), shapes, engine=engine, **NO_SCHEMA)
        assert {(row.ID, row.VIOLATION_TYPE) for row in found.itertuples()} == {
            ("b1", "sh:nodeKind"), ("b1", "sh:hasValue"), ("b1", "sh:equals"), ("b1", "sh:lessThan")}


def test_findings_order_is_the_same_on_every_engine():
    """Rows of one KEY and component together, by ID: a report of the same data and shapes is diffable."""
    pytest.importorskip("polars")
    pytest.importorskip("duckdb")
    import rdflib
    shapes = triplets.validation.shacl.compile(rdflib.Graph().parse(
        data=f'{PREFIX}{B} {DESC_MIN} , [ sh:path cim:IdentifiedObject.name ; sh:minCount 1 ; sh:pattern "^x" ] .', format="turtle"))
    columns = ["KEY", "VIOLATION_TYPE", "ID", "VALUE"]
    orders = []
    for engine in [*ENGINES, "pyshacl"]:
        found = triplets.validation.shacl.validate(frame(TRIO[::-1]), shapes, engine=engine)
        orders.append([tuple(None if pandas.isna(value) else value for value in row) for row in found[columns].values])
    assert orders == orders[:1] * 4
    assert [row[:3] for row in orders[0]] == [
        (DESC, "sh:minCount", "b1"), (DESC, "sh:minCount", "b3"),
        (NAME, "sh:minCount", "b2"), (NAME, "sh:minCount", "b3"), (NAME, "sh:pattern", "b1")]


def test_findings_of_a_duckdb_table_come_in_one_order():
    """The rows of one finding follow the instances of the table, schema findings too; duckdb changes
    the order of a scan only for data of this size."""
    duckdb = pytest.importorskip("duckdb")
    import rdflib
    count, instances = 20_000, ["i3", "i1", "i2", "i0"]
    data = pandas.concat([pandas.DataFrame({"ID": [f"b{n}" for n in range(count)] * 2, "KEY": ["Type"] * count + [NAME] * count,
                                            "VALUE": ["Breaker"] * count + ["bad"] * count, "INSTANCE_ID": instance})
                          for instance in instances], ignore_index=True)
    connection = duckdb.connect()
    connection.register("source", data)
    connection.execute("CREATE TABLE triplets AS SELECT * FROM source")
    shapes = triplets.validation.shacl.compile(rdflib.Graph().parse(
        data=f'{PREFIX}{B} sh:property [ sh:path cim:IdentifiedObject.name ; sh:pattern "^x" ] .', format="turtle"))
    schema = {"EQ": {"Breaker": {"type": "Class", "parameters": [NAME]},
                     NAME: {"type": "Attribute", "xsd:type": "xsd:integer", "multiplicity": "0..1"}}}
    for validate in (lambda: triplets.validation.shacl.validate(connection, shapes),
                     lambda: triplets.validation.schema.validate_structure(connection, schema, rdf_map_scope="EQ")):
        found = validate()
        assert len(found) == count * 4 and found["INSTANCE_ID"].tolist() == instances * count


@pytest.mark.parametrize("engine", ENGINES)
def test_default_messages(engine):
    """The text of a finding whose shape has no sh:message, the same on every engine."""
    if engine != "pandas":
        pytest.importorskip(engine)
    name, length = "sh:path cim:IdentifiedObject.name", "sh:path cim:Conductor.length"
    shapes = parsed(f'''{B} sh:hasValue cim:other ;
        sh:property [ {name} ; sh:pattern "^x" ; sh:minLength 9 ; sh:maxLength 2 ; sh:in ( "x" "y" ) ; sh:hasValue "z" ;
                      sh:equals cim:IdentifiedObject.description ; sh:maxCount 0 ; sh:not [ sh:minLength 1 ] ] ,
                    [ sh:path cim:IdentifiedObject.aliasName ; sh:minCount 1 ] ,
                    [ sh:path cim:Equipment.EquipmentContainer ; sh:class cim:Bay ] ,
                    [ sh:path ( cim:Bay.VoltageLevel [ sh:alternativePath ( rdf:type cim:IdentifiedObject.name ) ] ) ; sh:minCount 1 ] ,
                    [ {length} ; sh:datatype xsd:float ; sh:nodeKind sh:IRI ] ,
                    [ sh:path cim:Switch.ratedCurrent ; sh:minInclusive 5 ; sh:lessThan cim:Conductor.length ] .
        cim:P a sh:NodeShape ; sh:targetClass cim:Breaker ; sh:closed true ; sh:ignoredProperties ( rdf:type {" ".join(
            "cim:" + key for key in (NAME, CONT, LEN, CUR, ALIAS))} ) ;
            sh:property [ sh:path cim:Equipment.EquipmentContainer ; sh:closed true ] .''')
    data = frame(breaker("b1", (NAME, "abc"), (CONT, "sub1"), (LEN, "abc"), (CUR, "4")) + breaker("b2", (LEN, "3"), (CUR, "4"), (NAME, "z"), (ALIAS, "a"))
                 + obj("sub1", "Substation", ("Bay.kind", "k")) + [("b1", "Switch.open", "o", "eq")])
    found = triplets.validation.shacl.validate(data, shapes, engine=engine)
    found = found[found["ID"] == "b1"].drop_duplicates(["KEY", "VIOLATION_TYPE"])
    texts = {(row.KEY, row.VIOLATION_TYPE): row.MESSAGE for row in found.itertuples()}
    assert texts == {
        (NAME, "sh:pattern"): "value does not match pattern '^x'", (NAME, "sh:minLength"): "value is shorter than 9 characters",
        (NAME, "sh:maxLength"): "value is longer than 2 characters", (NAME, "sh:in"): "value is not one of ['x', 'y']",
        (NAME, "sh:hasValue"): f"{NAME} does not have required value 'z'", (NAME, "sh:equals"): f"{NAME} does not equal {DESC}",
        (NAME, "sh:maxCount"): f"{NAME} occurs more than 0 time(s)", (NAME, "sh:not"): "value conforms to the negated shape",
        (ALIAS, "sh:minCount"): f"{ALIAS} occurs fewer than 1 time(s)", (CONT, "sh:class"): "referenced object is not of class Bay",
        (LEN, "sh:datatype"): "value is not a valid xsd:float", (LEN, "sh:nodeKind"): "value is not of node kind sh:IRI",
        (CUR, "sh:minInclusive"): "value is less than the minimum 5.0", (CUR, "sh:lessThan"): f"{CUR} is not less than {LEN}",
        ("Bay.VoltageLevel", "sh:minCount"):
            f"Bay.VoltageLevel/Type|Bay.VoltageLevel/{NAME} occurs fewer than 1 time(s)",   # the whole path
        ("Switch.open", "sh:closed"): "property is not allowed on a closed shape",
        ("Bay.kind", "sh:closed"): f"property of an object at {CONT} is not allowed on a closed shape",
        (None, "sh:hasValue"): "node is not 'http://iec.ch/TC57/CIM100#other'"}
