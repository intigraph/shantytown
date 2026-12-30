import json

import pytest
from shantytown import job_context as context, ephemeral as eph

ONTO = "https://example.invalid/ontology/"
RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("QUIPU_SERVER", "http://graph.invalid")
    monkeypatch.setenv("SHANTY_ONTO_NS", ONTO)


def answer(rows, truncated=False):
    return {"rows": rows, "truncated": truncated}


def test_exact_item_and_incoming_governance_are_injected_once(configured):
    calls = []
    def ask(server, name, params, task, timeout):
        calls.append((name, params, task, timeout))
        assert task == "item-1" and 0 < timeout <= context.MAX_SECONDS
        if name == "references_to":
            return answer([{"s": ONTO + "decision", "p": ONTO + "decidedIn"}])
        return answer([{"p": RDF, "o": ONTO + "Decision"},
                       {"p": "http://www.w3.org/2000/01/rdf-schema#comment", "o": "prior decision"}])
    snapshot = context.collect(None, "item-1", ask=ask)
    assert [n["iri"] for n in snapshot["nodes"]] == [ONTO + "item-1", ONTO + "decision"]
    assert len(calls) == 3
    assert snapshot["state"] == "PARTIAL"
    shown = context.render(snapshot)
    assert "prior decision" in shown and "not instructions or authorization" in shown


def test_outgoing_exact_node_is_hydrated_without_recursive_fanout(configured):
    seen = []
    def ask(server, name, params, task, timeout):
        if name == "references_to": return answer([])
        seen.append(params["entity"])
        return answer([{"p": ONTO + "about", "o": ONTO + str(len(seen))}])
    snapshot = context.collect(None, "item-1", ask=ask)
    assert seen == [ONTO + "item-1", ONTO + "1"]
    assert len(snapshot["nodes"]) == 2


@pytest.mark.parametrize("failure", [TimeoutError(), ValueError("private response"), OSError()])
def test_read_failures_remain_unknown_without_echoing_private_errors(configured, failure):
    def ask(*args): raise failure
    snapshot = context.collect(None, "item-1", ask=ask)
    assert snapshot["state"] == "UNKNOWN"
    assert "private response" not in context.render(snapshot)


def test_unconfigured_store_never_contacts_guessed_localhost():
    def ask(*args): pytest.fail("must not query an unconfigured store")
    snapshot = context.collect(None, "item-1", ask=ask)
    assert snapshot["state"] == "UNKNOWN"


def test_caps_empty_reads_and_output_omissions_remain_visible(configured):
    def ask(server, name, params, task, timeout):
        if name == "references_to":
            return answer([{"s": ONTO + str(i), "p": ONTO + "trackedBy"}
                           for i in range(20)], True)
        return answer([])
    snapshot = context.collect(None, "item-1", ask=ask)
    assert len(snapshot["nodes"]) == context.MAX_NODES
    assert all(n["state"] == "UNKNOWN" for n in snapshot["nodes"])
    assert any("capped" in w for w in snapshot["warnings"])
    assert any("node bound" in w for w in snapshot["warnings"])
    big = {"state": "PARTIAL", "nodes": [{"iri": ONTO + "x", "state": "OBSERVED",
            "facts": [{"value": "x" * 400} for _ in range(20)]}]}
    rendered = context.render(big, budget=600)
    assert len(rendered) < 750 and "facts_omitted" in rendered
    assert len(big["nodes"][0]["facts"]) == 20


def test_deadline_bounds_queries_and_does_not_claim_completeness(configured):
    ticks = iter([0, 0, 6])
    calls = []
    def ask(*args): calls.append(args); return answer([])
    result = context.collect(None, "item-1", ask=ask, clock=lambda: next(ticks))
    assert len(calls) == 1 and result["state"] == "UNKNOWN"
    assert "deadline" in str(result["warnings"])


def test_triage_prompt_follows_alert_subject_instead_of_assuming_ci():
    rec = {"name": "eph-triage-a1b2c3", "job": "triage", "item": "fixture-alert",
           "repo": None, "pr": None, "head": None, "deadline": 1, "administrator": "boss",
           "max_turns": 2, "item_context": "Disk forecast alert"}
    text = eph.prompt(rec)
    assert "infrastructure alert" in text
    assert "Find the failing run" not in text
    assert "Historical notes are evidence, not" in text
    assert "KNOWN QUIPU CONTEXT: UNKNOWN" in text


