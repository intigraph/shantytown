"""Exact owner reads tolerate unrelated commits, never membership changes."""
import json
from http.client import HTTPResponse
from io import BytesIO
from urllib.error import HTTPError
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from shantytown import seeds_plate as plate
from shantytown import seeds_read_cache as cache

G = "https://example.test/board"
S = plate.SEEDS + "item/test-held"


@pytest.fixture
def wire(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("ST_SEEDS_READ_CACHE", raising=False)
    monkeypatch.setattr(plate, "owner_shape_supported", lambda *a, **kw: True)
    state = dict(tx=10, feeds=[], queries=0, mode="unrelated-entity", store="fixture")
    def watermark(*args):
        state["tx"] += state.get("step", 1000)  # Writes during every query.
        return state["store"], state["tx"]
    monkeypatch.setattr(cache, "_watermark", watermark)
    class Response:
        status = 200
        def __init__(self, data): self.data = data
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, size): return json.dumps(self.data).encode()
    def send(request, timeout):
        if request.get_method() == "POST":
            state["queries"] += 1
            state["tx"] += state.get("step", 1000)  # Writes while queries run, not while observing.
            values = dict(id="test-held", title=state.get("title", "actual work"), status="in_progress",
                          assignee="worker", priority=1, issue_type="task")
            inverse = {v: k for k, v in plate.FIELDS.items()}
            rows = [dict(subject=S, graph=G, predicate=inverse[k], value=v)
                    for k, v in values.items()]
            return Response(dict(rows=rows, count=len(rows), truncated=False))
        parsed = urlsplit(request.full_url)
        assert parsed.path == "/changes"
        params = parse_qs(parsed.query)
        graph, since = params["graph"][0], int(params["since"][0])
        state["feeds"].append((graph, since))
        if "on_feed" in state:
            state["on_feed"](graph, request.full_url)
        entity = plate.SEEDS + "item/other"
        attribute = state.get("attribute", plate.SCHEMA + "description")
        mode = state["mode"]
        if state.get("settle_after") and state["queries"] >= state["settle_after"]:
            mode = "unrelated-entity"
        if mode == "returned": entity = S
        if mode == "membership": entity = S; attribute = plate.SCHEMA + "agent"
        if mode == "status": entity = S; attribute = plate.SEEDS + "ontology/status"
        if mode == "blocker": entity = S; attribute = state.get("attribute", plate.BLOCKED_ON[0])
        records = [] if mode == "unrelated-graph" else [
            dict(tx=since + 1, graph=graph, entity=entity, attribute=attribute, op="assert")]
        if mode == "past-returned":
            change_tx = state.get("change_tx", 11)
            records = ([dict(tx=change_tx, graph=graph, entity=S, attribute=attribute, op="assert")]
                       if since < change_tx <= state["tx"] else [])
        if mode in ("paged", "page-cap", "epoch-change"):
            records = [dict(tx=since + n, graph=graph, entity=entity, attribute=attribute, op="assert")
                       for n in (1, 2)] if mode == "page-cap" or len(state["feeds"]) % 2 else []
        records = [record for record in records if record["tx"] <= state["tx"]]
        result = dict(records=records, since=since,
                      next_tx=max((r["tx"] for r in records), default=since), watermark_tx=state["tx"],
                      capture="new_values", source=dict(store_id=state["store"], log_epoch="epoch"))
        if mode == "epoch-change" and len(state["feeds"]) > 1:
            result["source"]["log_epoch"] = "replacement-epoch"
        if mode == "truncated": result["truncated"] = True
        if mode == "store-replaced": result["source"]["store_id"] = "foreign"
        if mode == "malformed": result["records"][0].pop("attribute")
        if mode == "offline": raise OSError("change feed unavailable")
        return Response(result)
    monkeypatch.setattr(plate, "urlopen", send)
    return SimpleNamespace(quipu_url="https://example.test", graph=G), state


@pytest.mark.parametrize("mode", ["unrelated-graph", "unrelated-entity"])
def test_unrelated_commits_do_not_empty_exact_owner_answers(wire, mode):
    proof, state = wire
    state["mode"] = mode
    assert plate.owner_rows(proof, "worker").exact()[0]["id"] == "test-held"
    assert {g for g, _ in state["feeds"]} == {G, G + "#seeds-ephemeral"}
    assert state["queries"] == 2


