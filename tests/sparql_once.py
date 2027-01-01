"""Ask an in-memory graph without parsing the same query text again.

The product builds a handful of query texts and asks them many times. rdflib parses
a text on every call, and for the long ones that cost more than the answer. A parsed
query holds no data: rdflib's own `prepareQuery` exists to use one on many graphs.
"""
from functools import lru_cache

from rdflib import Graph
from rdflib.plugins.sparql import prepareQuery


@lru_cache(maxsize=None)
def _parsed(text):
    return prepareQuery(text, initNs=dict(Graph().namespaces()))


def ask(graph, text):
    return graph.query(_parsed(text))
