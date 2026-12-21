from types import SimpleNamespace

import pytest

from shantytown import config, sprint_boundary, weekly_retro
from shantytown.files import FilesTracker
from shantytown.governor import Reading
from shantytown.inbox import FilesInbox
from shantytown.weekly_retro import WEEK

NOW = 1_800_000_000
CONFIG = """[dream.sprint]
enabled = true
weekly = true
administrator = "editor"
podcast_to = "audio"
"""


@pytest.fixture
def fleet(tmp_path):
    (tmp_path / "shantytown.toml").write_text(CONFIG)
    cfg = config.load(tmp_path)
    cards = [SimpleNamespace(name=name, role=role, pane=name)
             for name, role in (("editor", "worker"), ("audio", "worker"),
                                ("ops", "administrator"), ("team", "lead"))]
    reg = SimpleNamespace(all=lambda: SimpleNamespace(exact=lambda: cards))
    box = FilesInbox(tmp_path / "inbox")
    tracker = FilesTracker(tmp_path / "items")
    panes = SimpleNamespace(exists=lambda name: True)

    def tick(t=0, **usage):
        now = NOW + t

        def governor(pct):
            reading = pct if isinstance(pct, Reading) else Reading(pct=pct, at=now)
            return SimpleNamespace(policy=SimpleNamespace(max_age_seconds=300),
                                   reader=SimpleNamespace(read_all=lambda: {"seven_day": reading}))

        governors = {name: governor(value) for name, value in usage.items()}
        return weekly_retro.sweep(tmp_path, cfg, reg, governors, tracker, box, panes,
                                  lambda message: None, now=now)

    return SimpleNamespace(tick=tick, box=box, tracker=tracker, panes=panes, reg=reg,
                           state=lambda: sprint_boundary._read(tmp_path / sprint_boundary.STATE_FILE))


@pytest.mark.parametrize("name", ["codex", "base", "claude"])
def test_either_threshold_and_shared_cooldown(fleet, name):
    assert not fleet.tick(**{name: 84.99})
    assert not fleet.state().get("reports")
    assert not fleet.tick(1, **{name: 85})
    assert len(fleet.box.unread("editor")) == 1
    fleet.tick(WEEK, codex=99, base=99)
    assert len(fleet.state()["items"]) == 1
    fleet.tick(WEEK + 1, codex=0, base=0)
    assert len(fleet.state()["items"]) == 2


def test_spend_survives_reset_but_flat_balance_does_not_repeat(fleet):
    fleet.tick(codex=0)
    fleet.tick(WEEK, codex=0)
    assert not fleet.state().get("items")
    fleet.tick(WEEK + 10, codex=2)
    fleet.tick(2 * WEEK, codex=0)
    assert len(fleet.state()["items"]) == 1
    fleet.tick(3 * WEEK, codex=0)
    assert len(fleet.state()["items"]) == 1
    fleet.tick(4 * WEEK, base=89)
    fleet.tick(5 * WEEK, base=89)
    assert len(fleet.state()["items"]) == 2


def test_stale_usage_alert_does_not_veto_healthy_sibling(fleet):
    stale = Reading(pct=100, at=NOW - 3600)
    assert fleet.tick(codex=stale)
    assert not fleet.state().get("items")
    assert fleet.box.unread("ops")
    fleet.tick(codex=stale, base=85)
    assert len(fleet.state()["items"]) == 1


def test_down_overdue_and_unverified_completion_alert_then_handoff(fleet):
    fleet.panes.exists = lambda pane: False
    assert "down" in fleet.tick(codex=85)[0]
    ident, report = next(iter(fleet.state()["reports"].items()))
    item = fleet.tracker.get(ident)
    assert item.assignee == "editor"
    assert all(term in item.description for term in
               ("Grafana", "worklane", "ephemeral", "Quipu", "podcast"))
    assert any("unfinished" in a for a in fleet.tick(86400, codex=85))
    fleet.tracker.update(ident, status="closed")
    assert "without report" in fleet.tick(86401, codex=85)[0]
    assert not fleet.box.unread("audio")
    fleet.tracker.update(ident, notes="https://reports.example/week")
    fleet.tracker.update(report["lanes"]["team"], status="closed")
    assert not fleet.tick(86402, codex=85)
    assert not fleet.tick(86403, codex=85)
    assert len(fleet.box.unread("audio")) == 1
    assert not fleet.state()["reports"]


def test_failed_create_alerts_and_never_replays(fleet, monkeypatch):
    def uncertain(*args, **kwargs):
        raise RuntimeError("transport")

    monkeypatch.setattr(fleet.tracker, "create", uncertain)
    assert "failed" in fleet.tick(codex=85)[0]
    assert "pending" in fleet.tick(1, codex=86)[0]
    assert fleet.box.unread("ops")


def test_weekly_policy_and_no_duplicate_stop(tmp_path, fleet):
    path = tmp_path / "shantytown.toml"
    path.write_text(CONFIG + "codex_pct = 90\nclaude_pct = 75\n")
    policy = config.load(tmp_path).dream.sprint
    assert sprint_boundary.run(tmp_path, fleet.reg) == {}
    state = {}
    assert weekly_retro.observe(state, {"a": ("codex", Reading(pct=85))}, policy, NOW) is None
    assert weekly_retro.observe(state, {"b": ("claude", Reading(pct=75))}, policy, NOW)
    for bad in ("codex_pct = false", "claude_pct = 101", "pct = 60", "length_hours = 1"):
        path.write_text(CONFIG + bad)
        with pytest.raises(config.ConfigError):
            config.load(tmp_path)


def test_only_live_owner_tend_starts_retro(tmp_path, monkeypatch):
    from shantytown import cli, governor
    from test_tend import _Args, _Panes, _roster

    _roster(tmp_path, {name: {"role": role, "pane": name}
                       for name, role in (("editor", "worker"), ("audio", "worker"),
                                          ("team", "lead"))})
    (tmp_path / "shantytown.toml").write_text(CONFIG + """
[governor]
source = "stub"
stub_pct = 10
[[governor.tier]]
at = 95
min_priority = 1
""")
    panes = _Panes(live={"editor", "audio", "team"})
    monkeypatch.setattr(cli, "Tmux", lambda *args, **kwargs: panes)
    monkeypatch.setattr(governor, "reader_for", lambda policy: governor.StubReader(
        pct={"five_hour": 10, "seven_day": 85}))
    path = tmp_path / sprint_boundary.STATE_FILE
    cli._tend_once(_Args(tmp_path, dry_run=True, backend="files"))
    assert not path.exists()
    with monkeypatch.context() as other:
        other.setattr(cli, "runs_fleet_sweeps", lambda *args, **kwargs: False)
        cli._tend_once(_Args(tmp_path, backend="files"))
        assert not path.exists()
    cli._tend_once(_Args(tmp_path, backend="files"))
    assert len(sprint_boundary._read(path)["reports"]) == 1


def test_missed_pass_alert_and_named_account(tmp_path, fleet):
    fleet.tick(codex=5)
    alerts = fleet.tick(WEEK + 1, codex=0)
    assert any("missed" in message for message in alerts)
    assert len(fleet.state()["reports"]) == 1
    cfg = SimpleNamespace(accounts={"office": SimpleNamespace(harness="codex")})
    reader = SimpleNamespace(read_all=lambda: {"seven_day": Reading(at=NOW, pct=88)})
    gov = SimpleNamespace(reader=reader, policy=SimpleNamespace(max_age_seconds=60))
    assert weekly_retro._readings(cfg, {"office": gov}, NOW, pytest.fail)["office"][0] == "codex"
