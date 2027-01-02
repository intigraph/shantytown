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


@pytest.mark.parametrize("priority", [0, 1])
def test_ten_with_intervening_p0(world, priority):
    root, routes, sent = world
    item(root, priority)
    for i in range(10):
        notices.time.time = lambda: NOW + 30 * i
        if i == 5:
            item(root, 0)
            result(world, "urgent", "blocked")
            assert len(sent) == 1 and "urgent" in sent[0][1] and "job0" not in sent[0][1]
            item(root, priority)
        result(world, f"job{i}", "approve" if i == 2 else "done")
    assert len(sent) == 2
    text = sent[1][1]
    assert text.count("task org/project#42") == 10 and "never sign" not in text
    assert text.index("Approved") < text.index("Done")
    result(world, "job9")
    with closing(notices.connect(root)) as db:
        assert tuple(db.execute("SELECT * FROM counters").fetchone()) == ("boss", "result", 2, 10, 1, 0, 0)


@pytest.mark.parametrize("priority,due,verdict,recorded,urgent", [
    (0, None, "done", True, False),
    (0, 60, "done", True, False),
    (0, 60, "approve", True, False),
    (0, "unknown", "done", True, True),
    (0, "2026-05-01T00:00:00", "done", True, True),
    (0, None, "done", False, True),
    (0, None, "blocked", True, True),
    (0, None, "failed", True, True),
    (0, None, "request-changes", True, True),
    (None, 10000, "done", True, True),
    (True, 10000, "done", True, True),
    (1, None, "done", True, False),
    (1, "", "done", True, False),
    (1, "unknown", "done", True, True),
    (1, 7200, "done", True, True),
    (1, 7201, "done", True, False),
    (1, -1, "done", True, False),
    (1, None, "blocked", True, True),
    (1, -1, "failed", True, True),
    (1, 9000, "request-changes", True, False),
    (2, None, "blocked", True, False),
    (3, -1, "failed", True, False),
    (4, 9000, "failed", True, False),
    (4, 60, "request-changes", True, True),
    (4, None, "done", False, True),
])
def test_delivery_policy(world, priority, due, verdict, recorded, urgent):
    root, routes, sent = world
    item(root, priority, due)
    result(world, "job", verdict, recorded)
    assert len(sent) == int(urgent)
    notices.on_turn(root, "boss", routes[2])
    assert len(sent) == 1
    if verdict not in ("done", "approve") or not recorded:
        assert "Needs a decision" in sent[0][1]


@pytest.mark.parametrize("state", ["merged", "enqueued", "auto-merge"])
def test_due_p0_approval_waits_for_its_recipient_once(world, state):
    root, routes, sent = world
    item(root, 0, 60)
    (root / "shantytown.toml").write_text('[notice_bundle]\nagents=["boss", "lead"]\n')
    policy = config.load(root).notice_bundle
    rec = dict(name="review", job="review", item="task", result=dict(verdict="approve"),
               landing={"state": state})
    notices.result(root, policy, routes, "lead", rec, True)
    notices.on_turn(root, "boss", routes[2])
    assert not sent
    notices.on_turn(root, "lead", routes[2])
    notices.result(root, policy, routes, "lead", rec, True)
    notices.time.time = lambda: NOW + 1800
    notices.sweep(root, policy, routes)
    assert len(sent) == 1 and sent[0][0] == "lead" and "Approved" in sent[0][1]


@pytest.mark.parametrize("extra", [
    {"lifecycle_refusal": "refused"},
    {"landing": {"state": "unproved"}},
    {"landing": {"state": "elsewhere"}},
    {"landing": {"state": "unknown"}},
    {"landing": {}},
    {"landing": "invalid"},
    {"review_capped": True},
    {"publication": {"authorship": "NOT recorded: unavailable"}},
    {"alert_event": "signal"},
])
def test_p0_approval_requires_clean_result(world, extra):
    root, routes, sent = world
    item(root, 0)
    rec = dict(name="review", job="review", item="task", result=dict(verdict="approve"), **extra)
    notices.result(root, POLICY, routes, "boss", rec, True)
    assert len(sent) == 1
    notices.on_turn(root, "boss", routes[2])
    assert len(sent) == 1


@pytest.mark.parametrize("source", ["live", "tickets"])
@pytest.mark.parametrize("repo", ["org/project", "other/project"])
def test_retry_covered(world, monkeypatch, source, repo):
    other = dict(item="task", job="task", pr=42, repo=repo, name="other")
    monkeypatch.setattr(ephemeral, source, lambda root, **kw: [other])
    result(world, "job", "blocked")
    assert bool(world[2]) == (repo != "org/project")


