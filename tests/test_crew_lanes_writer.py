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


LOCKS = {}


@pytest.fixture(autouse=True)
def lock_dir(tmp_path):
    LOCKS["dir"] = tmp_path          # rex-4 nit: test locks live in tmp_path, never /tmp
    yield tmp_path


def run(proposed, existing_rows=()):
    projected = []
    written = cl.write(proposed, read_existing=lambda: list(existing_rows),
                       project=projected.append, lock_path=LOCKS["dir"] / "writer.lock")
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
                 lock_path=LOCKS["dir"] / "writer.lock")
    assert projected == []


# --- review fixes (eph-review-ptera-3) -------------------------------------------

from shantytown.quipu import QuipuRegistry, QuipuUnreachable, QuipuQueryRejected, QuipuNotQuipu


TEST_NS = "http://lanes.test/ontology/"


class FakeRegistry(QuipuRegistry):
    """The real _query_answer over a scripted _query: truncation is quipu's flag."""
    rows: list = []
    truncated = False
    error = None
    seen: list = []

    def __init__(self, *a, **k):
        self.server, self.onto, self.timeout = "http://quipu.test", TEST_NS, 1

    def _query(self, sparql):
        FakeRegistry.seen.append(sparql)
        if FakeRegistry.error:
            raise FakeRegistry.error
        self._last_query_truncated = FakeRegistry.truncated
        return FakeRegistry.rows


@pytest.fixture
def cli(monkeypatch, tmp_path, request):
    request_finalizers = []
    request.addfinalizer(lambda: [f() for f in request_finalizers])
    from shantytown import quipu
    monkeypatch.setattr(quipu, "QuipuRegistry", FakeRegistry)
    # Fixture rows are built under the namespace the CLI will bind.
    previous = cl.configure(TEST_NS)
    request_finalizers.append(lambda: cl.configure(previous["NS"]))
    FakeRegistry.rows, FakeRegistry.truncated, FakeRegistry.error, FakeRegistry.seen = [], False, None, []
    projected = []
    monkeypatch.setattr(cl, "_adapter_project", lambda task, graph: projected.append)
    spec = tmp_path / "lab.json"
    spec.write_text(json.dumps([{"name": "lab", "lead": "arnold", "selector": "lane:lab", "epic": "aegis-if9v",
                                 "band": "normal", "share": "0.5", "source": spec_source()}]))
    return spec, projected, tmp_path


def spec_source():
    return spec()[0].source


def test_a_truncated_existing_lane_read_refuses_the_write(cli, capsys):
    # Quipu returned only ops+product (0.50) of the real 0.75 and said truncated:
    # a 0.5 lane would pass on the partial set and break the cap on the real one.
    spec_file, projected, root = cli
    FakeRegistry.rows, FakeRegistry.truncated = triples(spec()[:2]), True
    code = cl.main(["write", str(spec_file), "--task", "aegis-if9v.1", "--root", str(root)])
    assert code == 3 and projected == []
    assert "UNKNOWN" in capsys.readouterr().out
    assert cl.main(["check"]) == 3                     # the consumer verb too


@pytest.mark.parametrize("error", [QuipuUnreachable("down"), QuipuNotQuipu("stranger"),
                                   QuipuQueryRejected("400"), OSError("reset")])
def test_read_failures_are_unknown_not_tracebacks(cli, capsys, error):
    spec_file, projected, root = cli
    FakeRegistry.error = error
    assert cl.main(["check"]) == 3
    assert cl.main(["write", str(spec_file), "--task", "t", "--root", str(root)]) == 3
    assert projected == [] and capsys.readouterr().out.count("UNKNOWN") == 2


def test_write_reads_the_graph_it_writes(cli):
    spec_file, projected, root = cli
    graph = "https://example.test/lanes"
    FakeRegistry.rows = triples(spec())                # that graph already holds 0.75
    assert cl.main(["write", str(spec_file), "--task", "t", "--graph", graph, "--root", str(root)]) == 2
    assert FakeRegistry.seen and all(f"GRAPH <{graph}>" in q for q in FakeRegistry.seen)
    assert projected == []
    with pytest.raises(cl.LaneRefused):
        cl.lane_triples("not an iri> } DROP")
    assert cl.main(["write", str(spec_file), "--task", "t", "--graph", "bad graph", "--root", str(root)]) == 2


