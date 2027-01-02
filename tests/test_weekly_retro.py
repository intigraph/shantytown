import time
from dataclasses import replace
from pathlib import Path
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
    return make_fleet(tmp_path)


def make_fleet(tmp_path):
    cfg = config.load(tmp_path)
    cards = [SimpleNamespace(name=name, role=role, pane=name)
             for name, role in (("editor", "worker"), ("audio", "worker"),
                                ("ops", "administrator"), ("team", "lead"))]
    reg = SimpleNamespace(all=lambda: SimpleNamespace(exact=lambda: cards))
    box = FilesInbox(tmp_path / "inbox")
    tracker = FilesTracker(tmp_path / "items")
    panes = SimpleNamespace(exists=lambda name: True)

    def tick(t=0, *, remote=None, **usage):
        now = NOW + t

        def governor(pct):
            reading = pct if isinstance(pct, Reading) else Reading(pct=pct, at=now)
            return SimpleNamespace(policy=SimpleNamespace(max_age_seconds=300),
                                   reader=SimpleNamespace(read_all=lambda: {"seven_day": reading}))

        governors = {name: governor(value) for name, value in usage.items()}
        return weekly_retro.sweep(tmp_path, cfg, reg, governors, tracker, box, panes,
                                  lambda message: None, now=now, remote=remote)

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


@pytest.mark.parametrize("pct", [85, 5])
def test_reset_survives_missing_metadata_during_cooldown(fleet, pct):
    fleet.tick(codex=Reading(pct=90, at=NOW, reset_at=NOW + 100))
    fleet.tick(50, codex=90)
    assert len(fleet.state()["items"]) == 1
    reading = Reading(pct=pct, at=NOW + 200, reset_at=NOW + WEEK + 100)
    fleet.tick(200, codex=reading)
    assert ("crossing" in fleet.state()) == (pct >= 85)
    fleet.tick(WEEK, codex=pct)
    assert len(fleet.state()["items"]) == 2


@pytest.mark.parametrize("pct", [85, 5])
def test_sample_after_reset_counts_even_if_metadata_stays_missing(fleet, pct):
    fleet.tick(codex=Reading(pct=90, at=NOW, reset_at=NOW + 100))
    fleet.tick(150, codex=Reading(pct=90, at=NOW + 99))
    assert not fleet.state().get("spent")
    fleet.tick(200, codex=pct)
    assert fleet.state()["spent"]
    assert ("crossing" in fleet.state()) == (pct >= 85)
    fleet.tick(WEEK, codex=pct)
    assert len(fleet.state()["items"]) == 2


def test_restored_reset_after_launch_does_not_repeat_spend(fleet):
    fleet.tick(codex=Reading(pct=0, at=NOW, reset_at=NOW + 100))
    fleet.tick(200, codex=85)
    assert len(fleet.state()["items"]) == 1
    fleet.tick(201, codex=Reading(pct=85, at=NOW + 201, reset_at=NOW + WEEK + 100))
    assert not fleet.state().get("spent")
    assert not fleet.state().get("crossing")
    fleet.tick(WEEK + 200, codex=0)
    assert len(fleet.state()["items"]) == 1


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
    fleet.tracker.update(ident, notes="Dashboard: https://graphs.example/week")
    fleet.tracker.update(report["lanes"]["team"], status="closed")
    assert "without report" in fleet.tick(86402, codex=85)[0]
    assert ident in fleet.state()["reports"]
    assert not fleet.box.unread("audio")
    fleet.tracker.update(ident, notes="Actions ranked\nReport URL: https://reports.example/week")
    assert not fleet.tick(86403, codex=85)
    assert not fleet.tick(86404, codex=85)
    message, = fleet.box.unread("audio")
    assert "https://reports.example/week" in message.body
    assert not fleet.state()["reports"]


def test_weekly_compile_requires_pr_feedback_review(fleet):
    fleet.tick(codex=85)
    ident, = fleet.state()["reports"]
    description = fleet.tracker.get(ident).description
    assert sprint_boundary.PR_FEEDBACK_TEMPLATE in description
    text = " ".join(description.split())
    for requirement in (
        "every managed repository", "in every lane and on every forge",
        "`read`, `partial`, `unknown` or `no PRs`", "never 0",
        "each PR once and each challenged head once", "are duplicate receipts",
        "place or release a hold apart from other review chatter",
        "two or more distinct PRs", "earliest step that could have prevented it",
        "Cite regression evidence or write `unknown`",
        "Name one owner and link a ranked work item, reusing an existing one",
        "Compare the previous sprint's actions", "escaped regressions",
        "python -m shantytown.review_outcomes SNAPSHOT",
        "Do not add polling, PR comments, gates or automatic writes",
        "Do not copy raw private text",
    ):
        assert requirement in text
    # The other weekly requirements and the closing rule still follow it.
    assert text.index("## PR feedback review") < text.index("Grafana")
    assert text.endswith("Close only after verification.")


