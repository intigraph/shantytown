"""The serialized lane writer and the consumer re-check (Core shape + writer + reader)."""
import json
from decimal import Decimal
from pathlib import Path

import pytest
from pyshacl import validate
from rdflib import Graph, RDF, Namespace

from shantytown import crew_lanes as cl

ROOT = Path(__file__).parents[1]
A = Namespace(cl.NS)


def spec():
    return [cl.Lane.from_dict(row)
            for row in json.loads((ROOT / "docs/knowledge/crew-lanes-initial.json").read_text())]


def triples(lanes_or_turtle):
    """LANE_TRIPLES rows, as Quipu's verbose /query answers them."""
    text = lanes_or_turtle if isinstance(lanes_or_turtle, str) else cl.to_turtle(lanes_or_turtle)
    graph = Graph().parse(data=text, format="turtle")
    return [{"lane": str(r.lane), "p": str(r.p), "o": str(r.o)}
            for r in graph.query(cl.LANE_TRIPLES)]


def run(proposed, existing_rows=()):
    projected = []
    written = cl.write(proposed, read_existing=lambda: list(existing_rows),
                       project=projected.append, lock_path=Path("/tmp") / f"lanes-{id(projected)}.lock")
    return written, projected


def test_writer_output_conforms_to_the_core_shape_and_round_trips():
    written, [turtle] = run(spec())
    assert len(written) == 4
    graph = Graph().parse(data=turtle, format="turtle")
    for lead in ("harding", "dearing", "owen", "ellie"):
        graph.add((A[lead], RDF.type, A.CrewMember))
    for epic in ("aegis-g68w", "aegis-a3v", "aegis-edu", "aegis-1agh"):
        graph.add((A[epic], RDF.type, A.WorkItem))
    shapes = Graph().parse(ROOT / "docs/knowledge/crew-lane.shapes.ttl")
    assert validate(graph, shacl_graph=shapes)[0]
    assert cl.read_lanes(triples(turtle)) and set(cl.read_lanes(triples(turtle))) == set(spec())
    assert sum(lane.share for lane in spec()) == Decimal("0.75")


def test_a_duplicate_selector_collapses_to_one_node():
    ops = spec()[0]
    again = cl.Lane.from_dict({"name": "ops", "lead": "harding", "selector": " LANE:Ops ",
                               "epic": "aegis-g68w", "band": "normal", "share": "0.20",
                               "source": ops.source})
    assert again.iri == ops.iri == cl.NS + "crew-lane-ops"
    written, [turtle] = run([ops, again])
    assert written == [ops.iri]
    assert len(set(Graph().parse(data=turtle, format="turtle").subjects(RDF.type, A.CrewLane))) == 1
    # Restating an existing lane writes nothing; changing it is refused.
    assert run([again], triples([ops])) == ([], [])
    with pytest.raises(cl.LaneRefused, match="conflicting restatement"):
        run([cl.Lane(**{**ops.__dict__, "share": Decimal("0.25")})], triples([ops]))


def test_floors_summing_above_one_are_refused_by_the_writer():
    existing = triples(spec())                 # 0.75 already allocated
    extra = cl.Lane.from_dict({"name": "lab", "lead": "arnold", "selector": "lane:lab",
                               "epic": "aegis-if9v", "band": "normal", "share": "0.26",
                               "source": spec()[0].source})
    with pytest.raises(cl.LaneRefused, match="sum to 1.01"):
        run([extra], existing)
    # The same lane at the cap is admitted; the whole set is what is checked.
    written, _ = run([cl.Lane(**{**extra.__dict__, "share": Decimal("0.25")})], existing)
    assert written == [cl.NS + "crew-lane-lab"]


@pytest.mark.parametrize("mutate", ["share", "selector", "identity", "second-value"])
def test_a_hand_written_violating_set_reads_as_unknown(mutate):
    turtle = cl.to_turtle(spec())
    if mutate == "share":                       # floors sum to 1.01
        turtle = turtle.replace('"0.10"^^', '"0.36"^^')
    elif mutate == "selector":                  # a second node claims lane:ops
        turtle += cl.to_turtle([spec()[0]]).replace("crew-lane-ops>", "crew-lane-ops2>")
    elif mutate == "identity":                  # IRI does not follow its selector
        turtle = turtle.replace("crew-lane-extras>", "extras-lane>")
    else:                                       # a singleton with two values
        turtle += f'\n<{cl.NS}crew-lane-ops> <{cl.NS}laneLead> <{cl.NS}dearing> .\n'
    with pytest.raises(cl.Unknown):
        cl.read_lanes(triples(turtle))


@pytest.mark.parametrize("rows,truncated", [(None, False), ([], False), ([{"lane": "x"}], False),
                                            (None, True)])
def test_failed_empty_or_partial_reads_are_unknown(rows, truncated):
    with pytest.raises(cl.Unknown):
        cl.read_lanes(rows, truncated=truncated)


def test_an_unreadable_existing_set_refuses_before_any_write():
    def broken():
        raise cl.Unknown("lane read failed")
    projected = []
    with pytest.raises(cl.Unknown):
        cl.write(spec(), read_existing=broken, project=projected.append,
                 lock_path=Path("/tmp/lanes-broken.lock"))
    assert projected == []
