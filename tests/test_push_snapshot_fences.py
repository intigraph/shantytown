"""With push reads serving the board, inbox and haul snapshots add no /watermark.

The snapshot fences were the direct Quipu reads st inbox, stop and haul still
made after every board query moved to the projection. Each case also shows the
fence returning when the projection is off, refused, or a primary scope holds,
so the skip cannot be passing because the fence never ran.
"""
import json
from types import SimpleNamespace

import pytest

from shantytown import haul_snapshot, inbox_snapshot, seeds_push_read, seeds_read_cache

SERVER, GRAPH = "https://graph.example", "urn:test:board"
PROOF = SimpleNamespace(quipu_url=SERVER, graph=GRAPH)
INBOX = {"legacy": [], "window": [
    {"id": "msg-1", "to": "worker", "body": "hi", "frm": None, "read": False, "window": None}]}
HAUL = [{"id": "held", "status": "in_progress"}]


@pytest.fixture
def watermarks(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    calls = []

    class Reply:
        status = 200
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self, size):
            return json.dumps({"store_id": "s", "watermark_tx": 1}).encode()

    def opener(request, **kwargs):
        calls.append(request.full_url)
        return Reply()
    monkeypatch.setattr(inbox_snapshot, "urlopen", opener)
    monkeypatch.setattr(haul_snapshot, "urlopen", opener)
    return calls


def read_inbox():
    return inbox_snapshot.read(SERVER, GRAPH, "worker", True, 2, lambda: json.loads(json.dumps(INBOX)))


def read_haul():
    return haul_snapshot.read(PROOF, "worker", 2, lambda: [dict(row) for row in HAUL])


@pytest.mark.parametrize("read, expected", [(read_inbox, INBOX), (read_haul, HAUL)])
def test_push_served_snapshot_reads_no_watermark(watermarks, monkeypatch, read, expected):
    monkeypatch.setenv("ST_SEEDS_PUSH_READS", "1")
    for _ in range(3):
        assert read() == expected
    assert watermarks == []


@pytest.mark.parametrize("read, expected", [(read_inbox, INBOX), (read_haul, HAUL)])
def test_fence_is_kept_without_push(watermarks, monkeypatch, read, expected):
    monkeypatch.setenv("ST_SEEDS_PUSH_READS", "0")
    assert read() == expected
    assert watermarks and all(url.endswith("/watermark") for url in watermarks)


@pytest.mark.parametrize("read, expected", [(read_inbox, INBOX), (read_haul, HAUL)])
def test_fence_is_kept_after_the_reader_latched_a_refusal(watermarks, monkeypatch, capsys,
                                                          read, expected):
    monkeypatch.setenv("ST_SEEDS_PUSH_READS", "1")
    seeds_push_read.fall_back(PROOF, seeds_push_read.ReaderUnavailable("not admitted"))
    assert read() == expected
    assert watermarks
    assert "falling back to direct Quipu reads" in capsys.readouterr().err


@pytest.mark.parametrize("read, expected", [(read_inbox, INBOX), (read_haul, HAUL)])
def test_fence_is_kept_in_an_explicit_primary_scope(watermarks, monkeypatch, read, expected):
    monkeypatch.setenv("ST_SEEDS_PUSH_READS", "1")
    with seeds_read_cache.direct_reads():
        assert read() == expected
    assert watermarks


def test_push_served_snapshot_still_validates_and_never_returns_empty(watermarks, monkeypatch):
    monkeypatch.setenv("ST_SEEDS_PUSH_READS", "1")
    with pytest.raises(RuntimeError, match="inbox snapshot UNKNOWN"):
        inbox_snapshot.read(SERVER, GRAPH, "worker", True, 2, lambda: {"window": []})
    with pytest.raises(ValueError, match="invalid haul active snapshot"):
        haul_snapshot.read(PROOF, "worker", 2, lambda: [{"id": "x", "status": "open"}])
    assert watermarks == []


def test_another_binding_latched_does_not_restore_this_fence(watermarks, monkeypatch, capsys):
    monkeypatch.setenv("ST_SEEDS_PUSH_READS", "1")
    other = SimpleNamespace(quipu_url=SERVER, graph="urn:test:other")
    seeds_push_read.fall_back(other, seeds_push_read.ReaderUnavailable("not admitted"))
    assert read_inbox() == INBOX and read_haul() == HAUL
    assert watermarks == []
