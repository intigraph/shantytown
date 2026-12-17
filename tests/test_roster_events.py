import hashlib
import json
from types import SimpleNamespace

import pytest

from shantytown import agent_hold, cycle, roster_events as events
from shantytown.files import FilesRegistry
from shantytown.owned_work import OwnedWork
from shantytown.protocols import Agent
from shantytown.tmux import Tmux


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    (tmp_path / "crew").mkdir()
    sessions = {}
    monkeypatch.setattr(Tmux, "roster_sessions", lambda self: sessions)
    events.adopt(tmp_path, "fleet", "local")
    return tmp_path, FilesRegistry(tmp_path / "crew"), sessions


def drain(root):
    bodies = []

    def send(body):
        bodies.append(json.loads(body))
        return True

    while events.deliver_one(root, send):
        pass
    return bodies


def test_disabled_and_idle(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(Tmux, "roster_sessions", lambda self: calls.append(1) or {})
    FilesRegistry(tmp_path / "crew").set(Agent("a"))
    assert not calls and not events._path(tmp_path).exists()
    events.adopt(tmp_path, "fleet", "local")
    events.adopt(tmp_path, "fleet", "local")
    with pytest.raises(ValueError):
        events.adopt(tmp_path, "other", "local")
    assert len(drain(tmp_path)) == 1
    assert events.status(tmp_path)["next_due"] is None
    assert not events.deliver_one(tmp_path, pytest.fail)
    assert calls == [1]


def test_lifecycle(fleet):
    root, registry, sessions = fleet
    registry.set(Agent("remote", host="elsewhere"))
    card = Agent("a", pane="desk", model="private")
    registry.set(card)
    registry.set(card)
    sessions["desk"] = (10, True)
    work = OwnedWork(root)
    work.launch("a")
    work.launch("a")
    agent_hold.hold(root, "a", "private", "private")
    agent_hold.clear(root, "a")
    cycle.Requests(root).request("a", "private")
    cycle.Requests(root).clear("a")
    registry.set(Agent("a", reports_to="lead"))
    sessions.clear()
    work.stop("a", reason="private")
    registry.set(Agent("a", retired=True))
    envelopes = drain(root)
    assert "private" not in json.dumps(envelopes)
    rows = [e["payload"] for e in envelopes]
    assert rows[0]["snapshot"] and not rows[0]["upsert"]
    assert len(rows) == 11
    for i, (body, row) in enumerate(zip(envelopes, rows), 1):
        assert set(body) == {"event_id", "type", "payload"}
        assert body["type"] == "shantytown.roster.v1"
        assert row["sequence"] == i and row["epoch"] == rows[0]["epoch"]
        assert body["event_id"] == f"shantytown.roster.v1:fleet:{row['epoch']}:{i}"
        assert row["snapshot"] == (i == 1)
    a = [r["upsert"]["a"] for r in rows[1:-1]]
    assert [r["state"] for r in a[:3]] == ["down", "up", "up"]
    assert a[1]["instance"] != a[2]["instance"]
    assert a[3]["held"] and not a[4]["held"]
    assert a[5]["cycling"] and not a[6]["cycling"]
    assert a[7]["reports_to"] == "lead"
    assert a[8]["state"] == "down"
    assert rows[-1]["removed"] == ["a"]


def test_missed_removal_and_unknown(fleet):
    root, registry, _ = fleet
    registry.set(Agent("a"))
    drain(root)
    path = root / "crew/a.json"
    path.write_text("{")
    events.committed(root)
    assert events.status(root)["unknown"] and not drain(root)
    path.unlink()
    events.capture(root, "restart")
    event = drain(root)[0]["payload"]
    assert event["snapshot"] and event["removed"] == ["a"]
    assert not events.status(root)["unknown"]
    events.capture(root, "gap")
    assert drain(root)[0]["payload"]["sequence"] == 4
    with pytest.raises(ValueError):
        events.capture(root, "timer")


@pytest.mark.parametrize("bound", ["MAX_PENDING", "MAX_BYTES", "MAX_CARDS"])
def test_overflow(fleet, monkeypatch, bound):
    root, registry, _ = fleet
    monkeypatch.setattr(events, bound, 0)
    registry.set(Agent("a"))
    assert events.status(root)["unknown"]
    assert len(drain(root)) == 1
    assert events.status(root)["seq"] == 1


def test_lost_or_wrong_receipt(fleet, monkeypatch):
    root, registry, _ = fleet
    registry.set(Agent("a"))
    sent = []

    def run(argv, *, input, **kwargs):
        assert argv == ["/bin/chaski-event", "--emitters", "/config", "--label", "local",
                        "--state", "/state"]
        assert kwargs["check"] and kwargs["timeout"] == 5
        sent.append(input)
        source = json.loads(input)["event_id"]
        if len(sent) == 1:
            raise TimeoutError
        key = json.dumps(["local", source], separators=(",", ":")).encode()
        receipt = dict(received=True, event_id=source,
                       chaski_event_id="chaski-external-" + hashlib.sha256(key).hexdigest())
        if len(sent) == 2:
            receipt["event_id"] = "wrong"
        if len(sent) == 3:
            receipt["chaski_event_id"] = "wrong"
        return SimpleNamespace(stdout=json.dumps(receipt))

    monkeypatch.setattr(events.subprocess, "run", run)
    send = events.chaski_sender("/bin/chaski-event", "/config", "local", "/state")
    for at, due, exc in [(0, 1, TimeoutError), (1, 3, ValueError), (3, 7, ValueError)]:
        with pytest.raises(exc):
            events.deliver_one(root, send, now=lambda: at)
        assert events.status(root)["next_due"] == due
        assert not events.deliver_one(root, send, now=lambda: at)
    assert events.deliver_one(root, send, now=lambda: 7)
    assert len(sent) == 4 and len(set(sent)) == 1
    assert events.status(root)["backlog"] == 1


def test_tmux_metadata_only(monkeypatch):
    def run(argv, **kw):
        assert "list-panes" in argv and "capture-pane" not in argv
        return SimpleNamespace(returncode=0, stdout="a 1 0 private\nb 2 0 bash\nc 3 1 private\n")

    monkeypatch.setattr(events.subprocess, "run", run)
    assert Tmux().roster_sessions() == {"a": (1, True), "b": (2, False), "c": (3, False)}


def test_wake_only_after_commit_and_retry_only_with_backlog(tmp_path, monkeypatch):
    (tmp_path / "crew").mkdir()
    calls = []
    monkeypatch.setattr(Tmux, "roster_sessions", lambda self: calls.append(1) or {})
    wakes = []

    def schedule(due):
        wakes.append((due, events.status(tmp_path)["backlog"]))

    with events.delivery_wakeups(tmp_path, schedule):
        events.adopt(tmp_path, "fleet", "local")
        assert wakes.pop() == (0, 1)
        with pytest.raises(ValueError):
            events.drain(tmp_path, lambda body: False, now=lambda: 10)
        assert wakes.pop() == (11, 1)
        FilesRegistry(tmp_path / "crew").set(Agent("a"))
        assert wakes.pop() == (11, 2)
        events.drain(tmp_path, lambda body: True, now=lambda: 11, limit=1)
        assert wakes.pop() == (0, 1)
        events.drain(tmp_path, lambda body: True)
        assert not wakes and len(calls) == 2
        requests = cycle.Requests(tmp_path)
        requests.request("a", "checkpoint")
        requests.mark_unknown("a", "diagnostic")
        assert len(calls) == 3 and wakes == [(0, 1)]