@pytest.mark.parametrize("priority", [0, 1])
def test_turn_instead_of_wake(world, priority):
    root, routes, sent = world
    item(root, priority)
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


@pytest.mark.parametrize("priority", [0, 1])
def test_restart_age_and_stopped_recipient(world, priority):
    root, routes, sent = world
    item(root, priority)
    result(world, "job")
    routes = (lambda name: SimpleNamespace(reports_to="director"), lambda card: False, routes[2])
    notices.time.time = lambda: NOW + 1799
    notices.sweep(root, POLICY, routes)
    assert not sent
    notices.time.time = lambda: NOW + 1800
    notices.sweep(root, POLICY, routes)
    assert sent[0][0] == "director"


@pytest.mark.parametrize("priority", [0, 1])
def test_crash_after_claim_never_replays(world, priority):
    root, routes, sent = world
    item(root, priority)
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


@pytest.mark.parametrize("priority", [0, 1])
def test_late_notice_once_even_if_pane_unavailable(world, priority, capsys):
    root, routes, sent = world
    item(root, priority)
    result(world, "job")
    notices.time.time = lambda: NOW + 3700
    for _ in range(2):
        notices.sweep(root, POLICY, (None, None, lambda *_: False))
    assert capsys.readouterr().err.count("overdue") == 1
    notices.sweep(root, POLICY, routes)
    assert len(sent) == 1


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("priority", [0, 1])
def test_notify_record_is_immediate(world, priority, enabled):
    root, routes, sent = world
    item(root, priority)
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
    assert not notice_prompt_hooks([], "boss", tmp_path)
    path = tmp_path / "shantytown.toml"
    path.write_text('[notice_bundle]\nagents=["boss"]\n')
    assert config.load(tmp_path).notice_bundle == POLICY
    hooks = notice_prompt_hooks([], "boss", tmp_path)
    assert len(hooks) == 1 and hooks == notice_prompt_hooks(hooks, "boss", tmp_path)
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


@pytest.mark.parametrize("priority", [0, 1])
def test_first_alert_and_review_cap_are_immediate(world, priority, monkeypatch):
    root, routes, sent = world
    item(root, priority)
    rec = dict(name="one", job="task", item="task", result=dict(verdict="done"), alert_event="signal")
    notices.result(root, POLICY, routes, "boss", rec, True)
    assert len(sent) == 1
    monkeypatch.setattr(notices, "replaced", lambda *_: True)
    rec = dict(name="two", job="review", item="task", review_capped=True, result=dict(verdict="failed"))
    notices.result(root, POLICY, routes, "boss", rec, True)
    assert "review cap" in sent[1][1]


@pytest.mark.parametrize("priority,covered", [(0, True), (0, False), (1, True), (1, False), (2, False)])
def test_dropped_start(world, monkeypatch, priority, covered):
    from shantytown import cli
    root, routes, sent = world
    monkeypatch.setattr(cli, "_panes", lambda a: None)
    monkeypatch.setattr(cli, "_spawn_result_route", lambda *_: routes)
    item(root, priority)
    other = dict(id="next", job="task", item="task", pr=42,
                 repo="org/project" if covered else "other/project")
    monkeypatch.setattr(ephemeral, "tickets", lambda root, **kw: [other])
    ticket = dict(id="ticket", repo="org/project", pr=42, job="task", item="task", requester="boss")
    for _ in range(2):
        cli._spawn_queue_notice(SimpleNamespace(root=root), ticket, "dropped")
    assert len(sent) == int(priority == 0 or (not covered and priority == 1))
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