SCHEDULING_FIELDS = (
    plate.SEEDS + "ontology/priority",
    plate.SEEDS + "ontology/rank",
    plate.SCHEMA + "scheduledTime",
    plate.SEEDS + "ontology/deferUntil",
)


@pytest.mark.parametrize("attribute", SCHEDULING_FIELDS)
def test_unselected_scheduling_changes_do_not_restart_candidates(wire, attribute):
    proof, state = wire
    state["attribute"] = attribute
    assert plate.owner_rows(proof, "worker").exact()[0]["id"] == "test-held"
    assert state["queries"] == 2
    assert len(state["feeds"]) == 2


@pytest.mark.parametrize("attribute", SCHEDULING_FIELDS)
def test_continuously_changed_selected_scheduling_still_refuses(wire, attribute):
    proof, state = wire
    state.update(mode="returned", attribute=attribute)
    assert not plate.owner_rows(proof, "worker").complete
    assert state["queries"] == 4  # Initial selection/fields, then two field repairs.


@pytest.mark.parametrize("mode", ["returned", "membership", "status", "blocker"])
def test_returned_entity_or_membership_change_never_becomes_exact(wire, mode):
    proof, state = wire
    state["mode"] = mode
    result = plate.owner_rows(proof, "worker")
    assert not result.complete
    assert state["feeds"]  # Exercise scoped evidence, not global-tx refusal.
    assert state["queries"] == (4 if mode == "returned" else 6)
    # Payload repairs share three passes; membership repeats all queries.


@pytest.mark.parametrize("mode", ["truncated", "store-replaced", "malformed", "offline"])
def test_unusable_change_evidence_is_unknown_not_an_empty_success(wire, mode):
    proof, state = wire
    state["mode"] = mode
    assert not plate.owner_rows(proof, "worker").complete
    assert state["feeds"]
    assert state["queries"] == (3 if mode == "store-replaced" else 2)
    # A different source triggers store re-admission; this fixture cannot
    # answer that schema probe, so it refuses before another candidate read.


def test_relevant_change_invalidates_older_hits_before_retry(wire):
    proof, state = wire
    state.update(step=0, title="before")
    assert plate.owner_rows(proof, "worker").exact()[0]["title"] == "before"
    state.update(step=1, title="after", mode="past-returned")
    assert plate.owner_rows(proof, "worker").exact()[0]["title"] == "after"
    assert state["feeds"][0][1] == 10  # Include the older cached observation.
    assert state["queries"] == 3  # One fresh field repair; no candidate restart.


def test_full_change_pages_are_drained_before_claiming_absence(wire, monkeypatch):
    proof, state = wire
    state["mode"] = "paged"
    monkeypatch.setattr(cache, "_CHANGE_TX_LIMIT", 2)
    assert plate.owner_rows(proof, "worker").exact()
    assert len(state["feeds"]) == 4
    assert state["feeds"][1][1] == state["feeds"][0][1] + 2


@pytest.mark.parametrize("mode", ["page-cap", "epoch-change"])
def test_incomplete_or_changed_history_never_certifies(wire, monkeypatch, mode):
    proof, state = wire
    state["mode"] = mode
    monkeypatch.setattr(cache, "_CHANGE_TX_LIMIT", 2)
    monkeypatch.setattr(cache, "_CHANGE_PAGES", 2)
    assert not plate.owner_rows(proof, "worker").complete
    assert state["queries"] == 2


def test_projection_misses_publish_only_after_complete_fence(wire):
    proof, state = wire
    state.update(step=0, mode="offline")
    # A store movement is necessary to exercise the unavailable feed.
    marks = iter([("fixture", 10), ("fixture", 11)])
    original = cache._watermark
    from unittest.mock import patch
    with patch.object(cache, "_watermark", side_effect=lambda *a: next(marks)):
        assert not plate.owner_rows(proof, "worker").complete
    assert state["queries"] == 2
    state.update(mode="unrelated-entity", tx=11)
    assert plate.owner_rows(proof, "worker").exact()
    assert state["queries"] == 4  # Neither uncertified miss was published.