def test_weekly_compile_names_previous_report(fleet):
    fleet.tick(codex=85)
    first, = fleet.state()["reports"]
    assert "Previous report item: none recorded here" in fleet.tracker.get(first).description
    fleet.tick(WEEK + 1, codex=90)
    second, = set(fleet.state()["reports"]) - {first}
    assert f"Previous report item: {first}." in fleet.tracker.get(second).description


def test_pr_feedback_template_matches_docs():
    doc = Path(__file__).parents[1] / "docs" / "dream.md"
    assert f"```markdown\n{sprint_boundary.PR_FEEDBACK_TEMPLATE}```" in doc.read_text()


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


def test_fleet_tend_admits_down_retro_owner(tmp_path, monkeypatch):
    from shantytown import cli, governor
    from test_tend import _Args, _Panes, _Runtime, _roster

    _roster(tmp_path, {
        "editor": {"role": "worker", "pane": "editor", "harness": "codex", "model": "test-model"},
        "audio": {"role": "worker", "pane": "audio"},
        "team": {"role": "lead", "pane": "team"},
    })
    (tmp_path / "shantytown.toml").write_text(CONFIG + """
[governor]
source = "stub"
stub_pct = 10
[[governor.tier]]
at = 95
min_priority = 1
""")
    panes = _Panes(live={"audio", "team"})
    starts = []
    runtime = _Runtime()
    runtime.start = lambda card, pane: starts.append((pane, card.harness, card.model))
    monkeypatch.setattr(cli, "_runtime", lambda *args: runtime)
    args = _Args(tmp_path, backend="files", target=2)
    cli._launches(args).record("editor", tmp_path / "shantytown.toml")
    monkeypatch.setattr(cli, "Tmux", lambda *args, **kwargs: panes)
    monkeypatch.setattr(governor, "reader_for", lambda policy: governor.StubReader(
        pct={"five_hour": 10, "seven_day": 85}))
    path = tmp_path / sprint_boundary.STATE_FILE
    cli._tend_once(_Args(tmp_path, dry_run=True, backend="files"))
    assert not path.exists()
    with monkeypatch.context() as other:
        other.setattr(cli, "runs_fleet_sweeps", lambda *args, **kwargs: False)
        cli._tend_once(args)
        assert not path.exists()
    cli._tend_once(args)
    reports = sprint_boundary._read(path)["reports"]
    assert len(reports) == 1
    assert not starts and not panes.exists("editor")
    assert any("owner editor down" in msg.body for msg in cli._inbox(args).unread("audio"))
    args.target = 3
    cli._tend_once(args)
    assert starts == [("editor", "codex", "test-model")]
    assert panes.exists("editor")
    cli._tend_once(args)
    assert len(starts) == 1
    assert sprint_boundary._read(path)["reports"] == reports


def test_missed_pass_alert_and_named_account(tmp_path, fleet):
    fleet.tick(codex=5)
    alerts = fleet.tick(WEEK + 1, codex=0)
    assert any("missed" in message for message in alerts)
    assert len(fleet.state()["reports"]) == 1
    cfg = SimpleNamespace(accounts={"office": SimpleNamespace(harness="codex")})
    reader = SimpleNamespace(read_all=lambda: {"seven_day": Reading(at=NOW, pct=88)})
    gov = SimpleNamespace(reader=reader, policy=SimpleNamespace(max_age_seconds=60))
    assert weekly_retro._readings(cfg, {"office": gov}, NOW, pytest.fail)["office"][0] == "codex"


def test_overdue_fallback_survives_partial_coverage_and_restart(fleet):
    fleet.tick(codex=0, base=0)
    stale = Reading(pct=0, at=NOW)
    assert fleet.tick(WEEK, codex=stale, base=0)
    assert fleet.state()["due"] == NOW + WEEK
    cached = Reading(pct=5, at=NOW + WEEK - 1)
    fleet.tick(WEEK + 60, codex=cached, base=stale)
    fleet.tick(WEEK + 61, codex=cached, base=0)
    assert len(fleet.state()["items"]) == 1
    assert fleet.state()["last_start"] == NOW + WEEK + 60
    assert not fleet.state()["spent"]


@pytest.mark.parametrize("cached", [
    Reading(pct=0, at=NOW + WEEK - 1),
    Reading(pct=0, at=NOW + WEEK, cache_age=10),
])
def test_quiet_rollover_requires_post_deadline_samples(fleet, cached):
    fleet.tick(codex=0, base=0)
    fleet.tick(WEEK, codex=cached, base=0)
    fleet.tick(WEEK + 1, codex=cached, base=0)
    assert fleet.state()["due"] == NOW + WEEK
    fleet.tick(WEEK + 2, codex=0, base=0)
    assert fleet.state()["due"] == NOW + 2 * WEEK + 2
    fleet.tick(WEEK + 3, codex=1, base=0)
    assert not fleet.state().get("items")