@pytest.mark.parametrize("readable", [True, False])
def test_repeated_stops_wait_without_tracker_reads(world, monkeypatch, readable):
    from shantytown import cli
    root, routes, sent = world
    reg = SimpleNamespace(get=lambda name: SimpleNamespace(role="lead", host=None))
    monkeypatch.setattr(cli, "_spawn_result_route", lambda *_: routes)
    item(root, 0)
    if not readable:
        (root / "items/task.json").unlink()
    reads = []
    read = notices.read_item
    monkeypatch.setattr(notices, "read_item", lambda *args: reads.append(args) or read(*args))
    for offset in (0, 60, 120):
        notices.time.time = lambda: NOW + offset
        assert notices.lead_stop(root, reg, None, "report", "boss", "task")
        if offset == 60:
            assert not sent and not reads
            result(world, "urgent", "blocked")
            assert len(sent) == 1 and "urgent" in sent[0][1] and "stopped" not in sent[0][1]
    assert len(reads) == len(sent) == 1
    notices.time.time = lambda: NOW + 1800
    notices.sweep(root, POLICY, routes)
    assert len(sent) == 2
    body = sent[1][1]
    assert body.count("report stopped") == 1 and "3x" in body
    assert datetime.fromtimestamp(NOW + 120, timezone.utc).isoformat() in body
    with closing(notices.connect(root)) as db:
        counters = db.execute("SELECT * FROM counters WHERE kind='stop'").fetchone()
        assert tuple(counters) == ("boss", "stop", 1, 3, 0, 0, 0)
        assert db.execute("SELECT count(*) FROM notices WHERE kind='stop' AND state='sent'").fetchone()[0] == 3


def test_stop_threshold_counts_distinct_lead_item_pairs(world, monkeypatch):
    from shantytown import cli
    root, routes, sent = world
    reg = SimpleNamespace(get=lambda name: SimpleNamespace(role="lead", host=None))
    monkeypatch.setattr(cli, "_spawn_result_route", lambda *_: routes)
    for _ in range(10):
        assert notices.lead_stop(root, reg, None, "report", "boss", "task")
    for i in range(8):
        assert notices.lead_stop(root, reg, None, "report", "boss", f"other{i}")
    assert not sent
    assert notices.lead_stop(root, reg, None, "another", "boss", "task")
    assert len(sent) == 1 and sent[0][1].count(" stopped") == 10 and "10x" in sent[0][1]


def test_setting_removed_flushes_the_old_queue(world):
    root, routes, sent = world
    result(world, "job")
    notices.sweep(root, notices.Policy(), routes)
    assert len(sent) == 1


def test_urgent_retry_does_not_starve_new_or_due_rows(world):
    root, routes, sent = world
    result(world, "routine")
    item(root, 0)
    attempts = []

    def wake(to, text):
        attempts.append(text)
        return "first" not in text

    unavailable = (root, (None, None, wake), sent)
    result(unavailable, "first", "failed")
    attempts.clear()
    notices.time.time = lambda: NOW + 1800
    result(unavailable, "second", "blocked")
    assert [text.split()[-2] for text in attempts] == ["first", "second", "routine"]
    notices.sweep(root, POLICY, routes)
    assert len(sent) == 1 and "first" in sent[0][1]


def test_receipt_failure_prints_one_block(world, monkeypatch, capsys):
    from shantytown import stop_policy as sp
    root, routes, sent = world
    result(world, "original")
    with closing(notices.connect(root)) as db:
        db.execute("""CREATE TRIGGER fail_receipt BEFORE UPDATE ON notices
                      WHEN NEW.state='sent' BEGIN SELECT RAISE(FAIL,'receipt'); END""")
    monkeypatch.setattr(sp, "gather", lambda *a, **kw: sp.Inputs("boss", "administrator"))
    monkeypatch.setattr(sp, "decide", lambda inp: sp.Verdict(True, "question", "test"))
    assert sp.run(root, "boss") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["decision"] == "block" and "original" in payload["reason"]
    with closing(notices.connect(root)) as db:
        assert db.execute("SELECT state FROM notices").fetchone()[0] == "UNKNOWN"


def test_unknown_summary_once_after_non_send(world):
    root, routes, sent = world
    result(world, "original")
    result(world, "another")
    notices.on_turn(root, "boss", lambda *_: None)
    notices.time.time = lambda: NOW + 120
    result(world, "next")
    notices.on_turn(root, "boss", lambda *_: False)
    notices.on_turn(root, "boss", routes[2])
    result(world, "last")
    notices.on_turn(root, "boss", routes[2])
    assert "earlier bundle of 2 entries not confirmed at " in sent[0][1]
    assert ": task, task" in sent[0][1] and "original" not in sent[0][1]
    assert "earlier bundle" not in sent[1][1]


