from dataclasses import replace
from types import SimpleNamespace

import pytest

from shantytown import config, dream, lead_dream, stop_event
from shantytown.files import FilesTracker


GOVERNOR = """
[governor]
source = "stub"
stub_pct = 40
[[governor.tier]]
at = 30
min_priority = 0
"""


def setup(tmp_path):
    (tmp_path / "shantytown.toml").write_text(GOVERNOR)
    cfg = config.Config()
    cfg = replace(cfg, dream=replace(cfg.dream, lead_stop=True))
    cfg = replace(cfg, governor=replace(cfg.governor, dream=replace(cfg.governor.dream, enabled=True)))
    card = SimpleNamespace(name="designer", role="lead", harness="claude")
    tracker = FilesTracker(tmp_path / "items")
    return cfg, card, tracker


def test_empty_lead_plate_creates_one_cycle_and_rotates_after_close(tmp_path):
    cfg, card, tracker = setup(tmp_path)
    def run(event):
        return lead_dream.admit(tmp_path, cfg, card, event, tracker, lambda: [])
    first = run("stop-one")
    item = tracker.get(first)
    assert item.assignee == card.name and item.priority == 1
    cycle = dream.State(tmp_path).read()["cycles"][first]
    assert cycle["event"] == "lead-stop" and cycle["event_id"] == "stop-one"
    assert cycle["lane"] == card.name and cycle["domain"] == "retro"
    assert run("stop-two") is None
    tracker.update(first, status="closed")
    assert run("stop-one") is None
    second = run("stop-two")
    assert dream.State(tmp_path).read()["cycles"][second]["domain"] == "non-functional"
    assert "NEXT sprint" in tracker.get(second).description


@pytest.mark.parametrize("role,enabled,governed", [
    ("worker", True, True), ("administrator", True, True),
    ("lead", False, True), ("lead", True, False)])
def test_role_and_opt_in_gates(tmp_path, role, enabled, governed):
    cfg, card, tracker = setup(tmp_path)
    card.role = role
    cfg = replace(cfg, dream=replace(cfg.dream, lead_stop=enabled))
    cfg = replace(cfg, governor=replace(cfg.governor, dream=replace(cfg.governor.dream, enabled=governed)))
    assert lead_dream.admit(tmp_path, cfg, card, "stop", tracker, lambda: []) is None
    assert not tracker.root.exists()


def test_ready_p0_prevents_cycle_but_held_p0_does_not(tmp_path):
    cfg, card, tracker = setup(tmp_path)
    row = dict(id="design", title="Design", assignee=card.name, priority=0, labels=[])
    assert lead_dream.admit(tmp_path, cfg, card, "stop", tracker, lambda: [row]) is None
    row["labels"] = ["blocked:human"]
    assert lead_dream.admit(tmp_path, cfg, card, "stop", tracker, lambda: [row])


def test_other_lane_p0_and_lane_rotation(tmp_path):
    cfg, card, tracker = setup(tmp_path)
    cfg = replace(cfg, dream=replace(cfg.dream, lanes={card.name: ("functional", "retro")}))
    item = lead_dream.admit(tmp_path, cfg, card, "stop", tracker,
                           lambda: [dict(assignee="other", priority=0)])
    assert dream.State(tmp_path).read()["cycles"][item]["domain"] == "functional"


def test_failed_queue_and_uncertain_write_do_not_retry(tmp_path):
    cfg, card, tracker = setup(tmp_path)
    def fail():
        raise RuntimeError("queue unreadable")
    with pytest.raises(RuntimeError):
        lead_dream.admit(tmp_path, cfg, card, "stop", tracker, fail)
    assert not tracker.root.exists()
    def uncertain(*args, **kwargs):
        raise TimeoutError("receipt missing")
    tracker.create = uncertain
    with pytest.raises(TimeoutError):
        lead_dream.admit(tmp_path, cfg, card, "stop", tracker, lambda: [])
    assert lead_dream.admit(tmp_path, cfg, card, "later", tracker, lambda: []) is None


def test_corrupt_state_refuses_automatic_production(tmp_path):
    cfg, card, tracker = setup(tmp_path)
    dream.State(tmp_path).path.write_text("{")
    with pytest.raises(ValueError):
        lead_dream.admit(tmp_path, cfg, card, "stop", tracker, lambda: [])
    assert not tracker.root.exists()


