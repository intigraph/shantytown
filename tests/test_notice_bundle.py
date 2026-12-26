from contextlib import closing
from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest

from shantytown import config, ephemeral, notice_bundle as notices
from shantytown.events import FilesEvents

NOW = 1800000000
POLICY = notices.Policy(("boss",))


def item(root, priority=1, due=10000):
    (root / "items").mkdir(exist_ok=True)
    date = datetime.fromtimestamp(NOW + due, timezone.utc).isoformat() if type(due) is int else due
    (root / "items/task.json").write_text(json.dumps(dict(id="task", priority=priority, due_at=date)))


@pytest.fixture
def world(tmp_path, monkeypatch):
    item(tmp_path)
    (tmp_path / "shantytown.toml").write_text('[notice_bundle]\nagents=["boss"]\n')
    clock = SimpleNamespace(time=lambda: NOW)
    monkeypatch.setattr(notices, "time", clock)
    sent = []
    routes = (None, None, lambda to, text: sent.append((to, text)) or True)
    return tmp_path, routes, sent


def result(world, name, verdict="done", recorded=True):
    root, routes, _ = world
    rec = dict(name=name, job="task", item="task", repo="org/project", pr=42,
               result=dict(verdict=verdict, summary="never sign this"))
    notices.result(root, POLICY, routes, "boss", rec, recorded)


def test_ten_with_intervening_p0(world):
    root, routes, sent = world
    for i in range(10):
        notices.time.time = lambda: NOW + 30 * i
        if i == 5:
            item(root, 0)
            result(world, "urgent")
            assert len(sent) == 1 and "urgent" in sent[0][1] and "job0" not in sent[0][1]
            item(root)
        result(world, f"job{i}", "approve" if i == 2 else "done")
    assert len(sent) == 2
    text = sent[1][1]
    assert text.count("task org/project#42") == 10 and "never sign" not in text
    assert text.index("Approved") < text.index("Done")
    result(world, "job9")
    with closing(notices.connect(root)) as db:
        assert tuple(db.execute("SELECT * FROM counters").fetchone()) == ("boss", "result", 2, 10, 1, 0, 0)


@pytest.mark.parametrize("priority,due", [(0, 10000), (None, 10000), (True, 10000),
                                         (1, None), (1, "unknown"), (1, 7200), (1, -1)])
def test_urgent_fields(world, priority, due):
    item(world[0], priority, due)
    result(world, "job")
    assert len(world[2]) == 1


@pytest.mark.parametrize("verdict,recorded", [("blocked", True), ("failed", True),
                                              ("done", False), ("request-changes", True)])
def test_decision_or_missing_record(world, verdict, recorded):
    result(world, "job", verdict, recorded)
    assert "Needs a decision" in world[2][0][1]


def test_retry_covered(world, monkeypatch):
    monkeypatch.setattr(ephemeral, "live", lambda root: [dict(item="task", job="task", pr=42, name="other")])
    result(world, "job", "blocked")
    assert not world[2]


def test_turn_instead_of_wake(world):
    root, routes, sent = world
    result(world, "job")
    notices.on_turn(root, "other", routes[2])
    assert not sent
    notices.on_turn(root, "boss", routes[2])
    assert len(sent) == 1
    notices.time.time = lambda: NOW + 1900
    notices.sweep(root, POLICY, routes)
    assert len(sent) == 1
    with closing(notices.connect(root)) as db:
        assert db.execute("SELECT wakes FROM counters").fetchone()[0] == 0


def test_restart_age_and_stopped_recipient(world):
    root, routes, sent = world
    result(world, "job")
    routes = (lambda name: SimpleNamespace(reports_to="director"), lambda card: False, routes[2])
    notices.time.time = lambda: NOW + 1799
    notices.sweep(root, POLICY, routes)
    assert not sent
    notices.time.time = lambda: NOW + 1800
    notices.sweep(root, POLICY, routes)
    assert sent[0][0] == "director"


def test_crash_after_claim_never_replays(world):
    root, routes, sent = world
    result(world, "job")
    notices.time.time = lambda: NOW + 3700

    def crash(*args):
        raise SystemExit

    with pytest.raises(SystemExit):
        notices.sweep(root, POLICY, (None, None, crash))
    notices.sweep(root, POLICY, routes)
    assert not sent
    with closing(notices.connect(root)) as db:
        assert db.execute("SELECT state FROM notices").fetchone()[0] == "UNKNOWN"