def test_replayed_sample_cannot_restore_consumed_reset_or_lower_balance(fleet):
    fleet.tick(codex=Reading(pct=0, at=NOW, reset_at=NOW + 100))
    fleet.tick(200, codex=85)
    fleet.tick(201, codex=Reading(pct=0, at=NOW + 99))
    fleet.tick(202, codex=Reading(pct=85, at=NOW + 202, reset_at=NOW + WEEK + 100))
    assert not fleet.state()["spent"]
    fleet.tick(WEEK + 200, codex=0)
    assert len(fleet.state()["items"]) == 1


@pytest.mark.parametrize("bad", [
    "https://...", "https://:443", "https://bad..host", "https://-bad.example",
    "https://[broken", "https://reports.example:abc", "https://reports.example:65536",
    "https://reports.example:", "https://[::1]junk", "https://999.1.1.1",
])
def test_invalid_report_preserves_receipt_until_corrected(fleet, bad):
    fleet.tick(codex=85)
    ident, report = next(iter(fleet.state()["reports"].items()))
    fleet.tracker.update(report["lanes"]["team"], status="closed")
    fleet.tracker.update(ident, status="closed", notes=f"Report URL: {bad}")
    for t in (1, 2):
        assert "without report" in fleet.tick(t, codex=85)[0]
        assert ident in fleet.state()["reports"]
        assert not fleet.box.unread("audio")
    url = "https://reports.example:8443/week"
    fleet.tracker.update(ident, notes=f"Report URL: {url}")
    assert not fleet.tick(3, codex=85)
    assert not fleet.tick(4, codex=85)
    message, = fleet.box.unread("audio")
    assert url in message.body
    assert not fleet.state()["reports"]


def test_missing_configured_reader_blocks_only_idle_rollover():
    cfg = SimpleNamespace(
        accounts={"office": SimpleNamespace(harness="claude", default=True)},
        governor=SimpleNamespace(active=True, by_harness={"codex": object()}),
    )
    policy = SimpleNamespace(claude_pct=85)
    state = {"due": NOW}
    alerts = []
    for pct in (0, 85):
        reader = SimpleNamespace(read_all=lambda: {"seven_day": Reading(at=NOW + pct, pct=pct)})
        gov = SimpleNamespace(reader=reader, policy=SimpleNamespace(max_age_seconds=60))
        readings = weekly_retro._readings(cfg, {"office": gov}, NOW + pct, alerts.append)
        event = weekly_retro.observe(state, readings, policy, NOW + pct)
        assert state["due"] == NOW
        assert bool(event) == (pct == 85)
    assert alerts == ["codex seven_day usage UNKNOWN"] * 2


def _finish(fleet):
    (ident, report), = fleet.state()["reports"].items()
    for lane in report["lanes"].values():
        fleet.tracker.update(lane, status="closed")
    fleet.tracker.update(ident, status="closed", notes="Report URL: https://reports.example/week")
    return ident


def test_missing_podcast_cannot_block_start_or_fake_delivery(fleet, monkeypatch):
    cards = fleet.reg.all().exact()
    cards.remove(next(c for c in cards if c.name == "audio"))
    assert "podcast" in fleet.tick(codex=85)[0]
    assert len(fleet.box.unread("editor")) == 1
    ident = _finish(fleet)
    assert "podcast delivery" in fleet.tick(1, codex=85)[0]
    assert "podcast delivery" in fleet.tick(2, codex=85)[0]
    assert len(fleet.box.unread("ops")) == 2
    assert not fleet.box.unread("audio")
    assert ident in fleet.state()["reports"]

    deliver = fleet.box.deliver_once

    def lost_ack(to, body, key):
        message = deliver(to, body, key)
        if to == "audio":
            raise TimeoutError
        return message

    def remote(name):
        return name == "audio"

    with monkeypatch.context() as patch:
        patch.setattr(fleet.box, "deliver_once", lost_ack)
        assert "TimeoutError" in fleet.tick(3, codex=85, remote=remote)[0]
    assert ident in fleet.state()["reports"]
    assert not fleet.tick(4, codex=85, remote=remote)
    assert not fleet.tick(5, codex=85, remote=remote)
    assert not fleet.state()["reports"]
    assert len(fleet.state()["items"]) == len(fleet.box.unread("audio")) == 1


def test_remote_requires_shared_backend_and_off_host_card(tmp_path, monkeypatch):
    from shantytown import cli, deployment

    args = SimpleNamespace(root=tmp_path, backend="files", registry=None)
    monkeypatch.setattr(deployment, "local_host", lambda root: "here")
    monkeypatch.setattr(deployment, "deployment_default", lambda root, key: "graph"
                        if key == "QUIPU_SERVER" else None)
    member = SimpleNamespace(name="audio", host="there")
    monkeypatch.setattr(cli, "QuipuRegistry", lambda root: SimpleNamespace(get=lambda name: member))
    assert not cli._retro_remote_recipient(args, "audio")
    args.backend = "seeds"
    assert cli._retro_remote_recipient(args, "audio")
    member.host = "here"
    with pytest.raises(LookupError):
        cli._retro_remote_recipient(args, "audio")