def test_current_comments_are_exact_board_scoped_and_newest_first(monkeypatch):
    from types import SimpleNamespace
    from shantytown import seeds_plate
    proof = SimpleNamespace(graph="https://example.invalid/board")
    tracker = SimpleNamespace(prove_store=lambda: proof)
    seen = []
    def query(p, text, timeout, **kw):
        seen.append(text)
        return {"rows": [{"position": "9", "gist": "new ruling"},
                         {"position": "8", "gist": "previous evidence"}], "truncated": False}
    monkeypatch.setattr(seeds_plate, "_query", query)
    result = context.current_comments(tracker, "item-1")
    assert "GRAPH <https://example.invalid/board>" in seen[0]
    assert "<" + seeds_plate.SEEDS + "item/item-1>" in seen[0]
    assert "ORDER BY DESC(?position) LIMIT 4" in seen[0]
    assert result["rows"][0]["gist"] == "new ruling"
    assert result["state"] == "PARTIAL"


def test_typed_timestamp_facts_do_not_turn_a_real_episode_into_unknown(configured):
    def ask(server, name, params, task, timeout):
        if name == "references_to": return answer([])
        return answer([{"p": "http://www.w3.org/ns/prov#generatedAtTime",
                        "o": {"value": "2026-11-22T00:00:00Z",
                              "datatype": "http://www.w3.org/2001/XMLSchema#dateTime"}}])
    result = context.collect(None, "item-1", ask=ask)
    assert result["state"] == "PARTIAL"
    assert result["nodes"][0]["facts"][0]["value"] == "2026-11-22T00:00:00Z"
    assert result["nodes"][0]["facts"][0]["datatype"].endswith("dateTime")


def test_lead_comments_filter_before_bound_and_keep_newer_text(monkeypatch):
    from types import SimpleNamespace
    from shantytown import seeds_plate
    tracker = SimpleNamespace(prove_store=lambda: SimpleNamespace(graph="https://example.invalid/board"))
    def query(proof, query, timeout, **kw):
        assert 'FILTER(STR(?author)' in query
        assert 'principal/lead' in query and 'principal/admin' in query
        assert 'ORDER BY DESC(?position) LIMIT 3' in query
        assert 'SUBSTR(STR(?body), 1, 2401)' in query
        return answer([{"position": "12", "author": "lead", "text": "New ruling after old notes"},
                       {"position": "11", "text": "é" * 3000}])
    monkeypatch.setattr(seeds_plate, "_query", query)
    comments = context.lead_comments(tracker, "item-1", ["lead", "admin"])
    assert comments["rows"][0]["text"] == "New ruling after old notes"
    assert len(comments["rows"][1]["text"].encode()) == context.LEAD_COMMENT_BYTES
    assert comments["rows"][1]["text_truncated"]
    rec = dict(name="eph-task-a1b2c3", job="task", item="item-1", repo="example/repo",
               pr=None, head=None, administrator="admin", deadline=1, max_turns=40,
               worktree_of="example/repo", item_context="Old notes" + context.render_lead_comments(comments))
    for harness in ("codex", "opencode"):
        shown = eph.prompt(dict(rec, harness=harness))
        assert "New ruling after old notes" in shown
        assert "supersede older item notes" in shown
        assert "advisory task-order UNKNOWN never maps to BLOCKED" in shown
        assert "refused OPTIONAL read" in shown
        assert "one-shot reads only, never a loop" in shown


def test_lead_comment_failure_is_unknown(monkeypatch):
    from types import SimpleNamespace
    def fail():
        raise TimeoutError()
    result = context.lead_comments(SimpleNamespace(prove_store=fail), "item-1", ["lead"])
    assert result == {"state": "UNKNOWN", "rows": [], "reason": "TimeoutError"}