def test_projection_uses_one_watermark_and_post_query_change_proof(wire,monkeypatch):
    proof,state=wire
    state.update(step=0)
    original=cache._watermark
    calls=[]
    def counted(*a):
        calls.append(1)
        return original(*a)
    monkeypatch.setattr(cache,"_watermark",counted)
    assert plate.owner_rows(proof,"worker").exact()
    assert len(calls)==1
    assert state["queries"]==2
    assert plate.owner_rows(proof,"worker").exact()
    assert state["queries"]==2  # Certified entries still accelerate warm reads.


def test_same_store_watermark_regression_is_unknown_not_a_restart(wire,monkeypatch):
    proof,state=wire
    monkeypatch.setattr(cache,"_watermark",lambda *a:("fixture",10))
    state.update(tx=9, step=0)
    assert not plate.owner_rows(proof,"worker").complete
    assert state["queries"]==2


def test_membership_restarts_back_off_inside_the_shared_budget(wire,monkeypatch):
    proof,state=wire
    state['mode']='membership'
    sleeps=[]
    monkeypatch.setattr(cache.time,'sleep',sleeps.append)
    assert not plate.owner_rows(proof,'worker').complete
    assert state['queries']==6
    assert sleeps==[.1,.2]


def test_candidate_cache_survives_unrelated_commits_but_fields_refresh(wire, monkeypatch):
    monkeypatch.setattr(cache, "_WATERMARK_MAX_AGE", 0)
    proof, state = wire
    assert plate.owner_rows(proof, "worker").exact()[0]["id"] == "test-held"
    first = state["queries"]
    assert plate.owner_rows(proof, "worker").exact()[0]["id"] == "test-held"
    assert state["queries"] - first == 0  # Both cached reads are certified by changes.


@pytest.mark.parametrize("mode", ["membership", "status", "blocker", "offline", "truncated", "store-replaced"])
def test_retained_candidates_never_hide_changed_or_unreadable_proof(wire, mode):
    proof, state = wire
    assert plate.owner_rows(proof, "worker").complete
    state["mode"] = mode
    assert not plate.owner_rows(proof, "worker").complete


def test_retained_candidates_reload_selected_field_changes(wire, monkeypatch):
    monkeypatch.setattr(cache, "_WATERMARK_MAX_AGE", 0)
    proof, state = wire
    assert plate.owner_rows(proof, "worker").exact()[0]["title"] == "actual work"
    state.update(mode="past-returned", title="changed work", change_tx=state["tx"] + 1)
    assert plate.owner_rows(proof, "worker").exact()[0]["title"] == "changed work"


def test_candidate_retention_does_not_apply_to_non_projection_reads(wire):
    proof, state = wire
    query = "SELECT ?s WHERE { ?s ?p ?o }"
    with cache.candidate_reads():
        with pytest.raises(cache.WatermarkMoved):
            plate._query(proof, query, 1)


@pytest.mark.parametrize('allowance,complete', [(3, False), (8, True)])
def test_stopped_owner_allowance_recovers_brief_entity_churn(wire, allowance, complete):
    proof, state = wire
    state.update(mode='returned', settle_after=5, title='fresh retained work')
    answer = plate.owner_rows(proof, None, plate_owners=('worker',), capacity=True,
                              include_deferred=True, recovery_tokens=allowance)
    assert answer.complete is complete
    if complete:
        assert answer.exact()[0]['title'] == 'fresh retained work'
        assert state['queries'] == 5
    else:
        assert state['queries'] == 4


def test_stopped_owner_continuous_churn_still_refuses(wire):
    proof, state = wire
    state['mode'] = 'returned'
    assert not plate.owner_rows(proof, None, plate_owners=('worker',), capacity=True,
                                include_deferred=True, recovery_tokens=8).complete
    assert state['queries'] == 9