def test_stop_hook_calls_producer_with_durable_event(tmp_path, monkeypatch):
    from test_stop_event import _reg, _Panes
    from shantytown.events import FilesEvents
    reg = _reg(tmp_path)
    calls = []
    monkeypatch.setattr(lead_dream, "produce", lambda root, registry, who, event: calls.append((who, event)))
    events = FilesEvents(tmp_path / "events")
    assert stop_event._send(reg, events, _Panes({"p-maldoon", "p-hammond"}), "maldoon", tmp_path) == 0
    assert calls == [("maldoon", events.pending("hammond")[0].id)]


def test_configuration_accepts_lane_rotation_and_rejects_bad_fields(tmp_path):
    path = tmp_path / "shantytown.toml"
    path.write_text('[dream]\nlead_stop = true\npriority = 2\n[dream.lanes.designer]\ndomains = ["functional"]\n')
    policy = config.load(tmp_path).dream
    assert policy.lead_stop and policy.priority == 2
    assert policy.lanes == {"designer": ("functional",)}
    for extra in ('lead_stop = 1', 'priority = true', 'priority = 5', 'lanes = []'):
        path.write_text('[dream]\n' + extra + '\n')
        with pytest.raises(config.ConfigError):
            config.load(tmp_path)


def test_real_stop_queues_one_cycle_on_the_leads_tend_haul(tmp_path):
    # The done line end to end: the real stop hook, config and tracker, no
    # stubbed producer. The P0 half is the same stop saying no, so the
    # assertion that a cycle appears can fail.
    from test_stop_event import _reg, _Panes
    from shantytown import cli
    from shantytown.events import FilesEvents
    (tmp_path / "shantytown.toml").write_text(
        GOVERNOR + "[dream]\nlead_stop = true\n[governor.dream]\nenabled = true\n")
    reg = _reg(tmp_path)
    tracker = FilesTracker(tmp_path / "items")
    design = tracker.create("Design the next sprint", assignee="maldoon", priority=0)
    events = FilesEvents(tmp_path / "events")
    panes = _Panes({"p-maldoon", "p-hammond"})

    def stop():
        assert stop_event._send(reg, events, panes, "maldoon", tmp_path) == 0

    def haul():
        rows = [r for r in cli._tracker_rows(tracker) if r.get("status") == "open"]
        return stop_event._assigned_to("maldoon", rows)

    stop()
    assert [row["id"] for row in haul()] == [design.id]
    assert dream.State(tmp_path).read().get("cycles", {}) == {}

    tracker.update(design.id, status="closed")
    stop()
    [row] = haul()
    assert dream.is_cycle(row) and row["priority"] == 1
    cycle = dream.State(tmp_path).read()["cycles"][row["id"]]
    assert cycle["event"] == "lead-stop" and cycle["lane"] == "maldoon"
    assert cycle["event_id"] == events.pending("hammond")[-1].id

    stop()
    assert [r["id"] for r in haul()] == [row["id"]]


def test_only_waiting_p0s_allow_one_cycle(tmp_path):
    from shantytown import ephemeral
    cfg, card, tracker = setup(tmp_path)
    rows = [dict(id=str(i), assignee=card.name, priority=0, **fields)
            for i, fields in enumerate([
                {"open_blockers": ["dependency"]}, {"labels": ["waiting-unit:build.service"]},
                {"defer_until": "2099-01-01T00:00:00Z"}, {"labels": ["blocked:external"]},
                {"status": "in_progress"}])]
    def run(event):
        return lead_dream.admit(tmp_path, cfg, card, event, tracker, lambda: rows)
    assert run("before") is None
    ephemeral.write(tmp_path, dict(name="eph-task-test", state=ephemeral.LIVE, item="4"))
    first = run("idle")
    assert first and run("again") is None
    assert list(lead_dream.status_lines(tmp_path, tracker)) == [f"dream: designer cycle {first} open"]
    tracker.update(first, status="closed")
    second = run("next")
    tracker.update(second, status="closed")
    assert run("idle") is None