@pytest.mark.parametrize("explicit", [False, True])
def test_stopped_leads_excluded_from_active_lanes(tmp_path, fleet, explicit):
    from shantytown.stopped import FilesStops

    FilesStops(tmp_path / "stopped").record("inactive", NOW)
    if explicit:
        (tmp_path / "shantytown.toml").write_text(CONFIG + 'lanes = ["team", "inactive", "team"]')
        # Read the explicit policy through the same configuration path as tend.
        fleet = make_fleet(tmp_path)
    fleet.reg.all().exact().append(SimpleNamespace(name="inactive", role="lead"))
    assert not fleet.tick(codex=85)
    report, = fleet.state()["reports"].values()
    assert list(report["lanes"]) == ["team"]


def test_missing_owner_preserves_crossing_without_partial_creates(fleet):
    cards = fleet.reg.all().exact()
    owner = cards.pop(0)
    assert "owner editor" in fleet.tick(codex=85)[0]
    assert not fleet.state().get("pending") and not fleet.state().get("items")
    cards.append(owner)
    assert not fleet.tick(1, codex=85)
    assert len(fleet.state()["items"]) == 1


@pytest.mark.parametrize("reverse", [False, True])
def test_manual_guard_and_concurrent_deadline(tmp_path, fleet, reverse):
    from concurrent.futures import ThreadPoolExecutor

    sprint_boundary._save(tmp_path / sprint_boundary.STATE_FILE,
                          {"last_start": NOW, "due": NOW + WEEK})
    fleet.tick(WEEK - 1, codex=84, base=70)
    assert not fleet.state().get("items")
    # Independent passes compete for the same due fallback.
    passes = [{"codex": 85}, {"base": 85}]
    if reverse:
        passes.reverse()
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(lambda usage: fleet.tick(WEEK, **usage), passes)) == [[], []]
    fleet.tick(WEEK, codex=85, base=85)
    fleet.tick(WEEK + 1, codex=98, base=90)
    assert list(fleet.state()["items"]) == [f"weekly:{NOW + WEEK}"]
    assert len(fleet.box.unread("editor")) == 1


def test_simultaneous_crossings_and_fallback_after_manual_start(tmp_path, fleet):
    sprint_boundary._save(tmp_path / sprint_boundary.STATE_FILE,
                          {"last_start": NOW, "due": NOW + WEEK})
    fleet.tick(WEEK - 1, codex=97, base=70)
    assert not fleet.state().get("items")
    for _ in range(2):
        fleet.tick(WEEK, codex=98, base=85)
    assert len(fleet.state()["items"]) == len(fleet.box.unread("editor")) == 1


def test_unreachable_route_and_failed_alert_recover_without_new_start(fleet, monkeypatch):
    fleet.reg.all().exact().pop(1)
    fleet.tick(codex=85)
    ident = _finish(fleet)

    def unavailable(*args):
        raise OSError

    with monkeypatch.context() as patch:
        patch.setattr(fleet.box, "deliver_once", unavailable)
        alerts = fleet.tick(1, codex=85, remote=unavailable)
        assert "podcast delivery" in alerts[0] and "alert delivery failed" in alerts[1]
    assert ident in fleet.state()["reports"]
    assert not fleet.box.unread("audio")
    assert "podcast delivery" in fleet.tick(2, codex=85, remote=unavailable)[0]
    assert any("podcast delivery" in message.body for message in fleet.box.unread("ops"))
    assert len(fleet.state()["items"]) == 1


def draining(root, extra=""):
    (root / "shantytown.toml").write_text(CONFIG + """
drain_pct = { claude = 80 }
keep = ["ops", "editor"]
retro = ["team"]
retro_wait_minutes = 1
""" + extra)
    fleet = make_fleet(root)
    for card in fleet.reg.all().exact():
        card.harness = "codex" if card.name == "audio" else "claude"
    return fleet


def test_drain_once_filters_only_new_work_and_releases_on_readable_reset(tmp_path):
    from shantytown import dream_drain, feed_check
    from shantytown.stopped import FilesStops
    f = draining(tmp_path)
    reset = NOW + 500
    f.tick(base=None)
    assert not f.state()["drains"]
    assert not f.tick(1, base=Reading(pct=80, at=NOW+1, reset_at=reset))
    assert len(f.box.unread("team")) == 1
    assert not f.box.unread("audio") and not f.box.unread("editor")
    assert 'finishing="team"' in dream_drain.metrics(tmp_path)
    rows = [dict(id="urgent", priority=0), dict(id="later", priority=1)]
    for card in f.reg.all().exact():
        assert feed_check.admitted_haul(rows, card, None, print, root=tmp_path) == (
            rows[:1] if card.name == "team" else rows)
    f = draining(tmp_path)
    f.tick(2, base=70)
    f.tick(3, base=82)
    assert len(f.box.unread("team")) == 1
    FilesStops(tmp_path / "stopped").record("team", NOW+4, reason="dream drain")
    f.tick(501, base=None)
    assert f.state()["drains"]["claude"]["since"] == NOW+1
    f.tick(502, base=1)
    assert not f.state()["drains"]
    assert sum("st agent new team" in m.body for m in f.box.unread("ops")) == 1
    assert dream_drain.metrics(tmp_path).endswith(" 0\n")