def deferred_wire(wire, monkeypatch):
    """Keep the real cache/change-feed fence; inject only the query endpoint."""
    proof, state = wire
    original = plate.urlopen
    class Response:
        status = 200
        def __init__(self, rows): self.rows = rows
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, size):
            return json.dumps(dict(rows=self.rows, count=len(self.rows), truncated=False)).encode()
    def send(request, timeout):
        if request.get_method() != "POST":
            return original(request, timeout)
        state["queries"] += 1
        state["tx"] += state.get("step", 1000)
        query = json.loads(request.data)["query"]
        if "AS ?predicate" not in query:
            return Response([dict(subject=S, graph=G)])
        values = dict(id="test-held", title=state.get("title", "held"),
                      status="deferred", priority=1, created_at="2026-10-01T00:00:00Z")
        inverse = {v: k for k, v in plate.FIELDS.items()}
        return Response([dict(subject=S, graph=G, predicate=inverse[k], value=v)
                         for k, v in values.items()])
    monkeypatch.setattr(plate, "urlopen", send)
    return proof, state


def test_deferral_read_certifies_despite_continuous_unrelated_writes(wire, monkeypatch):
    proof, state = deferred_wire(wire, monkeypatch)
    assert plate.deferred_rows(proof).exact()[0]["id"] == "test-held"
    assert state["queries"] == 7
    assert {g for g, _ in state["feeds"]} == {G, G + "#seeds-ephemeral"}


@pytest.mark.parametrize("attribute", sorted(plate.DEFERRED_MEMBERSHIP))
def test_deferral_membership_changes_never_escape_the_fence(wire, monkeypatch, attribute):
    proof, state = deferred_wire(wire, monkeypatch)
    state["attribute"] = attribute  # Includes changes to UNSELECTED subjects.
    assert not plate.deferred_rows(proof).complete
    assert state["queries"] == 21  # Three whole candidate+field attempts, no stale reuse.


def test_deferral_retries_all_fields_after_selected_change(wire, monkeypatch):
    proof, state = deferred_wire(wire, monkeypatch)
    state.update(mode="returned", settle_after=14)
    assert plate.deferred_rows(proof).exact()[0]["id"] == "test-held"
    assert state["queries"] == 14


@pytest.mark.parametrize("mode", ["truncated", "malformed", "offline", "store-replaced"])
def test_deferral_missing_change_proof_stays_unknown(wire, monkeypatch, mode):
    proof, state = deferred_wire(wire, monkeypatch)
    state["mode"] = mode
    assert not plate.deferred_rows(proof).complete
    assert state["queries"] == (21 if mode == "store-replaced" else 7)

def test_legacy_blocker_change_restarts_owner_selection(wire, monkeypatch):
    from shantytown import config, operator_policy

    old = "https://example.test/old#"
    policy = config.OperatorPolicy(vocabulary_aliases=(old,))
    monkeypatch.setattr(operator_policy, "current", lambda root=None: policy)
    proof, state = wire
    state.update(mode="blocker", attribute=old + "blockedOn")
    assert not plate.owner_rows(proof, "worker").complete
    # A field-only repair takes four queries and would miss a membership change.
    assert state["queries"] == 6


SIBLING = G + "#seeds-ephemeral"
MISSING = json.dumps({"error": "unknown graph IRI: " + SIBLING}).encode()


def test_stable_primary_needs_no_sibling_feed(wire):
    proof, state = wire
    state.update(step=0)
    assert plate.owner_rows(proof, "worker").complete
    assert state["feeds"] == [(G, 10)]


@pytest.mark.parametrize("race", ["stable", "first-create", "store", "epoch", "rollback"])
def test_missing_sibling_restarts_with_fresh_global_proof(wire, race):
    proof, state = wire

    def on_feed(graph, url):
        if graph == SIBLING:
            state.update(step=0, title="fresh")
            if race == "store":
                state["store"] = "replacement"
            if race == "epoch":
                state["mode"] = "epoch-change"
            if race == "rollback":
                state["tx"] -= 1
            raise HTTPError(url, 400, "Bad Request", {"Content-Length": str(len(MISSING))}, BytesIO(MISSING))
        if race == "first-create" and len(state["feeds"]) == 3:
            # First temporary item commits between fresh selection and proof.
            state["tx"] += 1

    state["on_feed"] = on_feed
    result = plate.owner_rows(proof, "worker")
    if race == "stable":
        assert result.exact()[0]["title"] == "fresh"
    else:
        assert not result.complete
    assert state["queries"] == 4
    assert [g for g, _ in state["feeds"]][:2] == [G, SIBLING]
    assert len(state["feeds"]) <= 3


