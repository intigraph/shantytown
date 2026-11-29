"""Validate the actual producer against its persistent SHACL source."""
from datetime import datetime, timezone
from pathlib import Path

import pytest
from pyshacl import validate
from rdflib import Graph, Literal, Namespace, RDF, RDFS, URIRef

from shantytown import operator_capture as oc

A = Namespace("http://aegis.gastown.local/ontology/")
SH = Namespace("http://www.w3.org/ns/shacl#")
SHAPES = Path(__file__).parents[1] / "docs/knowledge/operator-message.shapes.ttl"


def payload(tmp_path, *, recipient="worker", source_kind=oc.SOURCE_KIND,
            channel="inbox", text="operator words"):
    record = oc.capture(tmp_path, text, recipient=recipient, session="session",
                        channel=channel, source_kind=source_kind,
                        received_at=datetime(2026, 11, 28, tzinfo=timezone.utc),
                        writer=lambda *args: None)
    graph = Graph()
    for statement in ("message", "directive", "tracked:fixture-item"):
        graph.parse(data=oc.turtle(str(A), record, statement), format="turtle")
    return graph, URIRef(str(A) + record.key)


@pytest.mark.parametrize("recipient", ["", "worker"])
@pytest.mark.parametrize("source_kind", sorted(oc.SOURCE_KINDS))
@pytest.mark.parametrize("channel", ["pane-prompt", "inbox"])
@pytest.mark.parametrize("text", ["operator words", "Authorization: Bearer fixture-secret"])
def test_writer_conforms(tmp_path, recipient, source_kind, channel, text):
    graph, subject = payload(tmp_path, recipient=recipient, source_kind=source_kind,
                             channel=channel, text=text)
    shapes = Graph().parse(SHAPES)
    assert (A.OperatorMessageShape, SH.targetClass, A.OperatorMessage) in shapes
    # A target miss would otherwise make every validation vacuously green.
    assert (subject, RDF.type, A.OperatorMessage) in graph
    conforms, _, report = validate(graph, shacl_graph=shapes)
    assert conforms, report


@pytest.mark.parametrize("predicate,value", [
    (RDFS.label, None), (RDFS.comment, None), (A.receivedAt, None),
    (A.sessionId, None), (A.sourceKind, Literal("invented")),
    (A.sourceChannel, Literal("invented")), (A.receivedAt, Literal("yesterday")),
    (A.recipient, Literal("worker")), (A.textRedacted, Literal("yes")),
    (A.trackedBy, Literal("fixture-item")),
])
def test_shape_refuses_invalid_payload(tmp_path, predicate, value):
    graph, subject = payload(tmp_path)
    graph.remove((subject, predicate, None))
    if value is not None:
        graph.add((subject, predicate, value))
    conforms, _, _ = validate(graph, shacl_graph=Graph().parse(SHAPES))
    assert not conforms
