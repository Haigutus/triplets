"""rdflib reads a file with statements: Turtle, N-Triples, RDF/XML, JSON-LD. The columns are those of ``triplets.parser.turtle``."""
import io
import uuid

from collections import defaultdict
from functools import cache

import pandas
import rdflib

from rdflib.plugins.stores.memory import Memory

from .turtle import CONTEXT_FIELDS


class _InOrder(Memory):
    """The store of rdflib, with the triples of each graph in the order in which they are added: a graph gives them in the
    order of a set, another one in each run."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.in_order = defaultdict(dict)   # ID of the graph → its triples

    def add(self, triple, context, quoted=False):
        self.in_order[context.identifier][triple] = None
        super().add(triple, context, quoted)


def read_statements(content, syntax, base, blank_prefix):
    """As ``triplets.parser.turtle.read_statements``. The labels of the blank nodes are new in every call, without *blank_prefix*."""
    graph = rdflib.Graph(store=_InOrder())
    graph.parse(io.BytesIO(content), format=syntax, publicID=base)   # data= changes the line ends and refuses a BOM
    return statements(graph.store.in_order[graph.identifier]), dict(graph.namespaces())


def statements(triples):
    """The rdflib *triples* as the table."""
    instance = str(uuid.uuid4())
    context = cache(lambda *fields: dict(zip(CONTEXT_FIELDS, fields)))   # one dict for all rows with the same context
    return pandas.DataFrame([(texts(ID)[0], str(KEY), VALUE, instance, context(*fields))
                             for ID, KEY, term in triples for VALUE, *fields in [texts(term)]],
                            columns=["ID", "KEY", "VALUE", "INSTANCE_ID", "CONTEXT"], dtype=object)


def texts(term):
    """An rdflib *term* as VALUE and the fields of its CONTEXT."""
    if isinstance(term, rdflib.Literal):
        return str(term), "literal", term.datatype and str(term.datatype), term.language
    return (f"_:{term}", "blank", None, None) if isinstance(term, rdflib.BNode) else (str(term), "iri", None, None)