def test_workspace_refresh_by_name(world, monkeypatch):
    from shantytown import codex, provision
    root, _, _ = world
    monkeypatch.setattr("shantytown.runtime._hook_interpreter", lambda: "python")
    card = SimpleNamespace(name="boss", role="worker", harness="claude")
    claude = provision._workspace_capture("{}", root, card=card)
    toml = codex.with_workspace_hooks("", card.role, root, agent=card.name)
    for text in (claude, toml):
        assert text.count("shantytown.notice_bundle") == 1
    (root / "shantytown.toml").write_text('[notice_bundle]\nagents=["other"]\n')
    assert "shantytown.notice_bundle" not in provision._workspace_capture(claude, root, card=card)
    assert "shantytown.notice_bundle" not in codex.with_workspace_hooks(toml, card.role, root, agent=card.name)


@pytest.mark.parametrize("extra", [
    {"lifecycle_refusal": "refused"},
    {"landing": {"state": "unproved"}},
    {"landing": {"state": "elsewhere"}},
])
def test_routine_decisions_sort_first(world, extra):
    root, routes, sent = world
    item(root, 3, None)
    result(world, "ordinary")
    rec = dict(name="check", item="task", job="task", result=dict(verdict="done"), **extra)
    notices.result(root, POLICY, routes, "boss", rec, True)
    assert not sent
    notices.on_turn(root, "boss", routes[2])
    body = sent[0][1]
    assert body.index("Needs a decision") < body.index("check") < body.index("Done")


def test_interrupted_reminder_carrier(world):
    root, routes, sent = world
    result(world, "original")
    notices.on_turn(root, "boss", lambda *_: None)
    notices.time.time = lambda: NOW + 120
    result(world, "carrier")

    def crash(to, body):
        assert body.count("earlier bundle") == 1
        raise SystemExit

    with pytest.raises(SystemExit):
        notices.on_turn(root, "boss", crash)
    notices.time.time = lambda: NOW + 240
    for name in ("third", "fourth"):
        result(world, name)
        notices.on_turn(root, "boss", routes[2])
    assert sent[0][1].count("earlier bundle") == 2
    assert "original" not in sent[0][1] and "carrier" not in sent[0][1]
    assert "earlier bundle" not in sent[1][1]


def test_active_claim_is_not_reported(world):
    root, routes, sent = world
    result(world, "original")

    def concurrent(to, body):
        notices.time.time = lambda: NOW + 119
        result(world, "second")
        notices.on_turn(root, "boss", routes[2])
        return True

    assert notices.on_turn(root, "boss", concurrent)
    assert "earlier bundle" not in sent[0][1]


def test_tracker_wait_is_bounded(world, monkeypatch):
    from threading import Event
    from shantytown import br, cli

    root, routes, sent = world
    assert notices.TRACKER_TIMEOUT == 5
    monkeypatch.setattr(notices, "TRACKER_TIMEOUT", 0.1)
    monkeypatch.setattr(cli, "_raw_tracker", lambda _: br.BrTracker())
    release = Event()
    observed = []

    def slow(tracker, item):
        observed.append(tracker.timeout)
        release.wait(2)
        return dict(id=item, priority=3, due_at=None)

    monkeypatch.setattr(br, "show", slow)
    try:
        result(world, "timeout")
        assert observed == [0.1]
        assert len(sent) == 1 and "timeout" in sent[0][1]
    finally:
        release.set()


def test_unknown_pane_recovers_on_empty_turn_once(world):
    root, routes, sent = world
    rec = dict(name="review", job="review", item="task", repo="org/project", pr=42,
               review_capped=True, result=dict(verdict="failed"),
               report_evidence={"item": "record-7"})
    notices.result(root, POLICY, (None, None, lambda *_: None), "boss", rec, True)
    notices.time.time = lambda: NOW + 119
    notices.on_turn(root, "boss", routes[2])
    assert not sent
    notices.time.time = lambda: NOW + 120
    notices.sweep(root, POLICY, routes)
    result(world, "urgent", "blocked")
    assert len(sent) == 1 and "urgent" in sent[0][1] and "earlier bundle" not in sent[0][1]
    notices.on_turn(root, "boss", lambda *_: False)

    def emit(to, body):
        notices.on_turn(root, "boss", routes[2])
        return routes[2](to, body)

    assert notices.on_turn(root, "boss", emit)
    notices.on_turn(root, "boss", routes[2])
    result(world, "fresh")
    notices.on_turn(root, "boss", routes[2])
    assert len(sent) == 3 and "earlier bundle" not in sent[2][1]
    assert "earlier bundle of 1 entries not confirmed" in sent[1][1]
    assert ("Needs a decision\ntask org/project#42 review failed (review cap reached) "
            "evidence record-7") in sent[1][1]
    with closing(notices.connect(root)) as db:
        row = db.execute("SELECT state,channel,attempted FROM notices WHERE id LIKE 'result:review:%'").fetchone()
        assert tuple(row) == ("UNKNOWN", "pane", NOW)


