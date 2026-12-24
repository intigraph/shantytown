"""Exercise the proposed lane dataset, including cross-lane refusal cases."""
from pathlib import Path
import subprocess
import sys

import pytest
from pyshacl import validate
from rdflib import Graph, Literal, Namespace, RDF, XSD


ROOT = Path(__file__).parents[1]
SHAPES = Path(__file__).parents[1] / "docs/knowledge/crew-lane.shapes.ttl"
# Validate against the namespace declared by the published shape.
A = Namespace(dict(Graph().parse(SHAPES).namespaces())["a"])
Q = Namespace("https://quipu.dev/ontology/")
SH = Namespace("http://www.w3.org/ns/shacl#")


def lanes():
    graph = Graph().parse(ROOT / "docs/knowledge/crew-lanes-proposed.ttl")
    # Live Quipu supplies these existing reference types; keep them separate
    # from the lane write fixture so it cannot assert its own referents valid.
    for lead in (A.harding, A.dearing, A.owen, A.ellie):
        graph.add((lead, RDF.type, A.CrewMember))
    for epic in ('aegis-g68w', 'aegis-a3v', 'aegis-edu', 'aegis-1agh'):
        graph.add((A[epic], RDF.type, A.WorkItem))
    return graph


def conforms(graph):
    shapes = Graph().parse(SHAPES)
    assert (A.CrewLaneShape, SH.targetClass, A.CrewLane) in shapes
    return validate(graph, shacl_graph=shapes)[0]


def query():
    template = ROOT / "queries/crew-lanes-v1.ttl"
    rendered = subprocess.check_output(
        [sys.executable, ROOT / "scripts/publish_repository_share.py", "--render-query", template],
        env={"SHANTY_ONTO_NS": str(A)}, text=True,
    )
    stored = Graph().parse(data=rendered, format="turtle")
    subject = next(stored.subjects(Q.queryName, Literal("crew_lanes")))
    return str(stored.value(subject, Q.sparqlTemplate))


def test_four_lanes_with_all_fields_and_provenance():
    graph = lanes()
    assert len(set(graph.subjects(RDF.type, A.CrewLane))) == 4
    assert conforms(graph)
    rows = list(graph.query(query()))
    assert len(rows) == 4
    assert all(len(row.asdict()) == 10 for row in rows)
    assert {str(row.name): str(row.lead).removeprefix(str(A)) for row in rows} == {
        "ops": "harding", "product": "dearing", "command-center": "owen", "extras": "ellie",
    }
    assert {str(row.name): row.epic for row in rows} == {
        "ops": A['aegis-g68w'], "product": A['aegis-a3v'],
        "command-center": A['aegis-edu'], "extras": A['aegis-1agh'],
    }
    assert {str(row.name): str(row.min_capacity_share) for row in rows} == {
        "ops": "0.20", "product": "0.30", "command-center": "0.15", "extras": "0.10",
    }
    assert all(row.source == A['om-20261202T052808Z-d7db7a99ff9659e9'] for row in rows)


def test_the_shape_is_core_only_and_loadable_by_quipu():
    # Quipu refuses these predicates at registry load (SHACL-SPARQL and
    # computed defaults); one of them would refuse the whole set.
    shapes = Graph().parse(SHAPES)
    refused = {SH.sparql, SH.select, SH.ask, SH.defaultValue, SH.values, SH.condition}
    assert not {p for _, p, _ in shapes} & refused


def test_a_lane_iri_off_the_selector_form_is_refused_by_the_shape():
    graph = lanes()
    for p, o in list(graph.predicate_objects(A['crew-lane-ops'])):
        graph.add((A['ops-lane'], p, o))
    graph.remove((A['crew-lane-ops'], None, None))
    assert not conforms(graph)


@pytest.mark.parametrize("predicate,value", [
    (A.laneLead, Literal("harding")),
    (A.laneEpic, Literal("aegis-g68w")),
    (A.laneEpic, A.harding),
    (A.laneEpic, A['unknown-epic']),
    (A.laneLead, A['aegis-g68w']),
    (A.laneSelectorLabel, Literal("ops")),
    (A.priorityBand, Literal("extras")),
    (A.minCapacityShare, Literal("-0.1", datatype=XSD.decimal)),
    (A.minCapacityShare, Literal("0.25")),
    (A.laneExecutor, Literal("unknown")),
    (A.unattendedAfterHours, Literal(0)),
    (A.unattendedAfterHours, Literal("8")),
    (A.laneLead, None),
])
def test_invalid_lane_is_refused(predicate, value):
    graph = lanes()
    subject = A['crew-lane-ops']
    graph.remove((subject, predicate, None))
    if value is not None:
        graph.add((subject, predicate, value))
    assert not conforms(graph)


def test_query_keeps_incomplete_lanes_visible():
    graph = lanes()
    graph.remove((A['crew-lane-ops'], A.laneLead, None))
    rows = list(graph.query(query()))
    assert len(rows) == 4
    assert next(row for row in rows if str(row.name) == "ops").lead is None
