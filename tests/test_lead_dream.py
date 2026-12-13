from dataclasses import replace
from types import SimpleNamespace

import pytest

from shantytown import config, dream, lead_dream, stop_event
from shantytown.files import FilesTracker


def setup(tmp_path):
    cfg = config.Config()
    cfg = replace(cfg, dream=replace(cfg.dream, lead_stop=True))
    cfg = replace(cfg, governor=replace(cfg.governor, dream=replace(cfg.governor.dream, enabled=True)))
    card = SimpleNamespace(name="designer", role="lead", harness="codex")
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
        "[dream]\nlead_stop = true\n[governor.dream]\nenabled = true\n")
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
