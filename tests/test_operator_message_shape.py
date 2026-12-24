"""Validate the actual producer against its persistent SHACL source."""
from datetime import datetime, timezone
from pathlib import Path

import pytest
from pyshacl import validate
from rdflib import Graph, Literal, Namespace, RDF, RDFS, URIRef

from shantytown import operator_capture as oc

SHAPES = Path(__file__).parents[1] / "docs/knowledge/operator-message.shapes.ttl"
# Validate against the namespace declared by the published shape.
A = Namespace(dict(Graph().parse(SHAPES).namespaces())["a"])
SH = Namespace("http://www.w3.org/ns/shacl#")


def payload(tmp_path, *, recipient="worker", source_kind=oc.SOURCE_KIND,
            channel="inbox", text="operator words"):
    record = oc.capture(tmp_path, text, recipient=recipient, session="session",
                        channel=channel, source_kind=source_kind,
                        received_at=datetime(2026, 11, 28, tzinfo=timezone.utc),
                        writer=lambda *args: None)
    graph = Graph()
    if source_kind == oc.MACHINE_KIND:
        # Machine notices share the local spool, but must never reach the
        # OperatorMessage shape as falsely attributed operator speech.
        assert record.text == text
        assert oc.load(tmp_path, record.key) == record
        assert record.owed() == []
        for statement in ("message", "directive", "tracked:fixture-item"):
            with pytest.raises(oc.CaptureRefused, match="machine notices are local records"):
                oc.turtle(str(A), record, statement)
        return graph, URIRef(str(A) + record.key)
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
    if source_kind == oc.MACHINE_KIND:
        assert len(graph) == 0
        return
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