@pytest.mark.parametrize("written", [True, False])
def test_drain_parts_or_timeout(tmp_path, written):
    f = draining(tmp_path)
    assert not f.tick(base=85)
    assert not f.state().get("reports")
    path = tmp_path / "dream-parts" / f"{NOW}-team.md"
    if written:
        path.write_text("We shipped.")
    else:
        f.tick(59, base=85)
        assert not f.state().get("reports")
    f.tick(1 if written else 60, base=85)
    report, = f.state()["reports"]
    assert (str(path) if written else "part missing: team") in f.tracker.get(report).description


@pytest.fixture
def live_usage(tmp_path, monkeypatch):
    from shantytown import cli
    monkeypatch.setenv("SHANTY_HOST", "local")
    usage = SimpleNamespace(pct=80)
    gov = SimpleNamespace(policy=SimpleNamespace(max_age_seconds=300),
                          reader=SimpleNamespace(read_all=lambda: {"seven_day": Reading(pct=usage.pct, at=time.time())}))
    monkeypatch.setattr(cli, "_local_governors", lambda a: (config.load(tmp_path), {"base": gov}))
    return usage


def test_only_empty_stop_can_request_drain(tmp_path, monkeypatch, live_usage):
    from shantytown import agent_hold
    f = draining(tmp_path)
    (tmp_path / "crew").mkdir()
    (tmp_path / "crew/team.json").write_text('{"role":"lead","harness":"claude","host":"local"}')
    calls = []
    monkeypatch.setattr(agent_hold.subprocess, "Popen", lambda argv, **kw: calls.append(argv))
    f.tick(base=80)
    assert not calls and not agent_hold.reason(tmp_path, "team")
    item = f.tracker.create("held", assignee="team", status="in_progress")
    assert not agent_hold.finish_turn(tmp_path, "team")
    assert not calls
    f.tracker.update(item.id, status="closed")
    assert agent_hold.finish_turn(tmp_path, "team")
    assert len(calls) == 1 and "dream drain" in calls[0][-1]


def test_drain_promotion_requires_audited_admin(tmp_path, monkeypatch):
    from shantytown import work_item
    f = draining(tmp_path)
    f.tick(base=80)
    (tmp_path / "crew").mkdir()
    (tmp_path / "crew/ops.json").write_text('{"role":"administrator"}')
    item = f.tracker.create("later", priority=2)
    args = SimpleNamespace(item=item.id, item_action="update", root=tmp_path,
                           dry_run=False, priority=0)
    monkeypatch.setenv("SHANTY_AGENT", "team")
    with pytest.raises(ValueError, match="administrator"):
        work_item.command(args, f.tracker)
    assert f.tracker.get(item.id).priority == 2
    monkeypatch.setenv("SHANTY_AGENT", "ops")
    work_item.command(args, f.tracker)
    assert f.tracker.get(item.id).priority == 0
    assert "ops raised priority" in (tmp_path / "items" / f"{item.id}.json").read_text()


def test_new_window_already_high_and_policy_rollback(tmp_path, capsys):
    from shantytown import dream_drain
    f = draining(tmp_path)
    f.tick(base=Reading(pct=80, at=NOW, reset_at=NOW+500))
    f.tick(505, base=Reading(pct=81, at=NOW+505, reset_at=NOW+WEEK))
    assert len(f.box.unread("team")) == 2
    dream_drain.show(tmp_path)
    assert f"claude drained=yes since={NOW+505} finishing=team" in capsys.readouterr().out
    (tmp_path / "shantytown.toml").write_text(CONFIG)
    assert not dream_drain.metrics(tmp_path)
    assert dream_drain.limit(tmp_path, f.reg.all().exact()[-1]) is None


@pytest.mark.parametrize("extra", ['drain_pct = { codex = -1 }', 'keep = "all"',
                                   'priority_max = true', 'retro_wait_minutes = 0',
                                   'drain_notice_hours = 0', 'drain_notice_hours = true'])
def test_invalid_drain_policy(tmp_path, extra):
    (tmp_path / "shantytown.toml").write_text(CONFIG + extra)
    with pytest.raises(config.ConfigError):
        config.load(tmp_path)


def test_drain_defers_stop_when_plate_is_unknown(tmp_path, monkeypatch):
    from shantytown import agent_hold, plate_capacity
    f = draining(tmp_path)
    (tmp_path / "crew").mkdir()
    (tmp_path / "crew/team.json").write_text('{"role":"lead","harness":"claude","host":"local"}')
    f.tick(base=80)

    def unavailable(*args, **kwargs):
        assert kwargs["admission"]
        raise RuntimeError("unreadable plate")

    monkeypatch.setattr(plate_capacity, "rows", unavailable)
    assert not agent_hold.finish_turn(tmp_path, "team")
    assert not agent_hold.reason(tmp_path, "team")