def test_unknown_task_receipt_recovers_once_after_another_decision(world):
    root, routes, sent = world
    first = dict(name="first", job="task", item="task", repo="org/project", pr=41,
                 result=dict(verdict="done"),
                 report_evidence=dict(kind="child", state="unknown", item="record-1"))
    second = dict(first, name="second", pr=42, report_evidence=dict(kind="child", state="unknown"))
    control = dict(first, name="control", pr=43,
                   report_evidence=dict(kind="child", state="posted", item="record-3"))

    attempts = []
    unconfirmed = (None, None, lambda _, body: attempts.append(body))
    notices.result(root, POLICY, unconfirmed, "boss", first, recorded=False)
    assert len(attempts) == 1
    notices.time.time = lambda: NOW + 120
    notices.result(root, POLICY, routes, "boss", second, recorded=False)
    assert len(sent) == 1 and "earlier bundle" not in sent[0][1]
    notices.on_turn(root, "boss", routes[2])
    assert len(sent) == 2 and "earlier bundle of 1 entries not confirmed" in sent[1][1]

    for body, identity in [
        (attempts[0], "#41 first"),
        (sent[0][1], "#42 second"),
        (sent[1][1], "#41 first"),
    ]:
        assert (f"Needs a decision\ntask org/project{identity} done "
                "(item record UNKNOWN, inspect ledger)") in body
        assert "record-1" not in body and " evidence " not in body

    notices.result(root, POLICY, routes, "boss", control, recorded=True)
    assert len(sent) == 2
    notices.on_turn(root, "boss", routes[2])
    notices.on_turn(root, "boss", routes[2])
    assert len(sent) == 3 and "Done\ntask org/project#43 control done evidence record-3" in sent[2][1]
    delivered = "\n".join(body for _, body in sent)
    assert delivered.count("#41 first") == delivered.count("#42 second") == 1
    assert delivered.count("earlier bundle") == 1


def test_interrupted_turn_releases_pane_evidence_after_grace(world):
    root, routes, sent = world
    quiet = (None, None, None)
    for key in ("one", "two"):
        notices.submit(root, POLICY, quiet, "boss", key, "stop", "Done", "task lead stopped", "task")
    result(world, "approved", "approve")
    notices.time.time = lambda: NOW + 1800
    notices.sweep(root, POLICY, (None, None, lambda *_: None))
    notices.time.time = lambda: NOW + 1920
    notices.on_turn(root, "boss", lambda *_: None)
    notices.on_turn(root, "boss", routes[2])
    assert not sent
    notices.time.time = lambda: NOW + 2040
    result(world, "new")
    notices.on_turn(root, "boss", routes[2])
    body = sent[0][1]
    assert "new done" in body and "Approved\ntask org/project#42 approved approve" in body
    assert body.count("task lead stopped") == 1 and "(2x, last " in body
    notices.on_turn(root, "boss", routes[2])
    assert len(sent) == 1


def test_recover_multiple_panes_skips_confirmed_reminder_and_other_recipient(world):
    root, routes, sent = world
    unknown = (None, None, lambda *_: None)
    item(root, priority=1, due=60)
    for name in ("previous", "first", "second"):
        result((root, unknown, sent), name)
    notices.submit(root, POLICY, unknown, "other", "private", "result", "Done", "private", "task")
    result(world, "confirmed")
    # A previous version could confirm an item-only reminder on another pane wake.
    with closing(notices.connect(root)) as db, db:
        db.execute("""INSERT INTO reminders SELECT old.batch, carrier.batch
                      FROM notices old, notices carrier
                      WHERE old.id LIKE 'result:previous:%' AND carrier.id LIKE 'result:confirmed:%'""")
    notices.time.time = lambda: NOW + 120
    notices.on_turn(root, "boss", routes[2])
    body = sent[1][1]
    assert body.count("earlier bundle") == 2
    assert body.count("first done") == body.count("second done") == 1
    assert "previous" not in body and "private" not in body
    notices.on_turn(root, "boss", routes[2])
    assert len(sent) == 2


def prompt_hook(root, monkeypatch, prompt, session="session-a", agent="boss"):
    import io
    import sys
    monkeypatch.setenv("SHANTY_AGENT", agent)
    monkeypatch.setattr(sys, "argv", ["notice_bundle", "--root", str(root)])
    payload = dict(hook_event_name="UserPromptSubmit", session_id=session, prompt=prompt)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    notices.main()