def test_a_complete_read_admits_a_lane_within_the_cap(cli):
    spec_file, projected, root = cli
    spec_file.write_text(spec_file.read_text().replace('"0.5"', '"0.25"'))
    FakeRegistry.rows = triples(spec())
    assert cl.main(["write", str(spec_file), "--task", "t", "--root", str(root)]) == 0
    assert len(projected) == 1 and "crew-lane-lab" in projected[0]


@pytest.mark.parametrize("share", ["NaN", "sNaN", "Infinity", "-Infinity"])
def test_non_finite_shares_are_refused(share):
    with pytest.raises(cl.LaneRefused, match="not finite"):
        cl.Lane.from_dict({**json.loads((ROOT / "docs/knowledge/crew-lanes-initial.json").read_text())[0],
                           "share": share})
    hand = cl.to_turtle(spec()).replace('"0.10"^^', f'"{share}"^^')
    with pytest.raises(cl.Unknown):
        cl.read_lanes(triples(hand))



# --- rex-4: one lock per deployment -----------------------------------------------

@pytest.fixture
def deployment(tmp_path, monkeypatch):
    from shantytown import deployment as dep
    root = tmp_path / "dep" / ".shanty"
    root.mkdir(parents=True)
    deep = tmp_path / "dep" / "a" / "b"
    deep.mkdir(parents=True)
    monkeypatch.delenv("SHANTY_ROOT", raising=False)
    monkeypatch.setattr(dep, "read_pointer", lambda: None)
    return root, deep


def test_the_writer_lock_is_the_deployment_roots_from_any_directory(cli, deployment, monkeypatch):
    spec_file, projected, _ = cli
    root, deep = deployment
    taken = []
    real = cl.write
    monkeypatch.setattr(cl, "write", lambda *a, lock_path, **k: taken.append(lock_path) or real(*a, lock_path=lock_path, **k))
    for where in (deep, root.parent):                 # two operators, two directories
        monkeypatch.chdir(where)
        assert cl.main(["write", str(spec_file), "--task", "t", "--dry-run"]) == 0
        assert not (where / ".shanty").exists() or where == root.parent
    assert taken == [root / "crew-lanes" / "writer.lock"] * 2
    assert not (deep / ".shanty").exists()


def test_no_deployment_refuses_and_creates_nothing(cli, tmp_path, monkeypatch, capsys):
    from shantytown import deployment as dep
    spec_file, projected, _ = cli
    lonely = tmp_path / "nowhere"
    lonely.mkdir()
    monkeypatch.chdir(lonely)
    monkeypatch.delenv("SHANTY_ROOT", raising=False)
    monkeypatch.setattr(dep, "read_pointer", lambda: None)
    assert cl.main(["write", str(spec_file), "--task", "t"]) == 2
    assert "no shantytown deployment root" in capsys.readouterr().out
    assert not (lonely / ".shanty").exists() and projected == []


def test_shares_serialize_as_valid_xsd_decimal():
    lane = cl.Lane(**{**spec()[0].__dict__, "share": cl.Decimal("1E-7")})
    assert '"0.0000001"^^<http://www.w3.org/2001/XMLSchema#decimal>' in cl.to_turtle([lane])
    assert cl.read_lanes(triples([lane])) == [lane]


def test_check_with_a_bad_graph_is_a_usage_error(cli, capsys):
    assert cl.main(["check", "--graph", "not an iri"]) == 2
    out = capsys.readouterr().out
    assert out.startswith("usage:") and "UNKNOWN" not in out


# aegis-oo2: the namespace is the deployment's, never a literal in source.
# (The deployment's own value is compared on the tracking item as evidence.)
EXAMPLE_NS = "https://example.org/ontology/"