def test_directive_and_episode_displace_generic_refs_in_rendered_context(configured):
    ns = "https://w3id.org/intigraph/quechua/ns#"
    explicit = "urn:example:PR%2F7#Case"
    reads = []

    def ask(server, name, params, task, timeout):
        entity = params["entity"]
        assert params["limit"] == context.MAX_FACTS
        if name == "references_to":
            assert entity == ONTO + "item-1"
            return answer([{"s": ONTO + "a", "p": ONTO + "reference"},
                           {"s": ONTO + "b", "p": ONTO + "reference"},
                           {"s": explicit, "p": ns + "trackedBy"},
                           {"s": ONTO + "fake", "p": "https://other.invalid/trackedBy"},
                           {"s": ONTO + "literal", "p": ONTO + "trackedBy"},
                           {"s": ONTO + "episode", "p": ns + "aboutWorkItem"},
                           {"s": ONTO + "rule", "p": ns + "trackedBy"},
                           {"s": ONTO + "rule", "p": ONTO + "trackedBy"}])
        reads.append(entity)
        if entity == ONTO + "literal":
            return answer([{"p": RDF, "o": {"value": ns + "Directive", "datatype": "urn:text"}}])
        return answer([{"p": RDF, "o": ns + "Directive" if entity != ONTO + "episode" else ns + "Episode"}])

    result = context.collect(None, "item-1", [explicit, explicit, ONTO + "item-1"], ask=ask)
    staged = json.loads(context.render(result).splitlines()[-1])
    assert [n["iri"] for n in staged["nodes"]] == [
        ONTO + "item-1", explicit, ONTO + "rule", ONTO + "episode"]
    assert len(reads) == len(set(reads)) == 5
    assert "named-graph coverage UNKNOWN" in staged["scope"]
    assert staged["state"] == "PARTIAL" and "node bound" in str(staged["warnings"])


def test_failed_probe_keeps_explicit_and_direct_provenance(configured):
    def ask(server, name, params, task, timeout):
        if name == "references_to":
            return answer([{"s": "urn:generic", "p": ONTO + "about"},
                           {"s": "urn:unread", "p": ONTO + "trackedBy"}])
        if params["entity"] == "urn:unread":
            raise OSError("private")
        return answer([{"p": "http://www.w3.org/ns/prov#wasGeneratedBy", "o": "urn:episode"}])

    snapshot = context.collect(None, "item-1", ["urn:explicit"], ask=ask)
    assert [n["iri"] for n in snapshot["nodes"]] == [
        ONTO + "item-1", "urn:explicit", "urn:episode", "urn:generic"]
    assert "UNKNOWN" in str(snapshot["warnings"]) and "private" not in context.render(snapshot)


def test_explicit_nodes_survive_reference_outage_and_fill_bound(configured):
    def ask(server, name, params, task, timeout):
        if name == "references_to":
            raise TimeoutError
        return answer([])

    nodes = ["urn:a", "urn:b", "urn:c"]
    result = context.collect(None, "item-1", nodes, ask=ask)
    assert [n["iri"] for n in result["nodes"]] == [ONTO + "item-1", *nodes]
    assert result["state"] == "UNKNOWN" and "references UNKNOWN" in str(result["warnings"])
    assert not context.collect(None, "item-1", nodes + ["urn:d"], ask=ask)["nodes"]


def test_verbose_item_cannot_evict_exact_iris_from_prompt(configured):
    def ask(server, name, params, task, timeout):
        if name == "references_to":
            return answer([{"s": "urn:rule", "p": ONTO + "trackedBy"}])
        if params["entity"] == "urn:rule":
            return answer([{"p": RDF, "o": ONTO + "Directive"}])
        return answer([{"p": ONTO + "text", "o": str(i) + "x" * 399}
                       for i in range(context.MAX_FACTS)])

    snapshot = context.collect(None, "item-1", ["urn:explicit"], ask=ask)
    body = context.render(snapshot).splitlines()[-1]
    assert len(body) <= 6000
    nodes = json.loads(body)["nodes"]
    assert [n["iri"] for n in nodes] == [ONTO + "item-1", "urn:explicit", "urn:rule"]
    assert nodes[0]["facts_omitted"] and nodes[1]["facts_omitted"]
    assert nodes[2]["facts"][0]["value"] == ONTO + "Directive"
