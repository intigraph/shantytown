"""Exercise both readers with the actual capture writer's RDF."""
from types import SimpleNamespace

import pytest
from rdflib import Graph, Namespace, RDF, URIRef

from shantytown import directive_rank, job_context, operator_capture, recruit, seeds_plate

X = Namespace("https://example.invalid/ontology/")
Q = Namespace(operator_capture.QUECHUA)


@pytest.fixture(params=[False, True], ids=["forward", "reverse"])
def capture(request, monkeypatch):
    monkeypatch.setenv("SHANTY_ONTO_NS", str(X))
    monkeypatch.setenv("QUIPU_SERVER", "http://graph.invalid")
    graph = Graph()
    record = operator_capture.Record("message", "Handle the request", "2026-01-01T00:00:00Z",
                                     "recipient", "session", "pane-prompt")
    for statement in ("message", "directive", "tracked:task.1"):
        graph.parse(data=operator_capture.turtle(str(X), record, statement), format="turtle")
    graph.parse(data=f"""
        @prefix x: <{X}> .
        @prefix q: <{Q}> .
        x:claimed a q:Directive, x:OperatorMessage ; x:sourceKind "operator-claimed" ;
            q:aboutWorkItem x:task.1, x:claimedItem .
        x:evidence a q:Directive ; q:aboutWorkItem x:task.1, x:ordinary .
        x:note a x:OperatorMessage ; x:sourceKind "operator-verbatim" ;
            q:aboutWorkItem x:task.1, x:noteItem .
        x:rule a q:Directive ; q:trackedBy x:tracked .
    """, format="turtle")

    def ask(server, name, params, task, timeout):
        node = URIRef(params["entity"])
        if name == "references_to":
            rows = [{"s": str(s), "p": str(p)} for s, p in graph.subject_predicates(node)]
        else:
            rows = [{"p": str(p), "o": str(o)} for p, o in graph.predicate_objects(node)]
        rows.sort(key=str, reverse=request.param)
        return dict(rows=rows[:params["limit"]], truncated=len(rows) > params["limit"])

    def query(proof, sparql, timeout):
        rows = [{"target": str(r.target)} for r in graph.query(sparql)]
        return dict(rows=rows, count=len(rows), truncated=False)

    monkeypatch.setattr(seeds_plate, "root_context_query", query)
    return graph, ask, request.param


def test_capture_precedes_ordinary_evidence_in_last_slot(capture):
    graph, ask, _ = capture
    explicit = ["urn:first", "urn:second"]

    def last():
        snapshot = job_context.collect(None, "task.1", explicit, ask=ask)
        return snapshot["nodes"][-1]["iri"]

    assert last() == str(X.message)
    graph.remove((X.message, RDF.type, X.OperatorMessage))
    assert last() != str(X.message)


def test_only_direct_verified_links_change_recruit_order(capture):
    graph, _, reverse = capture
    tracker = SimpleNamespace(prove_store=lambda: object())
    ids = ["ordinary", "claimedItem", "noteItem", "task.1", "task.1.2", "tracked"]
    rows = [dict(id=i, status="open", priority=2, labels=["repo:o/n"], rank=str(n),
                 directive_links=["stale"], parent="task.1" if i == "task.1.2" else None)
            for n, i in enumerate(ids)]
    if reverse:
        rows.reverse()

    def promoted():
        picks = recruit.rank(rows, recruit.State(pr_heads={"o/n": []}),
                             read_directives=lambda keys: directive_rank.recruitment_links(tracker, keys))
        return [p["item"] for p in picks if p["tier"] == "directive"]

    assert promoted() == ["task.1", "tracked"]
    graph.remove((X.message, Q.aboutWorkItem, X["task.1"]))
    assert promoted() == ["tracked"]


def test_stale_or_over_budget_capture_cannot_supply_a_bonus(capture, monkeypatch):
    _, ask, _ = capture
    tracker = SimpleNamespace(prove_store=lambda: object())
    query = seeds_plate.root_context_query
    monkeypatch.setattr(seeds_plate, "root_context_query",
                        lambda *args: dict(query(*args), stale=True))
    assert directive_rank.recruitment_links(tracker, ["task.1"]) is None

    def stale(server, name, params, task, timeout):
        result = ask(server, name, params, task, timeout)
        if params["entity"] == str(X.message):
            result["stale"] = True
        return result

    explicit = ["urn:first", "urn:second"]
    snapshot = job_context.collect(None, "task.1", explicit, ask=stale)
    assert snapshot["nodes"][-1]["iri"] != str(X.message)
    assert "UNKNOWN" in str(snapshot["warnings"])
    snapshot = job_context.collect(None, "task.1", explicit + ["urn:third"], ask=ask)
    assert [n["iri"] for n in snapshot["nodes"]] == [str(X["task.1"]), *explicit, "urn:third"]
