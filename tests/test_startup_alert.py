from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from shantytown import notice_bundle as notices, startup_alert as alerts
from shantytown.events import FilesEvents


def stage(root, n=0, **fields):
    rec = dict(item=f"it-{n}", job="task", name=f"eph-task-{n:06x}",
               administrator="boss", spawned_at=10, spawned_by="lead", **fields)
    assert alerts.stage(root, rec, "nothing typed: PRIVATE", 12)


def states(root):
    with closing(notices.connect(root)) as db:
        return [row[0] for row in db.execute("SELECT state FROM notices ORDER BY id")]


@pytest.mark.parametrize("priority", [None, 0, 1, 2, 3, 4])
def test_incident_precedes_wake_without_tracker(tmp_path, monkeypatch, priority):
    monkeypatch.setattr(notices, "read_item", lambda *_: pytest.fail("tracker read"))
    events = FilesEvents(tmp_path / "events")
    stage(tmp_path, priority=priority)

    def wake(to, text):
        assert to == "boss"
        incident, = events.pending(to)
        assert incident.detail in text and "PRIVATE" not in text
        assert "it-0 task eph-task-000000" in text and "spawn --list" in text
        assert states(tmp_path) == ["UNKNOWN"]
        return True

    alerts.flush(tmp_path, wake)
    stage(tmp_path, priority=priority)
    alerts.flush(tmp_path, lambda *_: pytest.fail("replayed"))
    assert states(tmp_path) == ["sent"]
    assert len(events.pending("boss")) == 1


@pytest.mark.parametrize("fault", ["event", "queue"])
def test_interrupted_transfer_recovers(tmp_path, monkeypatch, fault):
    stage(tmp_path)

    def fail(*args, **kwargs):
        raise OSError("private")

    with monkeypatch.context() as patch:
        if fault == "event":
            patch.setattr(FilesEvents, "persist", fail)
        else:
            patch.setattr(notices, "connect", fail)
        alerts.flush(tmp_path, lambda *_: pytest.fail("premature wake"))
    assert list(alerts.directory(tmp_path).glob("*.json"))
    alerts.flush(tmp_path, lambda *_: True)
    assert states(tmp_path) == ["sent"]
    assert len(FilesEvents(tmp_path / "events").pending("boss")) == 1


@pytest.mark.parametrize("sent", [False, None])
def test_failed_wake_keeps_incident_and_uncertain_send_never_retypes(tmp_path, monkeypatch, sent):
    monkeypatch.setattr(notices.time, "time", lambda: 100)
    stage(tmp_path)
    alerts.flush(tmp_path, lambda *_: sent)
    assert states(tmp_path) == ["pending" if sent is False else "UNKNOWN"]
    assert len(FilesEvents(tmp_path / "events").pending("boss")) == 1
    monkeypatch.setattr(notices.time, "time", lambda: 200)
    wakes = []
    notices.sweep(tmp_path, notices.Policy(), (None, None, lambda *a: wakes.append(a) or True))
    assert len(wakes) == int(sent is False)


def test_concurrent_batch_and_later_attempt(tmp_path, monkeypatch):
    monkeypatch.setattr(notices.time, "time", lambda: 100)
    for n in range(6):
        stage(tmp_path, n)
    wakes = []

    def drain(_):
        alerts.flush(tmp_path, lambda to, text: wakes.append(text) or True)

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(drain, range(2)))
    assert len(wakes) == 1
    assert states(tmp_path).count("sent") >= 1
    assert len(FilesEvents(tmp_path / "events").pending("boss")) == 6
    stage(tmp_path, 6)
    drain(0)
    assert len(wakes) == 1
    monkeypatch.setattr(notices.time, "time", lambda: 161)
    notices.sweep(tmp_path, notices.Policy(), (None, None, lambda _, text: wakes.append(text) or True))
    assert len(wakes) == 2
    assert states(tmp_path) == ["sent"] * 7
    for n in range(7):
        assert sum(f"it-{n} " in text for text in wakes) == 1


def test_reap_after_transfer_before_first_wake(tmp_path, monkeypatch):
    stage(tmp_path)

    def crash(*_):
        raise SystemExit

    with monkeypatch.context() as patch:
        patch.setattr(notices, "startup", crash)
        with pytest.raises(SystemExit):
            alerts.flush(tmp_path, pytest.fail)
    assert not list(alerts.directory(tmp_path).glob("*.json"))
    assert states(tmp_path) == ["pending"]
    wakes = []
    routes = (None, None, lambda to, text: wakes.append(to) or True)
    for _ in range(2):
        alerts.flush(tmp_path, routes[2])
        notices.sweep(tmp_path, notices.Policy(), routes)
    assert wakes == ["boss"] and states(tmp_path) == ["sent"]


def test_failed_nudge_reaches_stop_as_an_incident_even_after_name_reuse(tmp_path):
    from shantytown import stop_event

    for at in (1, 2):
        rec = dict(item="it-1", job="task", name="eph-task-abcdef",
                   administrator="boss", spawned_at=at)
        assert alerts.stage(tmp_path, rec, "PRIVATE", at, grant=at == 2)
        alerts.flush(tmp_path, lambda *_: False)
    events = FilesEvents(tmp_path / "events").pending("boss")
    text = stop_event._compose_reason(events, {}, now=100)
    assert "Ephemeral startup incidents" in text
    assert text.count("it-1 task eph-task-abcdef") == 2 and "grant only" in text
    assert "PRIVATE" not in text and "agent(s) stopped" not in text