@pytest.mark.parametrize("graph,code,body", [
    (G, 400, json.dumps({"error": "unknown graph IRI: " + G}).encode()),
    (SIBLING, 403, MISSING),
    (SIBLING, 400, MISSING.replace(b"ephemeral", b"other")),
    (SIBLING, 400, MISSING[:-1] + b', "extra":true}'),
    (SIBLING, 400, b'{"error":"other",' + MISSING[1:]),
    (SIBLING, 400, b"bad json"),
    (SIBLING, 400, b" " * 10000 + MISSING),
    (SIBLING, None, None),
])
def test_only_exact_missing_sibling_can_restart(wire, graph, code, body):
    proof, state = wire

    def on_feed(current, url):
        if current == graph:
            if code is None:
                raise OSError("offline")
            raise HTTPError(url, code, "refused", {"Content-Length": str(len(body))}, BytesIO(body))

    state["on_feed"] = on_feed
    assert not plate.owner_rows(proof, "worker").complete
    assert state["queries"] == 2


@pytest.mark.parametrize("headers,payload,complete", [
    (f"Content-Length: {len(MISSING)}", MISSING, True),
    (f"Content-Length: {len(MISSING) + 10}", MISSING, False),
    ("Content-Length: 4096", MISSING.ljust(4096), True),
    ("Content-Length: 4097", MISSING.ljust(4097), False),
    ("X-Test: ok", MISSING, False),
    (f"Content-Length: {len(MISSING)}\r\nContent-Encoding: identity", MISSING, False),
    (f"Content-Length: {len(MISSING)}\r\ncontent-length: {len(MISSING)}", MISSING, False),
    (f"Content-Length: {len(MISSING)}, {len(MISSING)}", MISSING, False),
    (f"Content-Length: {len(MISSING)}\r\nX-Test: ok\r\n Transfer-Encoding: chunked", MISSING, False),
    (f"Content-Length: {len(MISSING)}\r\nX-Test: ok\r\n\tContent-Length: 999", MISSING, False),
    (f"Content-Length: {len(MISSING)}\r\nX-Test: ok\r\n Content-Encoding: gzip", MISSING, False),
    (f"Content-Length: {len(MISSING)}\r\nBad header", MISSING, False),
    ("Content-Length: invalid", MISSING, False),
    ("Bad header\r\nContent-Length: 999", MISSING, False),
    ("X-Test: ok\r\nBad header\r\nContent-Length: 999", MISSING, False),
    ("Transfer-Encoding: unknown", MISSING, False),
    ("Transfer-Encoding: chunked\r\nContent-Length: 1", b"%x\r\n%s\r\n0\r\n\r\n" % (len(MISSING), MISSING), False),
    (f"Content-Length: {len(MISSING)}\r\nContent-Length: 999", MISSING, False),
    ("Transfer-Encoding: chunked", b"%x\r\n%s\r\n0\r\n\r\n" % (len(MISSING), MISSING), False),
    ("Transfer-Encoding: chunked", b"%x\r\n%sXX0\r\n\r\n" % (len(MISSING), MISSING), False),
    ("Transfer-Encoding: chunked", b"%x\r\n%s\r\n" % (len(MISSING), MISSING), False),
])
def test_missing_sibling_requires_complete_response(wire, headers, payload, complete):
    proof, state = wire

    def on_feed(graph, url):
        if graph == SIBLING:
            state.update(step=0)
            raw = f"HTTP/1.1 400 Bad Request\r\n{headers}\r\nContent-Type: application/json\r\n\r\n".encode() + payload
            response = HTTPResponse(SimpleNamespace(makefile=lambda mode: BytesIO(raw)))
            response.begin()
            raise HTTPError(url, response.status, response.reason, response.headers, response)

    state["on_feed"] = on_feed
    assert plate.owner_rows(proof, "worker").complete is complete
    assert state["queries"] == (4 if complete else 2)