def test_received_p0_survives_restart_and_duplicate_hook(world, monkeypatch, capsys):
    from shantytown import cli, tmux
    root, routes, sent = world
    item(root, 0)
    prompts = []

    def send(pane, text):
        prompts.append(text)
        # The hook can race the return from the pane adapter.
        prompt_hook(root, monkeypatch, text)
        raise tmux.PaneSubmissionUnverified("unknown")

    monkeypatch.setattr(cli, "_registry", lambda _: {"boss": SimpleNamespace(pane="p")})
    pane_routes = cli._spawn_result_route(SimpleNamespace(root=root),
                                         SimpleNamespace(send=send, exists=lambda _: True))
    result((root, pane_routes, sent), "job", "blocked")
    assert len(prompts) == 1
    notices.time.time = lambda: NOW + 120
    prompt_hook(root, monkeypatch, prompts[0])
    assert not capsys.readouterr().out
    prompt_hook(root, monkeypatch, "next", session="session-b")
    notices.on_turn(root, "boss", routes[2])
    assert not capsys.readouterr().out and not sent
    with closing(notices.connect(root)) as db:
        assert tuple(db.execute("""SELECT state, session FROM notices
                                   JOIN pane_receipts USING(batch)""").fetchone()) == ("UNKNOWN", "session-a")


def test_result_identity_includes_recipient_and_outcome(world):
    root, routes, sent = world
    item(root, priority=1, due=60)
    for name, verdict in [("job", "done"), ("job", "blocked"), ("job", "done")]:
        result(world, name, verdict)
    rec = dict(name="job", job="task", item="task", repo="org/project", pr=42,
               result=dict(verdict="done", summary="never sign this"))
    notices.result(root, POLICY, routes, "other", rec, True)
    assert [to for to, _ in sent] == ["boss", "boss", "other"]
    assert "Needs a decision" in sent[1][1] and "job blocked" in sent[1][1]


@pytest.mark.parametrize("case", ["edited", "wrong-agent", "no-session", "oversized", "quoted"])
def test_inexact_prompt_keeps_decision_recoverable(world, monkeypatch, case):
    from shantytown.attribution import ST_JOB_RESULT, attribute
    root, routes, sent = world
    (root / "shantytown.toml").write_text('[notice_bundle]\nagents=["boss","other"]\n')
    item(root, 0)
    attempts = []
    result((root, (None, None, lambda _, body: attempts.append(body)), sent), "job", "blocked")
    text = attribute(attempts[0], ST_JOB_RESULT)
    if case == "edited":
        text = text.replace("blocked", "done")
    if case == "quoted":
        text = "quoted " + text
    prompt_hook(root, monkeypatch, text, session={"no-session": "", "oversized": "x" * 65536}.get(case, "s"),
                agent="other" if case == "wrong-agent" else "boss")
    notices.time.time = lambda: NOW + 120
    notices.on_turn(root, "boss", routes[2])
    notices.on_turn(root, "boss", routes[2])
    assert len(sent) == 1 and "Needs a decision" in sent[0][1] and "job blocked" in sent[0][1]


def test_old_attempt_cannot_ack_retry_or_identically_rendered_event(world, monkeypatch):
    from shantytown.attribution import ST_JOB_RESULT, attribute
    root, routes, sent = world
    item(root, priority=1, due=60)
    attempts = []

    def wake(_, body):
        attempts.append(attribute(body, ST_JOB_RESULT))
        return False if len(attempts) == 1 else None

    adapter = (None, None, wake)
    rec = dict(name="job", item="task", result=dict(verdict="done", at=NOW))
    notices.result(root, POLICY, adapter, "boss", rec, True)
    notices.sweep(root, POLICY, adapter)
    rec["result"]["at"] += 1
    notices.result(root, POLICY, adapter, "boss", rec, True)
    assert len(set(attempts)) == 3
    prompt_hook(root, monkeypatch, attempts[0])
    prompt_hook(root, monkeypatch, attempts[1])
    notices.time.time = lambda: NOW + 120
    notices.on_turn(root, "boss", routes[2])
    assert len(sent) == 1 and sent[0][1].count("job done") == 1
    with closing(notices.connect(root)) as db:
        assert db.execute("""SELECT count(*) FROM notices JOIN pane_receipts USING(batch)
                             WHERE session IS NOT NULL""").fetchone()[0] == 1
