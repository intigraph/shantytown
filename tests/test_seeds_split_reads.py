"""Exercise both sides of the routing switch without a live board."""
from datetime import datetime, timezone
from io import BytesIO
import json

import pytest

from shantytown import (_deadline_http, backlog_rank, directive_rank, quipu,
                        quipu_read_budget, seeds_plate as plate, seeds_read_cache as cache,
                        tend_read_reuse as reuse)
from shantytown.sd import StoreProof

PROOF = StoreProof("--quipu", None, "https://example.test", "test", "urn:test:board")
EMPTY = {"count": 0, "rows": [], "truncated": False}


@pytest.fixture
def split(tmp_path, monkeypatch):
    path = tmp_path / "reader"
    path.write_text("fixture-reader\n")
    monkeypatch.setenv("ST_SEEDS_READER_TOKEN_FILE", str(path))
    monkeypatch.setenv("ST_SEEDS_READER_URL", PROOF.quipu_url)
    monkeypatch.setenv("QUIPU_AUTH_TOKEN", "wrong-writer")
    monkeypatch.setattr(quipu, "resolve_server", lambda **kw: PROOF.quipu_url)
    return path


@pytest.fixture
def wire(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    requests = []
    answer = dict(EMPTY)

    def read(server, request, **kwargs):
        requests.append(request)
        response = BytesIO(json.dumps(answer).encode())
        response.status = 200
        return response

    monkeypatch.setattr(quipu_read_budget, "open_read", read)
    return requests, answer


def test_cold_and_warm_transition(monkeypatch, tmp_path, wire):
    requests, answer = wire
    query = "SELECT ?s WHERE { GRAPH <urn:test:board> { ?s ?p ?o } }"
    monkeypatch.setattr(cache, "_watermark", lambda *a: ("old", 7))
    with cache.stale_ok(), reuse.read_scope(), reuse.candidate_scan():
        assert plate._query(PROOF, query, 2) == EMPTY
        assert plate._query(PROOF, query, 2) == EMPTY
        assert len(requests) == 1 and not requests[0].has_header("Authorization")
        token = tmp_path / "reader"
        token.write_text("fixture-reader")
        monkeypatch.setenv("ST_SEEDS_READER_TOKEN_FILE", str(token))
        monkeypatch.setenv("ST_SEEDS_READER_URL", PROOF.quipu_url)
        answer.update(count=1, rows=[{"s": "new"}])
        assert plate._query(PROOF, query, 2)["rows"] == answer["rows"]
        answer["state"] = "UNKNOWN"
        with pytest.raises(ValueError):
            plate._query(PROOF, query, 2)
    assert len(requests) == 3
    for req in requests[1:]:
        assert req.get_header("Authorization") == "Bearer fixture-reader"
        assert json.loads(req.data) == {"query": query}


def test_schema_and_context(split, wire, monkeypatch):
    requests, answer = wire
    monkeypatch.setattr(plate.seeds_push_read, "enabled", lambda: True)
    answer.update(result=False)
    assert plate.uses_native_schema(PROOF)
    query = json.loads(requests[-1].data)["query"]
    assert all(f"GRAPH <{PROOF.graph}{suffix}>" in query for suffix in ("", "#seeds-ephemeral"))
    plate.root_context_query(PROOF, "SELECT ?s WHERE { ?s ?p ?o }", 2)
    assert "FROM <urn:quipu:graph:root>" in json.loads(requests[-1].data)["query"]
    assert all(r.get_header("Authorization") == "Bearer fixture-reader" for r in requests)


@pytest.mark.parametrize("bad", [{"partial": True}, {"truncated": True}, {"error": "refused"},
                                 {"state": "PARTIAL"}, {"has_more": True}, {"complete": False}])
def test_incomplete_never_clears_schema(split, wire, bad):
    wire[1].update(result=False, **bad)
    with pytest.raises(ValueError):
        plate.uses_native_schema(PROOF)


def test_missing_reader_or_wrong_endpoint_never_falls_back(split, wire, monkeypatch):
    monkeypatch.setenv("ST_SEEDS_READER_URL", "https://other.test")
    with pytest.raises(ValueError):
        plate.uses_native_schema(PROOF)
    monkeypatch.setenv("ST_SEEDS_READER_URL", PROOF.quipu_url)
    split.write_text("")
    with pytest.raises(ValueError):
        plate.uses_native_schema(PROOF)
    assert not wire[0]


def test_rank_paths_use_central_query(split, monkeypatch):
    calls = []

    def post(url, body, headers, **kwargs):
        assert url == PROOF.quipu_url + "/query"
        assert headers["Authorization"] == "Bearer fixture-reader"
        assert set(json.loads(body)) == {"query"}
        query = json.loads(body)["query"]
        calls.append(query)
        if "ORDER BY" in query:
            return json.dumps(dict(EMPTY, count=1, rows=[dict(
                row, sampled_at="2026-01-01T00:00:00Z", deferral_observation="UNKNOWN")]))
        return json.dumps(EMPTY)

    monkeypatch.setattr(_deadline_http, "post", post)
    monkeypatch.setattr(quipu, "resolve_onto", lambda **kw: "urn:test:")
    directive_rank.read_links(None, proof=PROOF)
    assert "FROM <urn:quipu:graph:root>" in calls[0]
    assert "FROM NAMED <urn:test:board#seeds-ephemeral>" in calls[0]
    row = dict(id="one", revision=1, priority=2, status="open")
    assert backlog_rank.ordered(None, [row], owner="test", board=PROOF.graph,
                                now=datetime(2026, 1, 1, tzinfo=timezone.utc)) == [row]
    assert "GRAPH <urn:test:board>" in calls[1]


def test_routed_projection_detects_changed_candidate_without_local_feed(split, wire):
    requests, answer = wire
    with cache.stale_ok():
        assert cache.stale_lookup(["owner"], dict, owner_display=True) == (None, None)
    with cache.projection_reads():
        for name in ("candidate", "field"):
            plate._query(PROOF, f"SELECT ?{name} WHERE {{ GRAPH <urn:test:board> {{ ?s ?p ?{name} }} }}", 2)
        answer.update(count=1, rows=[{"candidate": "added"}])
        with pytest.raises(cache.WatermarkMoved):
            cache.certify_projection(PROOF.quipu_url, [PROOF.graph], set(), set(), 2, None)
    assert len(requests) == 3
    assert all(req.full_url == PROOF.quipu_url + "/query" for req in requests)


def test_packaged_rank_matches_stored_v2():
    from pathlib import Path
    import re
    from rdflib import Graph, URIRef

    source = Path(__file__).parents[1] / "queries/seeds-work-rank-v2.ttl"
    template = Graph().parse(source).value(URIRef("urn:quipu:query:seeds_work_rank_v2"),
                                          URIRef("https://quipu.dev/ontology/sparqlTemplate"))
    expected = str(template).replace(plate.SEEDS, "{namespace}").replace("<{board}>", "{board}")
    expected = re.sub(r"'(\{\w+\})'", r"\1", expected)
    assert Path(plate.__file__).with_name("seeds_rank.rq").read_text().strip() == expected.strip()


def test_item_presence_uses_both_board_graphs_and_excludes_unrelated_data(split, monkeypatch):
    from types import SimpleNamespace
    from rdflib import Dataset, URIRef, Literal
    from shantytown import seeds_item

    data = Dataset()
    for graph, name in [(PROOF.graph, "shared"), (PROOF.graph + "#seeds-ephemeral", "temporary"),
                        ("urn:test:other", "unrelated")]:
        data.graph(URIRef(graph)).add((URIRef(plate.SEEDS + "item/" + name),
                                      URIRef(plate.SCHEMA + "identifier"), Literal(name)))

    def read(server, request, **kwargs):
        assert request.get_header("Authorization") == "Bearer fixture-reader"
        payload = json.loads(request.data)
        assert set(payload) == {"query", "verbose"}
        rows = [{"item": str(row["item"])} for row in data.query(payload["query"])]
        response = BytesIO(json.dumps(dict(EMPTY, count=len(rows), rows=rows)).encode())
        response.status = 200
        return response

    monkeypatch.setattr(quipu_read_budget, "open_read", read)
    tracker = SimpleNamespace(prove_store=lambda: PROOF, timeout=2)
    assert seeds_item.present_items(tracker, ["shared", "temporary", "unrelated"]) == {
        "shared", "temporary"}


def test_legacy_cursor_cannot_certify_split_projection(split):
    with cache.projection_reads():
        cache._projection_mark(("old", 7))
        with pytest.raises(cache.StoreChanged):
            cache.certify_projection(PROOF.quipu_url, [PROOF.graph], set(), set(), 2, None)