def test_replayed_crossing_does_not_drain(tmp_path):
    f = draining(tmp_path)
    f.tick(5, base=75)
    f.tick(6, base=Reading(pct=100, at=NOW))
    assert not f.state()["drains"] and not f.box.unread("team")


@pytest.mark.parametrize("blocker", [None, "in_progress", "open"])
def test_drain_releases_only_parked_work(tmp_path, monkeypatch, blocker, live_usage):
    from shantytown import agent_hold, cli
    from shantytown.files import FilesRegistry
    from shantytown.protocols import Agent
    from shantytown.tmux import NullPanes

    f = draining(tmp_path)
    FilesRegistry(tmp_path / "crew").set(Agent("team", "lead", pane="team", harness="claude", host="local"))
    panes = NullPanes(live={"team"}, owned={"team"})
    monkeypatch.setattr(cli, "_panes", lambda a: panes)
    f.tick(base=80)
    parked = [f.tracker.create("later", assignee="team", priority=2) for _ in range(3)]
    if blocker:
        f.tracker.create("held", status=blocker, assignee="team",
                         priority=0 if blocker == "open" else 3)

    def detached(argv, **kw):
        assert "--repool-work" in argv
        args = SimpleNamespace(root=tmp_path, agent="team", dry_run=False, repool_work=True,
                               reason="dream drain", registry=None)
        assert cli._cmd_stop(args) == 0

    monkeypatch.setattr(agent_hold.subprocess, "Popen", detached)
    assert agent_hold.finish_turn(tmp_path, "team") == (blocker is None)
    assert panes.exists("team") == bool(blocker)
    for item in parked:
        assert f.tracker.get(item.id).assignee == ("team" if blocker else "")


@pytest.mark.parametrize("hours", [None, 1])
def test_overdue_drain_notice_once(tmp_path, hours):
    extra = f"drain_notice_hours = {hours}\n" if hours else ""
    f = draining(tmp_path, extra)
    due = (hours or 3) * 3600
    f.tick(base=80)
    active = f.tracker.create("started", assignee="team", status="in_progress")
    parked = f.tracker.create("later", assignee="team", priority=2)
    f.tick(due - 1, base=81)
    assert not f.box.unread("ops")
    f.tick(due, base=81)
    draining(tmp_path, extra).tick(due + 1, base=81)
    notice, = f.box.unread("ops")
    assert "team" in notice.body and active.id in notice.body and parked.id not in notice.body
    assert f.tracker.get(active.id).status == "in_progress"
    body = f.box.unread("team")[0].body
    assert "state and next step" in body and "back to open" in body


@pytest.fixture
def drain_stop(tmp_path, monkeypatch, live_usage):
    from shantytown import agent_hold, cli
    from shantytown.files import FilesRegistry
    from shantytown.protocols import Agent
    from shantytown.tmux import NullPanes

    f = draining(tmp_path)
    f.cards = FilesRegistry(tmp_path / "crew")
    f.cards.set(Agent("team", "lead", pane="team", harness="claude", host="local"))
    f.cards.set(Agent("ops", "administrator", host="local"))
    f.panes = NullPanes(live={"team"}, owned={"team"})
    monkeypatch.setenv("SHANTY_HOST", "local")
    monkeypatch.setattr(cli, "_panes", lambda a: f.panes)
    monkeypatch.setattr(cli, "_tracker", lambda a: f.tracker)
    f.usage = live_usage
    f.tick(base=80)
    f.calls = []
    monkeypatch.setattr(agent_hold.subprocess, "Popen", lambda argv, **kw: f.calls.append(argv))
    assert agent_hold.finish_turn(tmp_path, "team")
    f.stop = lambda: cli._cmd_stop(SimpleNamespace(root=tmp_path, agent="team", dry_run=False,
                                                  repool_work=True, reason="dream drain", registry=None))
    return f


@pytest.mark.parametrize("path", ["retry", "child"])
@pytest.mark.parametrize("change", ["reset", "since", "keep", "host", "harness", "lost", "low", "card"])
def test_stale_drain_cannot_stop(tmp_path, drain_stop, change, path):
    from shantytown import agent_hold

    f = drain_stop
    state = f.state()
    if change == "reset":
        state["drains"].clear()
    elif change == "since":
        state["drains"]["claude"]["since"] += 1
    elif change == "keep":
        draining_config = tmp_path / "shantytown.toml"
        draining_config.write_text(draining_config.read_text().replace('"ops",', '"team",'))
    elif change in ("host", "harness"):
        card = f.cards.get("team")
        f.cards.set(replace(card, host="remote") if change == "host" else replace(card, harness="codex"))
    elif change == "card":
        (tmp_path / "crew/team.json").unlink()
    else:
        f.usage.pct = None if change == "lost" else 79
    sprint_boundary._save(tmp_path / sprint_boundary.STATE_FILE, state)
    if path == "retry":
        assert not agent_hold.finish_turn(tmp_path, "team")
        assert len(f.calls) == 1
    else:
        assert f.stop() != 0
    assert f.panes.exists("team")
    assert not agent_hold.reason(tmp_path, "team")