def test_ceiling_refusal_is_visible_once_and_does_not_rotate(tmp_path):
    cfg, card, tracker = setup(tmp_path)
    path = tmp_path / "shantytown.toml"
    path.write_text(GOVERNOR.replace("40", "85"))
    def run(event):
        return lead_dream.admit(tmp_path, cfg, card, event, tracker, lambda: [])
    assert run("high") is None
    assert run("still-high") is None
    assert not tracker.root.exists()
    assert list(lead_dream.status_lines(tmp_path, tracker)) == [
        "dream: designer cycle high refused(usage at or above ceiling_pct)"]
    path.write_text(GOVERNOR)
    item = run("recovered")
    assert dream.State(tmp_path).read()["cycles"][item]["domain"] == "retro"


def test_reviewed_proposals_are_ranked_p2_once(tmp_path):
    cfg, card, tracker = setup(tmp_path)
    cycle = lead_dream.admit(tmp_path, cfg, card, "stop", tracker, lambda: [])
    proposal = dict(change="Cache repeated reads", repo="owner/project",
                    evidence="CI logs, 10 duplicate reads last week", benefit="lower cost",
                    cost="one day", done="at most one read per run")
    def file(rows):
        return lead_dream.file_proposals(tmp_path, tracker, card, cycle, rows)
    with pytest.raises(ValueError):
        file([proposal] * 6)
    with pytest.raises(ValueError):
        file([proposal, dict(proposal, priority=0)])
    ids = file([proposal, dict(proposal, change="Batch reads")])
    assert len(ids) == 2
    for rank, item in enumerate(ids, 1):
        row = tracker.get(item)
        assert row.priority == 2 and str(row.rank) == str(rank)
        assert set(row.labels) == {"sprint:next", "work-class:dream-proposal"}
        assert cycle in row.description
    assert tracker.get(cycle).priority == 1
    with pytest.raises(ValueError):
        file([proposal])
    tracker.update(cycle, status="closed")
    assert list(lead_dream.status_lines(tmp_path, tracker)) == [
        f"dream: designer cycle {cycle} done(2 proposals)"]


def test_blocked_plate_and_owning_lead_cli(tmp_path, monkeypatch):
    import json
    from test_stop_event import _reg
    from shantytown import cli
    reg = _reg(tmp_path)
    (tmp_path / "shantytown.toml").write_text(
        GOVERNOR + "[dream]\nlead_stop = true\n[governor.dream]\nenabled = true\n")
    tracker = FilesTracker(tmp_path / "items")
    design = tracker.create("Waiting for dependency", assignee="maldoon", priority=0,
                            unreadable_deps=1)
    with pytest.raises(ValueError, match="dependency state UNKNOWN"):
        lead_dream.produce(tmp_path, reg, "maldoon", "unknown")
    tracker.update(design.id, unreadable_deps=0, open_blockers=["dependency"])
    cycle = lead_dream.produce(tmp_path, reg, "maldoon", "blocked")
    assert cycle
    artifact = tmp_path / "reviewed.json"
    artifact.write_text(json.dumps([dict(change="Batch reads", repo="owner/project",
        benefit="reduce load", cost="one day", evidence="CI logs, two calls yesterday",
        done="one call per run")]))
    args = ["--root", str(tmp_path), "--backend", "files", "work", "dream",
            "--file-proposals", cycle, str(artifact)]
    monkeypatch.setenv("SHANTY_AGENT", "ellie")
    assert cli.main(args) == cli.REFUSED
    monkeypatch.setenv("SHANTY_AGENT", "maldoon")
    assert cli.main(args) == cli.OK
    assert tracker.get("st-3").priority == 2


def test_uncertain_proposal_write_is_not_repeated(tmp_path, monkeypatch):
    cfg, card, tracker = setup(tmp_path)
    cycle = lead_dream.admit(tmp_path, cfg, card, "stop", tracker, lambda: [])
    proposal = dict(change="Batch reads", repo="owner/project", benefit="speed",
                    cost="one day", evidence="CI logs, two calls yesterday", done="one call")
    def lose_receipt(*args, **kwargs):
        raise TimeoutError
    monkeypatch.setattr(tracker, "create", lose_receipt)
    with pytest.raises(TimeoutError):
        lead_dream.file_proposals(tmp_path, tracker, card, cycle, [proposal])
    with pytest.raises(ValueError, match="pending reconciliation"):
        lead_dream.file_proposals(tmp_path, tracker, card, cycle, [proposal])
