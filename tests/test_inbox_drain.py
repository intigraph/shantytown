from types import SimpleNamespace

import pytest

from shantytown.inbox_drain import inspect

PROOF = SimpleNamespace(quipu_url="https://graph.example", graph="https://work.example/board")


def test_empty_drain_has_control_and_all_status_graph_pairs():
    queries = []
    def query(proof, text, timeout):
        queries.append(text)
        return {"rows": [{"title": "inbox: retained"}] if len(queries) == 1 else []}
    result = inspect(PROOF, "test-old", query=query)
    assert result["active_legacy"] == result["migration_writes"] == 0
    assert result["recipient_counts"] == {}
    assert len(result["probes"]) == 10
    assert len({(p["graph"], p["status"]) for p in result["probes"]}) == 10
    assert len(queries) == 11 and all("LIMIT" in q for q in queries)
    assert all("INSERT" not in q and "DELETE" not in q for q in queries)


@pytest.mark.parametrize("failure", ["positive", "nonempty", "unknown", "malformed"])
def test_drain_refuses_without_complete_zero_evidence(failure):
    calls = 0
    def query(proof, text, timeout):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"rows": [] if failure == "positive" else [{"title": "inbox: retained"}]}
        if failure == "unknown":
            raise RuntimeError("timeout")
        if failure == "malformed":
            return {"error": "incomplete"}
        return {"rows": [{"item": "test-unread"}]}
    with pytest.raises((ValueError, RuntimeError, KeyError)):
        inspect(PROOF, "test-old", query=query)