@pytest.mark.parametrize("failure", [None, "second", "late"])
def test_drain_reconciles_release(drain_stop, monkeypatch, failure):
    f = drain_stop
    items = [f.tracker.create("parked", priority=2, assignee="team") for _ in range(3)]
    update = f.tracker.update
    attempts = []

    def release(key, **kwargs):
        attempts.append(key)
        if len(attempts) == 1:
            items.append(f.tracker.create("urgent", priority=0, assignee="team"))
        if (failure == "second" and len(attempts) == 2) or (failure == "late" and key == items[-1].id):
            raise OSError("release unavailable")
        return update(key, **kwargs)

    monkeypatch.setattr(f.tracker, "update", release)
    result = f.stop()
    assert f.panes.exists("team") == (failure == "second")
    if failure:
        notice, = f.box.unread("ops")
        assert all(item.id in notice.body for item in (items[:3] if failure == "second" else items[-1:]))
    else:
        assert result == 0
        assert not f.box.unread("ops")
        assert all(not f.tracker.get(item.id).assignee for item in items)


@pytest.mark.parametrize("operator", [False, True])
def test_drain_rechecks_after_handoff(tmp_path, drain_stop, monkeypatch, operator):
    from shantytown import agent_hold

    f = drain_stop
    f.tracker.create("later", priority=2, assignee="team")
    update = f.tracker.update

    def release(key, **kwargs):
        result = update(key, **kwargs)
        f.usage.pct = None
        if operator:
            agent_hold.clear(tmp_path, "team")
            agent_hold.hold(tmp_path, "team", "operator")
        return result

    monkeypatch.setattr(f.tracker, "update", release)
    assert f.stop() != 0
    assert f.panes.exists("team")
    record = agent_hold.store(tmp_path).get("team")
    assert (record.by == "operator") if operator else record is None


def test_drain_failed_batch_survives_hold_change(tmp_path, drain_stop, monkeypatch):
    from shantytown import agent_hold

    f = drain_stop
    items = [f.tracker.create("parked", priority=2, assignee="team") for _ in range(3)]
    update = f.tracker.update
    returned = []

    def release(key, **kwargs):
        if returned:
            raise OSError("second release failed")
        result = update(key, **kwargs)
        returned.append(key)
        agent_hold.clear(tmp_path, "team")
        agent_hold.hold(tmp_path, "team", "operator")
        return result

    monkeypatch.setattr(f.tracker, "update", release)
    assert f.stop() != 0
    assert f.panes.exists("team")
    assert agent_hold.store(tmp_path).get("team").by == "operator"
    assert not f.tracker.get(returned[0]).assignee
    notice, = f.box.unread("ops")
    assert all(item.id in notice.body for item in items)


def test_drain_failed_batch_after_refusal(tmp_path, drain_stop, monkeypatch, capsys):
    from shantytown import agent_hold

    f = drain_stop
    hold = agent_hold.store(tmp_path).get("team")
    urgent = f.tracker.create("urgent", priority=0, assignee="team")
    assert f.stop() != 0
    first, = f.box.unread("ops")
    assert "stop failed" in first.body
    assert agent_hold.store(tmp_path).get("team") == hold
    f.tracker.update(urgent.id, assignee="")
    f.tracker.create("parked", priority=2, assignee="team")
    update = f.tracker.update
    late = []

    def release(key, **kwargs):
        if late:
            raise OSError("late release failed")
        late.append(f.tracker.create("late", priority=0, assignee="team").id)
        return update(key, **kwargs)

    monkeypatch.setattr(f.tracker, "update", release)
    assert f.stop() == 0
    assert not f.panes.exists("team")
    notices = f.box.unread("ops")
    assert len(notices) == 2
    assert any("post-stop" in n.body and late[0] in n.body for n in notices)
    agent_hold.notify_failure(tmp_path, "team", hold, stopped=True, items=late)
    assert len(f.box.unread("ops")) == 2
    assert "administrator notice failed" not in capsys.readouterr().err


def test_drain_failure_key_tracks_phase_and_batch(tmp_path, drain_stop, capsys):
    from shantytown import agent_hold

    hold = agent_hold.store(tmp_path).get("team")
    for stopped, items in [(False, ["b", "a"]), (False, ["a", "b"]),
                           (True, ["a", "b"]), (True, ["a"])]:
        agent_hold.notify_failure(tmp_path, "team", hold, stopped=stopped, items=items)
    assert len(drain_stop.box.unread("ops")) == 3
    assert "administrator notice failed" not in capsys.readouterr().err


LOCAL_DRAIN = """[dream.sprint]
enabled = true
drain_pct = { claude = 80 }
keep = ["ops"]
priority_max = 1
drain_notice_hours = 2
"""