def test_pool_drop_retries_staging_without_exposing_reason(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from shantytown import cli, ephemeral as eph, recruit
    from test_stop_policy_pool import _deployment, _ticket

    _deployment(tmp_path)
    _ticket(tmp_path, 1, requester=recruit.REQUESTER)
    wakes = []
    monkeypatch.setattr(cli, "_panes", lambda _: None)
    monkeypatch.setattr(cli, "_spawn_result_route",
                        lambda *_: (None, None, lambda _, text: wakes.append(text) or True))
    write = eph._write_record

    def fail_pending(root, path, data):
        if path.parent == alerts.directory(root):
            raise OSError("PRIVATE")
        write(root, path, data)

    args = SimpleNamespace(root=tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(eph, "_write_record", fail_pending)
        with eph.lock(tmp_path):
            eph.drop(tmp_path, "q-000000000001", "PRIVATE", notices.time.time(), refused=True)
        cli._spawn_notify_dropped(args)
        assert "PRIVATE" not in str(wakes)
    kept = eph.kept_path(tmp_path, "q-000000000001")
    assert kept.stat().st_mode & 0o077 == 0
    assert eph._read_record(tmp_path, kept, trusted=True)["startup_retry"]
    later = notices.time.time() + eph.DROPPED_VISIBLE_S + 1
    monkeypatch.setattr(notices.time, "time", lambda: later)
    cli._spawn_notify_dropped(args)
    cli._spawn_notify_dropped(args)
    assert "startup_retry" not in eph._read_record(tmp_path, kept, trusted=True)
    event, = FilesEvents(tmp_path / "events").pending("boss")
    assert len(wakes) == 1 and event.detail in wakes[0] and "PRIVATE" not in wakes[0]


@pytest.mark.parametrize("turn", [False, True])
def test_drained_incident_is_retired_before_retry(tmp_path, monkeypatch, turn):
    monkeypatch.setattr(notices.time, "time", lambda: 100)
    stage(tmp_path)
    alerts.flush(tmp_path, lambda *_: False)
    assert alerts.unresolved(tmp_path, "boss")
    assert FilesEvents(tmp_path / "events").drain("boss")
    assert not alerts.unresolved(tmp_path, "boss")
    monkeypatch.setattr(notices.time, "time", lambda: 161)

    def retyped(*_):
        pytest.fail("retyped")

    if turn:
        (tmp_path / "shantytown.toml").write_text('[notice_bundle]\nagents = ["boss"]\n')
        notices.on_turn(tmp_path, "boss", retyped)
    else:
        notices.sweep(tmp_path, notices.Policy(), (None, None, retyped))
    assert states(tmp_path) == ["consumed"]


@pytest.mark.parametrize("job, diagnostic", [
    ("task", "launch crashed: PRIVATE 'already has a task job'"),
    ("task", "launch crashed: PRIVATE 'already has a review'"),
    ("review", "launch refused: PRIVATE 'already has a review'"),
    ("apply", "launch refused: PRIVATE"),
])
@pytest.mark.parametrize("retry", [False, True])
def test_dropped_incident_redacts_every_notice(tmp_path, monkeypatch, job, diagnostic, retry):
    from types import SimpleNamespace
    from shantytown import cli, ephemeral as eph
    from test_stop_policy_pool import _deployment, _ticket

    _deployment(tmp_path)
    _ticket(tmp_path, 1, requester="lead", job=job)
    tid = "q-000000000001"
    args = SimpleNamespace(root=tmp_path)
    comments, wakes = [], []
    monkeypatch.setattr(cli, "_panes", lambda _: None)
    monkeypatch.setattr(cli, "_spawn_item_comment", lambda _: lambda *a: comments.append(a))
    monkeypatch.setattr(cli, "_spawn_result_route",
                        lambda *_: (None, None, lambda *a: wakes.append(a) or True))
    write = eph._write_record

    def fail_pending(root, path, data):
        if path.parent == alerts.directory(root):
            raise OSError("PRIVATE")
        write(root, path, data)

    with monkeypatch.context() as patch:
        if retry:
            patch.setattr(eph, "_write_record", fail_pending)
        with eph.lock(tmp_path):
            eph.drop(tmp_path, tid, diagnostic, notices.time.time(),
                     lost=job == "task", refused=job != "task")
    kept = eph.kept_path(tmp_path, tid)
    assert bool(eph._read_record(tmp_path, kept, trusted=True).get("startup_retry")) == retry
    if retry:
        alerts.retry_drop(tmp_path, {"id": tid})
    saved = eph._read_record(tmp_path, kept, trusted=True)
    assert "startup_retry" not in saved and saved["reason"] == diagnostic
    cli._spawn_notify_dropped(args)
    cli._spawn_notify_dropped(args)
    event, = FilesEvents(tmp_path / "events").pending("boss")
    assert saved["startup_incident"] and event.reason == "ephemeral-startup-failed"
    assert [to for to, _ in wakes] == ["boss", "lead"]
    assert event.detail in wakes[0][1] and "startup failed" in wakes[1][1]
    (item, comment), = comments
    assert item == "queued-1" and "startup failed" in comment
    assert "PRIVATE" not in str((event, comments, wakes))