def test_a_namespace_renders_fixed_lane_iri_query_and_turtle():
    previous = cl.configure(EXAMPLE_NS)
    try:
        lane = cl.Lane.from_dict({"name": "Ops", "selector": "lane:ops", "lead": "lead-a", "epic": "item-1",
                                  "band": "normal", "share": "0.25", "source": "src-1"})
        assert lane.iri == "https://example.org/ontology/crew-lane-ops"
        assert cl.LANE_TRIPLES == (
            "SELECT ?lane ?p ?o WHERE { ?lane a <https://example.org/ontology/CrewLane> ; ?p ?o . "
            "VALUES ?p { <http://www.w3.org/2000/01/rdf-schema#label> "
            "<https://example.org/ontology/laneLead> <https://example.org/ontology/laneSelectorLabel> "
            "<https://example.org/ontology/laneEpic> <https://example.org/ontology/priorityBand> "
            "<https://example.org/ontology/minCapacityShare> <https://example.org/ontology/laneExecutor> "
            "<https://example.org/ontology/unattendedAfterHours> <http://www.w3.org/ns/prov#wasDerivedFrom> } }")
        turtle = cl.to_turtle([lane])
        assert ("<https://example.org/ontology/crew-lane-ops> a <https://example.org/ontology/CrewLane> ;\n" in turtle)
        assert ("    <https://example.org/ontology/laneLead> <https://example.org/ontology/lead-a> ;\n" in turtle)
        assert ("    <http://www.w3.org/ns/prov#wasDerivedFrom> <https://example.org/ontology/src-1> .\n" in turtle)
    finally:
        cl.configure(previous["NS"])


def test_main_binds_the_registry_namespace_and_restores_it(monkeypatch, tmp_path):
    from shantytown import quipu
    ns_a, ns_b = "https://a.example/ontology/", "https://b.example/ontology/"
    roots = []

    class Registry(FakeRegistry):
        def __init__(self, *a, root=None, **k):
            roots.append(root)
            self.server, self.onto, self.timeout = "http://quipu.test", ns_b, 1
    monkeypatch.setattr(quipu, "QuipuRegistry", Registry)
    previous = cl.configure(ns_a)
    try:
        lanes = [cl.Lane.from_dict({"name": "lab", "lead": "lead-a", "selector": "lane:lab", "epic": "item-1",
                                    "band": "normal", "share": "0.5", "source": "src-1"})]
        FakeRegistry.rows, FakeRegistry.truncated, FakeRegistry.error, FakeRegistry.seen = [], False, None, []
        cl.configure(ns_b)
        FakeRegistry.rows = triples(lanes)
        cl.configure(ns_a)
        root = tmp_path / "deployment"
        root.mkdir()
        assert cl.main(["check", "--root", str(root)]) == 0
        assert FakeRegistry.seen and all(f"<{ns_b}CrewLane>" in q and ns_a not in q for q in FakeRegistry.seen)
        assert roots == [root]
        assert cl.NS == ns_a and cl.LANE_TRIPLES.startswith(f"SELECT ?lane ?p ?o WHERE {{ ?lane a <{ns_a}CrewLane>")
    finally:
        cl.configure(previous["NS"])


def test_an_unconfigured_namespace_refuses(monkeypatch, capsys):
    from shantytown.quipu import DEFAULT_ONTO

    class Unconfigured(FakeRegistry):
        def __init__(self, *a, **k):
            self.server, self.onto, self.timeout = "http://quipu.test", DEFAULT_ONTO, 1
    monkeypatch.setattr("shantytown.quipu.QuipuRegistry", Unconfigured)
    assert cl.main(["check"]) == 2
    assert "not configured" in capsys.readouterr().out


def test_dry_run_stdout_is_turtle_only(cli, deployment, monkeypatch, capsys):
    spec_file, projected, _ = cli
    root, deep = deployment
    monkeypatch.chdir(deep)
    assert cl.main(["write", str(spec_file), "--task", "t", "--dry-run"]) == 0
    captured = capsys.readouterr()
    lines = [l for l in captured.out.splitlines() if l.strip()]
    assert lines and lines[-1].rstrip().endswith(" .")
    assert "would write" not in captured.out
    assert captured.err.startswith("would write: ")
    # A real write still reports on stdout.
    assert cl.main(["write", str(spec_file), "--task", "t"]) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("written: ") and captured.err == ""