def test_late_notice_once_even_if_pane_unavailable(world, capsys):
    root, routes, sent = world
    result(world, "job")
    notices.time.time = lambda: NOW + 3700
    for _ in range(2):
        notices.sweep(root, POLICY, (None, None, lambda *_: False))
    assert capsys.readouterr().err.count("overdue") == 1
    notices.sweep(root, POLICY, routes)
    assert len(sent) == 1


@pytest.mark.parametrize("enabled", [False, True])
def test_notify_record_is_immediate(world, enabled):
    root, routes, sent = world
    events = FilesEvents(root / "events")
    recorded = []
    rec = dict(name="job", job="task", harness="codex", administrator="boss", item="task",
               result=dict(verdict="done", summary="body", cause="report"))
    assert not ephemeral.notify(rec, persist_event=events.persist, comment=lambda *a: recorded.append(a),
                                bundle=(root, POLICY, routes) if enabled else None)
    assert recorded == [("task", ephemeral.report_text(rec))]
    assert not sent and notices.database(root).exists() == enabled
    assert len(events.pending("boss")) == int(not enabled)


def test_config_and_hooks(tmp_path, monkeypatch):
    monkeypatch.setattr("shantytown.runtime._hook_interpreter", lambda: "python")
    from shantytown.runtime import notice_prompt_hooks
    assert config.load(tmp_path).notice_bundle == notices.Policy()
    assert not notice_prompt_hooks([], "lead", tmp_path)
    path = tmp_path / "shantytown.toml"
    path.write_text('[notice_bundle]\nagents=["boss"]\n')
    assert config.load(tmp_path).notice_bundle == POLICY
    hooks = notice_prompt_hooks([], "lead", tmp_path)
    assert len(hooks) == 1 and hooks == notice_prompt_hooks(hooks, "lead", tmp_path)
    path.write_text("[notice_bundle]\nminutes=false\n")
    with pytest.raises(config.ConfigError):
        config.load(tmp_path)


def test_stop_attaches_only_to_an_existing_turn(world, capsys):
    root, routes, sent = world
    result(world, "job")
    notices.stop_turn(root, "boss", lambda: 0)
    assert not capsys.readouterr().out

    def block():
        print(json.dumps({"decision": "block", "reason": "human question"}))
        return 0

    assert notices.stop_turn(root, "boss", block) == 0
    reason = json.loads(capsys.readouterr().out)["reason"]
    assert reason.startswith("human question") and "job" in reason
    notices.on_turn(root, "boss", routes[2])
    assert not sent


def test_first_alert_and_review_cap_are_immediate(world, monkeypatch):
    root, routes, sent = world
    rec = dict(name="one", job="task", item="task", result=dict(verdict="done"), alert_event="signal")
    notices.result(root, POLICY, routes, "boss", rec, True)
    assert len(sent) == 1
    monkeypatch.setattr(notices, "replaced", lambda *_: True)
    rec = dict(name="two", job="review", item="task", review_capped=True, result=dict(verdict="failed"))
    notices.result(root, POLICY, routes, "boss", rec, True)
    assert "review cap" in sent[1][1]


@pytest.mark.parametrize("covered", [True, False])
def test_dropped_start(world, monkeypatch, covered):
    from shantytown import cli
    root, routes, sent = world
    monkeypatch.setattr(cli, "_panes", lambda a: None)
    monkeypatch.setattr(cli, "_spawn_result_route", lambda *_: routes)
    monkeypatch.setattr(notices, "replaced", lambda *_: covered)
    ticket = dict(id="ticket", job="task", item="task", requester="boss")
    for _ in range(2):
        cli._spawn_queue_notice(SimpleNamespace(root=root), ticket, "dropped")
    assert len(sent) == int(not covered)
    notices.on_turn(root, "boss", routes[2])
    assert len(sent) == 1 and "ticket dropped" in sent[0][1]


def test_lead_stop_and_result_share_a_bundle(world, monkeypatch):
    from shantytown import cli
    root, routes, sent = world
    reg = SimpleNamespace(get=lambda name: SimpleNamespace(role="lead", host=None))
    monkeypatch.setattr(cli, "_spawn_result_route", lambda *_: routes)
    assert notices.lead_stop(root, reg, None, "report", "boss", "task")
    result(world, "job")
    assert not sent
    notices.on_turn(root, "boss", routes[2])
    assert len(sent) == 1 and "report stopped" in sent[0][1] and "job" in sent[0][1]


def test_setting_removed_flushes_the_old_queue(world):
    root, routes, sent = world
    result(world, "job")
    notices.sweep(root, notices.Policy(), routes)
    assert len(sent) == 1