@pytest.mark.parametrize("setting", ["retro = []", "retro_wait_minutes = 60"])
def test_retro_settings_require_weekly(tmp_path, setting):
    (tmp_path / "shantytown.toml").write_text(LOCAL_DRAIN + setting)
    with pytest.raises(config.ConfigError, match=setting.split()[0] + " requires weekly = true"):
        config.load(tmp_path)


def test_local_drain_skips_sprint_retro_and_podcast(tmp_path, monkeypatch):
    from shantytown import dream_drain
    (tmp_path / "shantytown.toml").write_text(LOCAL_DRAIN + "weekly = false\n")
    f = make_fleet(tmp_path)
    editor, audio, ops, team = f.reg.all().exact()
    for card in (editor, audio, ops, team):
        card.harness = "claude"
    audio.host = "other"
    monkeypatch.setattr(weekly_retro, "_follow_up", lambda *args: pytest.fail("podcast"))
    assert not f.tick(base=90)
    assert not f.tick(WEEK, base=91)
    assert sprint_boundary.run(tmp_path, f.reg) == {}
    assert not {"items", "reports", "due", "crossing", "spent", "parts_since"} & f.state().keys()
    assert dream_drain.limit(tmp_path, team) == 1
    assert dream_drain.limit(tmp_path, ops) is None
    assert not f.box.unread("audio")
    assert len(f.box.unread("team")) == 1
    assert list(dream_drain.status(tmp_path)) == [("claude", NOW, "editor,team")]


@pytest.mark.parametrize("weekly", [False, True])
def test_pool_drain_without_standing_agents(tmp_path, weekly):
    from shantytown import cli, ephemeral
    path = tmp_path / "shantytown.toml"
    path.write_text(LOCAL_DRAIN + ('weekly = true\npodcast_to = "audio"\n' if weekly else ""))
    f = make_fleet(tmp_path)
    cards = f.reg.all().exact()
    cards[:] = [card for card in cards if card.role == "administrator"]
    cards[0].dangerous = False
    f.panes.exists = lambda name: False
    admin, _ = cli._spawn_administrator(f.reg, config.load(tmp_path))
    req = ephemeral.Request(job="task", item="example", repo="org/project", harness="claude")
    args = dict(root=tmp_path, policy=config.Ephemeral(max_agents=5), actor=admin,
                administrator=admin, host=None, now=NOW, role_of=lambda name: cards[0].role)
    assert not f.tick(base=79)
    assert ephemeral.plan(req, priority=2, **args)
    assert not f.tick(1, base=Reading(pct=80, at=NOW+1, reset_at=NOW+100))
    assert f.state()["drains"]["claude"]["targets"] == []
    assert ephemeral.plan(req, priority=1, item_priority=1, **args)
    if weekly:
        assert ephemeral.plan(req, priority=2, **args)
    else:
        for fields in (dict(priority=2, item_priority=2), dict(priority=0, item_priority=2),
                       dict(priority=0, item_priority=None), dict(priority=None)):
            with pytest.raises(ephemeral.OverCap, match="dream drain"):
                ephemeral.plan(req, **fields, **args)
        assert ephemeral.plan(replace(req, harness="codex"), priority=2, **args)
        assert not f.tick(101, base=1)
        assert ephemeral.plan(req, priority=2, **args)


def test_non_owner_tend_drains_local_pool(tmp_path, monkeypatch):
    from shantytown import cli, dream_drain, ephemeral, governor
    from test_tend import _Args, _Panes, _Runtime, _roster

    _roster(tmp_path, {})
    (tmp_path / "shantytown.toml").write_text(LOCAL_DRAIN + """
[governor]
source = "stub"
stub_pct = 10
[[governor.tier]]
at = 95
min_priority = 1
""")
    monkeypatch.setattr(cli, "_runtime", lambda *args: _Runtime())
    monkeypatch.setattr(cli, "Tmux", lambda *args, **kwargs: _Panes(live=set()))
    monkeypatch.setattr(cli, "runs_fleet_sweeps", lambda *args, **kwargs: False)
    monkeypatch.setattr(governor, "reader_for", lambda policy: governor.StubReader(
        pct={"five_hour": 10, "seven_day": 85}))
    cli._tend_once(_Args(tmp_path, backend="files"))
    assert dream_drain.pool_limit(tmp_path, "claude") == 1
    kicks = []
    monkeypatch.setattr(ephemeral, "kick_drain", lambda root: kicks.append(root))
    cli._tend_once(_Args(tmp_path, backend="files"))
    assert not kicks
    state = tmp_path / sprint_boundary.STATE_FILE
    saved = sprint_boundary._read(state)
    saved["drains"]["claude"]["sources"] = {name: 1 for name in saved["drains"]["claude"]["sources"]}
    sprint_boundary._save(state, saved)
    monkeypatch.setattr(governor, "reader_for", lambda policy: governor.StubReader(
        pct={"five_hour": 10, "seven_day": 1}))
    cli._tend_once(_Args(tmp_path, backend="files"))
    assert dream_drain.pool_limit(tmp_path, "claude") is None and kicks == [tmp_path]
