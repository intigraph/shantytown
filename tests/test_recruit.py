"""The ephemeral pool recruits from ranked ready work (shantytown/recruit.py)."""
from forge_fixtures import GITHUB, FORGEJO
import json
import subprocess
from types import SimpleNamespace

import pytest

from shantytown import cli
from shantytown import ephemeral as eph
from shantytown import governor_balance as gb
from shantytown import recruit
from shantytown.config import Ephemeral

from test_ephemeral import _st, store  # noqa: F401 — the shared spawn fixture

NOW = 1_800_000_000.0


def row(ident, **fields):
    base = {"id": ident, "title": f"work {ident}", "status": "open", "priority": 2,
            "labels": ["repo:o/n"], "rank": None, "created_at": "2026-12-01T00:00:00Z"}
    base.update(fields)
    return base


def state(**changes):
    base = dict(pr_heads={"o/n": [], "o/m": []})
    base.update(changes)
    return recruit.State(**base)


# --- pure pick order ------------------------------------------------------------

def test_rank_orders_directive_then_focus_then_lanes():
    rows = [row("later-1", lane="later"), row("unlaned-1"), row("next-1", lane="next"),
            row("now-1", lane="now"), row("child", parent="epic-a", lane="later"),
            row("epic-a", issue_type="epic", lane="later"),
            row("dir-1", lane="later", directive_links=["om-1"])]
    picks = recruit.rank(rows, state(focus=frozenset({"epic-a"})))
    # The epic is the focus, not task work: the shared ready selection drops it.
    assert [p["item"] for p in picks] == ["dir-1", "child", "now-1", "next-1",
                                          "unlaned-1", "later-1"]
    assert [p["tier"] for p in picks][:2] == ["directive", "focus"]


def test_rank_keeps_priority_then_seeds_rank_inside_a_tier():
    rows = [row("b", lane="next", priority=2, rank="10"), row("a", lane="next", priority=1, rank="90"),
            row("c", lane="next", priority=2, rank="05")]
    assert [p["item"] for p in recruit.rank(rows, state())] == ["a", "c", "b"]


@pytest.mark.parametrize("fields,changes,reason", [
    ({"labels": ["repo:o/n", "hold"]}, {}, "held"),
    ({"labels": ["repo:o/n", "feed:held"]}, {}, "held"),
    ({"labels": ["repo:o/n", "blocked:human"]}, {}, "blocked"),
    ({"status": "blocked"}, {}, "blocked"),
    ({"labels": ["repo:o/n", "human-blocked"]}, {}, "blocked"),
    ({"labels": ["repo:o/n", "acceptance-window:open"]}, {}, "blocked"),
    ({"title": "Release: unmerged dependency"}, {}, "blocked"),
    ({"title": "Smoke test: pending install"}, {}, "blocked"),
    ({"labels": ["repo:o/n", "parked"]}, {}, "parked"),
    ({"title": "later #parked"}, {}, "parked"),
    ({"labels": ["repo:o/n", "decision-needed"]}, {}, "decision-needed"),
    ({"assignee": "crew/owen"}, {}, "assigned"),
    ({}, {"claimed": frozenset({"x"})}, "claimed"),
    ({}, {"cooling": frozenset({"x"})}, "cooling"),
    ({"labels": []}, {}, "repo-unknown"),
    ({"labels": ["repo:o/n", "repo:o/m"]}, {}, "repo-unknown"),
    ({"labels": ["repo:not-a-slug"]}, {}, "repo-unknown"),
    ({}, {"forgejo": frozenset({"o/n"})}, "forge-token"),
    ({}, {"pr_heads": {}}, "pr-unknown"),
    ({}, {"pr_heads": {"o/n": None}}, "pr-unknown"),
    ({}, {"pr_heads": {"o/n": ["fix/x-repair"]}}, "open-pr"),
])
def test_each_skip_rule_says_no(fields, changes, reason):
    item = row("x", **fields)
    assert recruit.skip_reason(item, state(**changes)) == reason
    assert recruit.rank([item], state(**changes)) == []


def test_an_eligible_row_has_no_skip_reason():
    assert recruit.skip_reason(row("x"), state()) is None
    assert recruit.skip_reason(row("x"), state(forgejo=frozenset({"o/n"}), forge_token=True)) is None


@pytest.mark.parametrize("verdict", [gb.BALANCED, gb.REFRESH, gb.UNRATED])
def test_fill_balances_each_reservation(tmp_path, verdict):
    asked = []
    out, _ = fill(tmp_path, [row(str(i)) for i in range(7)], pol=policy(max_agents=7),
                  admits=lambda h: asked.append(h) or True, balance=gb.Balance(verdict))
    assert [t["harness"] for t in out.queued] == ["codex", "claude"] * 3 + ["codex"]
    assert asked == ["claude", "codex"]


def test_named_account_preference_only_routes_default_accounts(monkeypatch):
    account = SimpleNamespace(harness="claude", default=True)
    cfg = SimpleNamespace(accounts={"standard": account})
    monkeypatch.setattr(cli, "_fleet_balance", lambda a, harnesses=None: gb.Balance(gb.PREFER, "standard"))
    assert cli._spawn_balance(None, cfg).prefer == "claude"
    account.default = False
    assert cli._spawn_balance(None, cfg) is None


def test_ready_event_counts_previous_tickets_and_live_jobs(tmp_path):
    pol = policy(max_agents=4)
    eph.write(tmp_path, dict(name="eph-task-aaaaaa", state=eph.LIVE,
                             item="busy", job="task", harness="codex"))
    for item, verdict, expected in [
            ("a", gb.Balance(gb.REFRESH), "claude"),
            ("b", gb.Balance(gb.PREFER, "codex"), "codex"),
            ("c", gb.Balance(gb.BALANCED), "claude")]:
        event = dict(item=item, event_id=item, revision="v1")
        ticket, why = recruit.enqueue_ready_work(tmp_path, pol, event, row(item),
                                                  admits=lambda h: True, balance=verdict)
        assert ticket and ticket["harness"] == expected, why


def test_preference_stops_at_cap(tmp_path):
    pol = policy(max_agents=4, max_agents_by_harness={"claude": 2})
    out, _ = fill(tmp_path, [row(str(i)) for i in range(4)], pol=pol,
                  balance=gb.Balance(gb.PREFER, "base"))
    assert [t["harness"] for t in out.queued] == ["claude", "claude", "codex", "codex"]


def test_relative_load_and_configured_tie(tmp_path):
    pol = policy(max_agents=5, max_agents_by_harness={"claude": 2, "codex": 6},
                 harness_by_job={"task": "claude"})
    out, _ = fill(tmp_path, [row(str(i)) for i in range(5)], pol=pol)
    assert [t["harness"] for t in out.queued] == ["claude", "codex", "codex", "codex", "claude"]


def test_spawn_counts_live_jobs_when_balance_is_stale(store, monkeypatch):
    root, _, launched = store
    config = root / "shantytown.toml"
    config.write_text(config.read_text().replace("max_agents = 1", "max_agents = 2"))
    monkeypatch.setattr(cli, "_fleet_balance", lambda a, harnesses=None: gb.Balance(gb.REFRESH))
    for item in ("it-1", "it-2"):
        assert _st(root, "--ephemeral", "--job", "task", "--repo", "o/n", "--item", item) == cli.OK
    assert [card.harness for card in launched] == ["codex", "claude"]


@pytest.mark.parametrize("refused, override, expected", [
    ("", None, "claude"), ("claude", None, "codex"), ("", "codex", "codex")])
def test_spawn_balance(store, monkeypatch, refused, override, expected):
    root, _, _ = store
    monkeypatch.setattr(cli, "_fleet_balance", lambda a, harnesses=None: gb.Balance(gb.PREFER, "base"))
    monkeypatch.setattr(cli, "_spawn_governor_refusal",
                        lambda a, card: "held" if card.harness == refused else "")
    args = ["--harness", override] if override else []
    assert _st(root, "--ephemeral", "--job", "task", "--repo", "o/n", "--item", "it-1",
               *args) == cli.OK
    assert [r["harness"] for r in eph.live(root)] == [expected]


# --- fill ------------------------------------------------------------------------

def policy(**changes):
    return Ephemeral(**{"max_agents": 2, "recruit": True, **changes})


def fill(root, rows, *, pol=None, now=NOW, admits=lambda h: True, heads=lambda repo: [], **kw):
    reads = []

    def read_ready():
        reads.append(1)
        if isinstance(rows, Exception):
            raise rows
        return rows
    out = recruit.fill(root, pol or policy(), read_ready=read_ready, admits=admits,
                       pr_heads=heads, now=now, log=lambda line: None, **kw)
    return out, reads


def test_fill_queues_ranked_work_into_free_slots_as_pool_tickets(tmp_path):
    out, reads = fill(tmp_path, [row("a", lane="later"), row("b", lane="next"), row("c")])
    assert reads == [1]
    ts = eph.tickets(tmp_path)
    assert sorted(t["item"] for t in ts) == ["b", "c"]
    assert {t["requester"] for t in ts} == {"pool"}
    assert {(t["job"], t["repo"], t["harness"]) for t in ts} == {
        ("task", "o/n", "claude"), ("task", "o/n", "codex")}
    assert "2 of 2 free slot(s) filled" in out.line()


def test_gated_ready_work_leaves_the_slot_for_actionable_work(tmp_path):
    # Human-only root resize, release dependency, alert observation and
    # post-install verification can all appear in the ready snapshot.
    eph.write(tmp_path, finished("eph-task-aaaaaa", "unchanged", "blocked", NOW - 7 * 3600))
    gated = [
        row("verify", title="Release verification: waiting for acceptance"),
        row("accept", title="Awaiting acceptance"),
        row("wait", labels=["repo:o/n", "waiting-for-acceptance"]),
        row("await", labels=["repo:o/n", "awaiting-acceptance"]),
        row("resize", title="Resize hypervisor root", blocker_kind="human"),
        row("release", title="Ship release", open_blockers=["unmerged-fix"]),
        row("observe", title="Verify pool alert: 24h acceptance window still open"),
        row("smoke", title="Smoke test", labels=["repo:o/n", "install:pending"]),
    ]
    eligible = row("fix", priority=3, title="Fix installer after acceptance window closed")
    unchanged = row("unchanged", updated_at="2026-12-01T00:00:00Z", revision=1)
    out, _ = fill(tmp_path, gated + [unchanged, eligible], pol=policy(max_agents=1))
    assert out.skipped == {"blocked": len(gated), "blocked-reported": 1}
    snapshot = recruit.snapshot(tmp_path, [unchanged], pr_heads=lambda repo: [], now=NOW)
    event = {"item": "unchanged", "revision": 1}
    assert recruit.ready_work_check(event, [unchanged], snapshot, set()) == (
        "pending", "blocked-reported")
    assert [t["item"] for t in eph.tickets(tmp_path)] == ["fix"]
    assert recruit.ready_work_check(
        {"item": "fix", "revision": 1}, [dict(eligible, revision=1)], state(), set()) is None
    for item in gated:
        event = {"item": item["id"], "revision": 1}
        assert recruit.ready_work_check(event, [dict(item, revision=1)], state(), set()) == (
            "superseded", "blocked")


def test_unreadable_dependencies_keep_the_event_pending():
    item = row("release", revision=1, unreadable_deps=1)
    event = {"item": "release", "revision": 1}
    assert recruit.rank([item], state()) == []
    assert recruit.ready_work_check(event, [item], state(), set()) == (
        "pending", "dependencies-unknown")
    item.update(unreadable_deps=0, open_blockers=[])
    assert recruit.ready_work_check(event, [item], state(), set()) is None


def test_a_full_pool_reads_nothing(tmp_path):
    fill(tmp_path, [row("a"), row("b")])
    out, reads = fill(tmp_path, [row("c")])
    assert reads == [] and out.queued == []
    assert "pool full" in out.line()


def test_a_paused_pool_reads_nothing(tmp_path):
    eph.set_pool(tmp_path, actor="boss", now=NOW, paused=True)
    out, reads = fill(tmp_path, [row("a")])
    assert reads == [] and eph.tickets(tmp_path) == []


def test_unknown_ready_read_recruits_nothing(tmp_path):
    for answer in (RuntimeError("tracker down"), None, [["not a row"]]):
        out, _ = fill(tmp_path, answer)
        assert out.queued == [] and "UNKNOWN" in out.line()
    assert eph.tickets(tmp_path) == []


@pytest.mark.parametrize("answer,category", [
    (RuntimeError("br ready failed: push read UNKNOWN [reason=proof_budget]: private"), "proof_budget"),
    (RuntimeError("br ready failed: sd: push read UNKNOWN [reason=proof_budget]"), "proof_budget"),
    (RuntimeError("br ready failed: push read UNKNOWN [reason=unavailable]: "
                  "private [reason=proof_budget]"), "unavailable"),
    (RuntimeError("br ready failed: push read UNKNOWN: private [reason=proof_budget]"), "unavailable"),
    (RuntimeError("private [reason=proof_budget_extra]"), "unavailable"),
    (RuntimeError("board down\nprivate [reason=proof_budget]"), "unavailable"),
    (RuntimeError("x" * 300 + "[reason=proof_budget]"), "unavailable"),
    (ConnectionError("private"), "unavailable"),
    (["private"], "malformed"),
])
def test_unknown_ready_reason_is_bounded_and_single_read(tmp_path, answer, category):
    out, reads = fill(tmp_path, answer, heads=lambda repo: pytest.fail("forge read"))
    assert reads == [1] and not out.queued and not eph.tickets(tmp_path)
    assert out.line() == f"recruit: UNKNOWN ready read ({category}); nothing recruited"
    assert recruit._observations(tmp_path) == {
        "at": NOW, "candidates": None, "skipped": {}, "totals": {"unknown": 1},
        "unknown_reason": category,
    }
    assert recruit._ranked_evidence(tmp_path, NOW) == f"0m ago, candidates UNKNOWN ({category})"


def test_unknown_reason_tracks_only_latest_ready_read(tmp_path):
    fill(tmp_path, RuntimeError("[reason=proof_budget]"))
    fill(tmp_path, [], now=NOW - 1)
    fill(tmp_path, [], now=NOW + 1, disk_hold=lambda: "below floor")
    assert recruit._observations(tmp_path)["unknown_reason"] == "proof_budget"
    fill(tmp_path, [], now=NOW + 2)
    assert "unknown_reason" not in recruit._observations(tmp_path)


def test_disk_floor_holds_the_fill(tmp_path):
    out, reads = fill(tmp_path, [row("a")], disk_hold=lambda: "below floor")
    assert reads == [] and eph.tickets(tmp_path) == []


def test_governor_refusals_are_the_brake(tmp_path):
    out, _ = fill(tmp_path, [row("a", priority=2), row("b", priority=1)],
                  admits=lambda h: h == "codex")
    assert sorted((t["item"], t["harness"]) for t in eph.tickets(tmp_path)) == [
        ("a", "codex"), ("b", "codex")]
    for ticket in eph.tickets(tmp_path):
        eph.settle(tmp_path, ticket["id"])
    out, _ = fill(tmp_path, [row("a", priority=0)], admits=lambda h: False)
    assert eph.tickets(tmp_path) == [] and "refused claude, codex" in out.line()


def test_a_harness_cap_moves_work_to_the_fallback_or_stops(tmp_path):
    pol = policy(max_agents_by_harness={"claude": 0})
    fill(tmp_path, [row("a", priority=2), row("b", priority=0)], pol=pol)
    assert sorted((t["item"], t["harness"]) for t in eph.tickets(tmp_path)) == [
        ("a", "codex"), ("b", "codex")]


def test_live_and_queued_items_are_not_recruited_twice(tmp_path):
    rec = {"name": "eph-task-aaaaaa", "job": "task", "item": "a", "state": eph.LIVE,
           "harness": "claude"}
    eph.write(tmp_path, rec)
    fill(tmp_path, [row("a"), row("b"), row("c")], pol=policy(max_agents=3))
    assert sorted(t["item"] for t in eph.tickets(tmp_path)) == ["b", "c"]
    fill(tmp_path, [row("b"), row("c"), row("d")], pol=policy(max_agents=5))
    assert sorted(t["item"] for t in eph.tickets(tmp_path)) == ["b", "c", "d"]


def test_a_dropped_recruit_cools_its_item(tmp_path):
    fill(tmp_path, [row("a")], pol=policy(max_agents=1))
    (ticket,) = eph.tickets(tmp_path)
    eph.drop(tmp_path, ticket["id"], "launch refused: test", NOW)
    fill(tmp_path, [row("a"), row("b")], pol=policy(max_agents=1))
    assert [t["item"] for t in eph.tickets(tmp_path)] == ["b"]


def test_unreadable_pr_list_skips_only_that_repository(tmp_path):
    def heads(repo):
        if repo == "o/m":
            raise RuntimeError("forge down")
        return ["feature/b-fix"]
    fill(tmp_path, [row("a", labels=["repo:o/m"]), row("b"), row("c")], heads=heads)
    assert [t["item"] for t in eph.tickets(tmp_path)] == ["c"]


def test_each_recruit_gets_one_item_comment(tmp_path):
    said = []
    fill(tmp_path, [row("a")], comment=lambda item, body: said.append((item, body)),
         source="drain")
    assert len(said) == 1 and said[0][0] == "a" and "[pool] recruited" in said[0][1]


def test_a_comment_failure_keeps_the_recruit(tmp_path):
    def broken(item, body):
        raise RuntimeError("tracker down")
    out, _ = fill(tmp_path, [row("a")], comment=broken)
    assert [t["item"] for t in eph.tickets(tmp_path)] == ["a"]


# --- triggers --------------------------------------------------------------------

def test_kick_drain_with_an_empty_queue_starts_a_drain_only_when_recruiting(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **kw: started.append(argv))
    monkeypatch.delenv("SHANTY_AGENT", raising=False)
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\nmax_agents = 2\nrecruit = false\n")
    assert eph.kick_drain(tmp_path) is False and started == []
    # Unset means off: Chaski's ready-work condition is the ready-item recruiter.
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\nmax_agents = 2\n")
    assert eph.kick_drain(tmp_path) is False and started == []
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\nmax_agents = 2\nrecruit = true\n")
    assert eph.kick_drain(tmp_path) is True
    assert started and started[0][-1] == "--drain"


def test_the_pool_does_not_recruit_by_default_and_true_opts_in(tmp_path):
    from shantytown import config
    assert config.Ephemeral().recruit is False
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\nmax_agents = 2\n")
    assert config.load(tmp_path).ephemeral.recruit is False
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\nrecruit = true\n")
    assert config.load(tmp_path).ephemeral.recruit is True
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\nrecruit = false\n")
    assert config.load(tmp_path).ephemeral.recruit is False


def test_recruit_config_must_be_a_boolean(tmp_path):
    from shantytown import config
    (tmp_path / "shantytown.toml").write_text('[ephemeral]\nrecruit = "yes"\n')
    _cfg, err = config.load_or_default(tmp_path)
    assert err and "ephemeral.recruit" in str(err)


@pytest.fixture
def recruiting(store, monkeypatch):
    root, panes, launched = store
    toml = root / "shantytown.toml"
    toml.write_text(toml.read_text().replace("max_agents = 1", "max_agents = 2")
                    .replace("recruit = false", "recruit = true"))
    rows = [row("it-1", lane="next", priority=1), row("it-2", lane="later")]

    class Ready:
        def exact(self):
            return rows

    class Adapter:
        def recruitment_ready(self):
            return Ready()
    from shantytown import feed_check
    monkeypatch.setattr(feed_check, "backend_adapter", lambda root, reg, cwd=None: Adapter())
    monkeypatch.setattr(cli, "_spawn_governor_refusal", lambda a, card: "")
    monkeypatch.setattr(cli, "_lifecycle_api", lambda rec: lambda path: [])
    monkeypatch.setattr(cli, "_spawn_item_comment", lambda a, **_: lambda item, body: 1)
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")
    return root, panes, launched


def test_recruit_command_is_off_when_switched_off(store, monkeypatch, capsys):
    root, _panes, _launched = store
    assert _st(root, "--recruit") == cli.OK
    assert "recruit: off" in capsys.readouterr().out
    assert eph.tickets(root) == []


def test_recruit_command_queues_and_kicks_the_drain(recruiting, monkeypatch, capsys):
    root, _panes, launched = recruiting
    kicks = []
    monkeypatch.setattr(eph, "kick_drain", lambda r, **kw: kicks.append(r))
    assert _st(root, "--recruit") == cli.OK
    assert sorted(t["item"] for t in eph.tickets(root)) == ["it-1", "it-2"]
    assert kicks == [root] and launched == []
    assert "2 of 2 free slot(s) filled" in capsys.readouterr().out


def test_a_drain_with_an_empty_queue_recruits_and_launches_as_the_administrator(recruiting, capsys):
    root, _panes, launched = recruiting
    assert _st(root, "--drain") == cli.OK
    names = sorted(r["item"] for r in eph.live(root))
    assert names == ["it-1", "it-2"] and len(launched) == 2
    assert {r["spawned_by"] for r in eph.live(root)} == {"boss"}
    assert eph.tickets(root) == []
    # The pool is now full: the next drain reads nothing and launches nothing.
    assert _st(root, "--drain") == cli.OK
    assert len(launched) == 2


def test_a_drain_with_no_recruit_key_recruits_nothing_from_ranked_ready_work(recruiting, monkeypatch,
                                                                            capsys):
    # The drain was a second recruiter beside Chaski while it defaulted on. With
    # the key absent it must not even read the ready list.
    root, _panes, launched = recruiting
    toml = root / "shantytown.toml"
    toml.write_text(toml.read_text().replace("recruit = true\n", ""))
    assert "recruit" not in toml.read_text().replace("require_verified_identity", "")
    from shantytown import feed_check
    monkeypatch.setattr(feed_check, "backend_adapter",
                        lambda *a, **kw: pytest.fail("the drain read the ready list"))
    assert _st(root, "--drain") == cli.OK
    assert launched == [] and eph.live(root) == [] and eph.tickets(root) == []
    assert _st(root, "--recruit") == cli.OK
    assert "recruit: off" in capsys.readouterr().out
    assert eph.tickets(root) == []


def test_a_job_cannot_recruit(recruiting, monkeypatch):
    root, _panes, _launched = recruiting
    monkeypatch.setenv("SHANTY_AGENT", "eph-task-abcdef")
    assert _st(root, "--recruit") == cli.REFUSED
    assert eph.tickets(root) == []


def test_fill_ranks_all_ready_rows_before_capping_eligible_picks(tmp_path):
    rows = [row(f"assigned-{n}", assignee="crew/member") for n in range(60)]
    rows += [row(f"ordinary-{n}", lane="later") for n in range(60)]
    rows += [row("top", lane="now", priority=0)]
    out, _ = fill(tmp_path, rows, pol=policy(max_agents=1))
    assert [t["item"] for t in out.queued] == ["top"]


def test_governor_reads_do_not_hold_the_ledger_lock(tmp_path):
    import fcntl
    # A host's ledger directory exists; the fill no longer takes the lock (and
    # so creates it) before the probe.
    eph.ledger_dir(tmp_path).mkdir(parents=True, exist_ok=True)

    def admits(harness):
        with (eph.ledger_dir(tmp_path) / ".lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(handle, fcntl.LOCK_UN)
        return True

    out, _ = fill(tmp_path, [row("top")], admits=admits)
    assert [t["item"] for t in out.queued] == ["top"]


def test_capacity_is_rechecked_after_governor_probe(tmp_path):
    def admits(harness):
        if harness == "claude":
            with eph.lock(tmp_path):
                ticket = eph.ticket_for(eph.Request(job="task", item="other", repo="o/n"),
                                        harness="claude", priority=1, requester="boss", now=NOW)
                eph.enqueue(tmp_path, ticket)
        return True

    out, _ = fill(tmp_path, [row("top")], pol=policy(max_agents=1), admits=admits)
    assert out.queued == []
    assert [t["item"] for t in eph.tickets(tmp_path)] == ["other"]


def test_recruitment_adapter_supplies_tracker_directive_evidence(tmp_path, monkeypatch):
    from shantytown import feed_check, sd
    from shantytown import br

    tracker = object.__new__(sd.SdTracker)
    tracker._directive_index = {"linked": {"om-test"}}
    monkeypatch.setattr(feed_check, "_br_tracker", lambda root, reg: tracker)
    monkeypatch.setattr(br, "ready", lambda tracker: [row("ordinary", lane="now"),
                                                    row("linked", lane="later")])
    adapter = feed_check.TrackerAdapter(tmp_path, None)
    marked = adapter.recruitment_ready().exact()
    assert marked[1]["directive_links"] == ["om-test"]
    out, _ = fill(tmp_path, marked, pol=policy(max_agents=1))
    assert [(t["item"], t["recruit"]["tier"]) for t in out.queued] == [("linked", "directive")]


@pytest.mark.parametrize("actor,allowed", [("worker", False), ("boss", True), ("lead", True)])
def test_recruit_requires_a_job_manager(recruiting, monkeypatch, actor, allowed):
    root, _, _ = recruiting
    monkeypatch.setattr(cli, "_spawn_actor", lambda **kw: actor)
    monkeypatch.setattr(cli, "_spawn_inside", lambda *a, **kw: None)
    from shantytown.protocols import Agent
    from shantytown.files import FilesRegistry
    FilesRegistry(root / "crew").set(Agent(name=actor, role={"worker": "worker", "boss": "administrator",
                                                           "lead": "lead"}[actor]))
    assert _st(root, "--recruit") == (cli.OK if allowed else cli.REFUSED)
    assert bool(eph.tickets(root)) is allowed


def test_recruitment_adapter_refuses_a_partial_ready_snapshot(tmp_path, monkeypatch):
    from shantytown import feed_check
    from shantytown.protocols import Answer

    adapter = object.__new__(feed_check.TrackerAdapter)
    adapter.tracker = None
    monkeypatch.setattr(adapter, "ready", lambda: Answer.capped([row("top")], how="partial ready",
                                                               caveat="truncated"))
    out = recruit.fill(tmp_path, policy(), read_ready=lambda: adapter.recruitment_ready().exact(),
                       admits=lambda h: True, pr_heads=lambda repo: [], now=NOW)
    assert out.queued == [] and "UNKNOWN ready read (partial)" in out.line()


# --- aegis-dj67: O(n) cooling, finished work, the spawn-queue feed ---------------

def finished(name, item, verdict, ended, job="task"):
    return {"name": name, "job": job, "item": item, "state": eph.DONE, "harness": "claude",
            "ended_at": ended, "result": {"verdict": verdict}}


@pytest.mark.parametrize("updated, expected", [
    (None, []), ("invalid", []), ("2027-01-15T08:00:00Z", ["b"]),
])
def test_cleared_retry_requires_cooldown_and_later_item_update(tmp_path, updated, expected):
    recent = NOW - 60
    earlier = NOW - recruit.BACKOFF_S - 60.125
    eph.write(tmp_path, finished("eph-task-aaaaaa", "a", "blocked", recent))
    eph.write(tmp_path, finished("eph-task-bbbbbb", "b", "blocked", earlier))
    assert recruit.cooling(tmp_path, NOW) == {"a"}
    fill(tmp_path, [
        row("a", updated_at=updated, labels=["repo:o/n", f"retry-after:eph-task-aaaaaa:{recent}"]),
        row("b", updated_at=updated, labels=["repo:o/n", f"retry-after:eph-task-bbbbbb:{earlier}"]),
    ])
    assert [t["item"] for t in eph.tickets(tmp_path)] == expected


def test_prelabelled_task_needs_report_specific_clearance_after_typo_edit(tmp_path):
    name = "eph-task-bbbbbb"
    running = row("a", labels=["repo:o/n", f"retry-after:{name}"], revision=2)
    ended = NOW - 7 * 3600
    eph.write(tmp_path, finished(name, "a", "blocked", ended))
    edited = dict(running, title="Corrected spelling", revision=3, updated_at="2027-01-15T08:00:00Z")
    snapshot = recruit.snapshot(tmp_path, [edited], pr_heads=lambda repo: [], now=NOW)
    event = {"item": "a", "revision": 3}
    assert recruit.ready_work_check(event, [edited], snapshot, set()) == (
        "pending", "blocked-reported")
    cleared = dict(edited, labels=["repo:o/n", f"retry-after:{name}:{ended}"], revision=4)
    assert recruit.ready_work_check(dict(event, revision=4), [cleared], snapshot, set()) is None


@pytest.mark.parametrize("extra", [
    [], ["retry-after:eph-task-bbbbbb"], [f"retry-after:eph-task-aaaaaa:{NOW - 9 * 3600}"],
    [f"retry-after:eph-task-bbbbbb:{NOW - 9 * 3600}"],
])
def test_title_edit_or_stale_clearance_cannot_retry_latest_block(tmp_path, extra):
    eph.write(tmp_path, finished("eph-task-aaaaaa", "a", "blocked", NOW - 9 * 3600))
    eph.write(tmp_path, finished("eph-task-bbbbbb", "a", "blocked", NOW - 7 * 3600))
    edited = row("a", title="Corrected spelling", updated_at="2027-01-15T08:00:00Z",
                 revision=3, labels=["repo:o/n", *extra])
    out, _ = fill(tmp_path, [edited, row("b", priority=3)], pol=policy(max_agents=1))
    assert out.skipped == {"blocked-reported": 1}
    assert [t["item"] for t in eph.tickets(tmp_path)] == ["b"]


def test_a_refused_or_failed_launch_backs_off_for_six_hours(tmp_path):
    assert recruit.BACKOFF_S >= 6 * 3600
    eph.write(tmp_path, {**finished("eph-task-aaaaaa", "a", "failed", NOW - 60),
                         "result": {"verdict": "failed", "summary": "launch refused (account admission busy)"}})
    eph.write(tmp_path, finished("eph-task-bbbbbb", "b", "failed", NOW - 5 * 3600))
    eph.write(tmp_path, finished("eph-task-cccccc", "c", "failed", NOW - recruit.BACKOFF_S - 60))
    eph.write(tmp_path, finished("eph-task-dddddd", "d", "blocked", NOW - 3 * 3600))
    assert recruit.cooling(tmp_path, NOW) == {"a", "b", "d"}
    fill(tmp_path, [row("a"), row("b"), row("c"), row("d")], pol=policy(max_agents=4))
    assert [t["item"] for t in eph.tickets(tmp_path)] == ["c"]


def test_an_item_whose_last_job_reported_done_is_not_recruited_again(tmp_path):
    # aegis-boa4: DONE, PR merged, item still open; the pool relaunched it 1 h later.
    eph.write(tmp_path, finished("eph-task-aaaaaa", "a", "done", NOW - 3600))
    eph.write(tmp_path, finished("eph-task-bbbbbb", "b", "merged", NOW - 3600))
    out, _ = fill(tmp_path, [row("a"), row("b"), row("c")], pol=policy(max_agents=3))
    assert [t["item"] for t in eph.tickets(tmp_path)] == ["c"]
    assert out.skipped.get("done-reported") == 2


def test_a_later_failed_report_supersedes_an_older_done_one(tmp_path):
    eph.write(tmp_path, finished("eph-task-aaaaaa", "a", "done", NOW - 9 * 3600))
    eph.write(tmp_path, finished("eph-task-bbbbbb", "a", "failed", NOW - 8 * 3600))
    assert recruit.done_reported(eph.records(tmp_path)) == set()
    # A review job's verdict is not the item's work.
    eph.write(tmp_path, finished("eph-review-cccccc", "b", "done", NOW - 60, job="review"))
    assert recruit.done_reported(eph.records(tmp_path)) == set()


@pytest.mark.parametrize("status", ["closed", "done", "tombstone"])
def test_a_closed_item_is_never_recruited(status):
    assert recruit.skip_reason(row("a", status=status), state()) == "closed"


def test_fill_reads_the_ledger_a_bounded_number_of_times_and_never_scans_under_the_lock(
        tmp_path, monkeypatch):
    # 12-12 incident: cooling() re-read every record per record (O(n^2)) inside
    # eph.lock and held it 23+ min over 3657 records.
    import time as _time
    n = 4000
    # Seed the ledger directly: eph.write fsyncs the file and its directory per
    # record, and 4000 of those took 167 s on a slow disk, past the suite's
    # 120 s timeout, which killed the xdist worker. Seeding is not under test.
    ledger = eph.ledger_dir(tmp_path)
    ledger.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        rec = finished(f"eph-task-{i:06x}", f"old-{i % 900}",
                       ("blocked", "done", "failed")[i % 3], NOW - 3 * 3600 - i)
        (ledger / f"{rec['name']}.json").write_text(json.dumps(rec))
    assert len(eph.records(tmp_path)) == n
    import contextlib
    calls = {"records": 0, "under_lock": 0, "cooling_under_lock": 0}
    depth = [0]
    real, real_lock, real_cooling = eph.records, eph.lock, recruit.cooling

    def counted(root, **kw):
        calls["records"] += 1
        calls["under_lock"] += bool(depth[0])
        return real(root, **kw)

    @contextlib.contextmanager
    def watched(root):
        with real_lock(root):
            depth[0] += 1
            try:
                yield
            finally:
                depth[0] -= 1

    def cooling_spy(*a, **kw):
        calls["cooling_under_lock"] += bool(depth[0])
        return real_cooling(*a, **kw)
    monkeypatch.setattr(eph, "records", counted)
    monkeypatch.setattr(eph, "lock", watched)
    monkeypatch.setattr(recruit, "cooling", cooling_spy)
    t0 = _time.monotonic()
    out, _ = fill(tmp_path, [row(f"new-{k}") for k in range(30)], pol=policy(max_agents=4))
    elapsed = _time.monotonic() - t0
    assert len(out.queued) == 4
    # 0.5 s measured standalone, 2.9 s once under the full suite's load. The scan
    # counts below are the exact guard; the clock only catches a gross regression
    # (the O(n^2) code ran past 2 minutes here).
    assert elapsed < 10.0, f"fill took {elapsed:.2f}s over {n} records"
    # An early count and one snapshot outside the lock, one recount under it.
    assert calls["records"] <= 3
    assert calls["under_lock"] <= 1 and calls["cooling_under_lock"] == 0


def test_a_pool_launch_sends_no_stop_event(recruiting):
    root, _panes, launched = recruiting
    assert _st(root, "--drain") == cli.OK
    assert len(launched) == 2
    events_dir = root / "events"
    sent = [p.read_text() for p in events_dir.rglob("*.json")] if events_dir.exists() else []
    assert not any("spawn-queue" in body for body in sent)


def test_a_busy_admission_refusal_names_its_cause_for_the_ledger(tmp_path, monkeypatch, capsys):
    # AdmissionUnavailable used to print only, so the job ended
    # "launch refused (see the spawner's stderr)" with no recorded cause.
    import contextlib
    from shantytown import cli, fleet_governor as fg

    @contextlib.contextmanager
    def busy(a, lock):
        raise fg.AdmissionUnavailable("account admission busy; retry after the current launch")
        yield  # pragma: no cover

    monkeypatch.setattr(cli, "_launch_admission_lock", lambda a, card, cfg: None)
    monkeypatch.setattr(cli, "_held_admission", busy)
    a = SimpleNamespace(root=str(tmp_path))
    card = SimpleNamespace(name="eph-task-aaaaaa")
    assert cli._launch_locked(a, card, None, None, dry_run=True) == cli.REFUSED
    assert "account admission busy" in a._startup_failure
    assert "refused: account admission busy" in capsys.readouterr().err


def test_the_drain_stops_at_the_first_busy_admission_refusal(tmp_path, monkeypatch):
    # Back-to-back launches each hit the busy admission lock and
    # each refusal ended a job. The drain must stop at the first one, recruit included.
    from shantytown import cli
    for item in ("it-1", "it-2", "it-3"):
        req = eph.Request(job="task", item=item, repo="o/n", harness="claude")
        eph.enqueue(tmp_path, eph.ticket_for(req, harness="claude", priority=2,
                                             requester="pool", now=NOW))
    calls, recruits = [], []

    def busy_spawn(ns):
        calls.append(ns._ticket["item"])
        ns._admission_busy = True
        return cli.REFUSED

    monkeypatch.setattr(cli, "_cmd_spawn", busy_spawn)
    monkeypatch.setattr(cli, "_spawn_recruit", lambda *a, **k: recruits.append(1))
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")
    monkeypatch.setattr(cli, "_spawn_floor_reap", lambda a, policy, reading: False)
    monkeypatch.setattr(cli, "_spawn_queue_notice", lambda a, t, msg: None)
    monkeypatch.delenv("SHANTY_AGENT", raising=False)
    a = SimpleNamespace(root=tmp_path, dry_run=False, registry=None, repo=None)
    assert cli._spawn_drain(a, policy(max_agents=4)) == cli.REFUSED
    assert len(calls) == 1 and recruits == []
    # The refused ticket did not stay claimed: it is dropped with its reason.
    left = {t["item"]: t for t in eph.tickets(tmp_path)}
    assert calls[0] not in left and len(left) == 2


def test_priority_ceiling_only_limits_auto_recruitment(store):
    from shantytown import config
    root, _, launched = store
    path = root / "shantytown.toml"
    assert config.load(root).ephemeral.recruit_max_priority is None
    path.write_text(path.read_text().replace("recruit = false", "recruit = true")
                    + "[ephemeral.pool]\nrecruit_max_priority = 0\n")
    policy = config.load(root).ephemeral
    assert _st(root, "--ephemeral", "--job", "task", "--repo", "o/n",
               "--item", "explicit", "--priority", "1") == cli.OK
    assert len(launched) == 1
    rows = [row(f"work-{p}", priority=p) for p in range(5)]
    from dataclasses import replace
    fill(root, rows, pol=replace(policy, max_agents=6))
    assert [t["item"] for t in eph.tickets(root)] == ["work-0"]


@pytest.mark.parametrize("value", ["true", "-1", "5", '"0"'])
def test_invalid_recruit_priority_ceiling(tmp_path, value):
    from shantytown import config
    (tmp_path / "shantytown.toml").write_text(
        f"[ephemeral.pool]\nrecruit_max_priority = {value}\n")
    with pytest.raises(config.ConfigError, match="recruit_max_priority"):
        config.load(tmp_path)


def test_review_reserve_applies_to_ranked_and_event_recruits(tmp_path):
    from shantytown import config
    (tmp_path / "shantytown.toml").write_text(
        "[ephemeral]\nmax_agents = 2\n[ephemeral.pool]\nreserve = 1\n")
    pol = config.load(tmp_path).ephemeral
    out, _ = fill(tmp_path, [row("a"), row("b")], pol=pol)
    assert len(out.queued) == 1
    assert pol.max_agents == 2
    assert recruit.enqueue_ready_work(
        tmp_path, pol, {"item": "c", "event_id": "event", "revision": 1},
        row("c"), admits=lambda h: True) == (None, "pool full")
    assert recruit.target(policy(recruit_reserve=3)) == 0


@pytest.mark.parametrize("value", ["true", "-1", "1.5"])
def test_invalid_review_reserve(tmp_path, value):
    from shantytown import config
    (tmp_path / "shantytown.toml").write_text(f"[ephemeral.pool]\nreserve = {value}\n")
    with pytest.raises(config.ConfigError, match="ephemeral.pool.reserve"):
        config.load(tmp_path)


def test_pool_metrics_separate_live_jobs_from_queued_and_unknown(tmp_path):
    (tmp_path / "shantytown.toml").write_text(
        "[ephemeral]\nmax_agents = 5\n[ephemeral.pool]\nreserve = 1\n")
    eph.set_pool(tmp_path, actor=None, now=NOW, size=4)
    eph.write(tmp_path, {"name": "eph-task-abcdef", "state": eph.LIVE, "item": "running"})
    assert "ready_candidates" not in recruit.metrics(tmp_path)
    fill(tmp_path, [row("held", labels=["hold"]), row("a")])
    body = recruit.metrics(tmp_path)
    assert "st_eph_pool_live 1\n" in body
    assert "st_eph_pool_target 3\n" in body
    assert "st_eph_pool_ready_candidates 1\n" in body
    assert 'st_eph_pool_skipped{reason="held"} 1' in body
    fill(tmp_path, [], pol=policy(max_agents=4))
    assert "st_eph_pool_ready_candidates 0\n" in recruit.metrics(tmp_path)
    fill(tmp_path, ValueError(), pol=policy(max_agents=4))
    body = recruit.metrics(tmp_path)
    assert "ready_candidates" not in body
    assert 'st_eph_pool_recruit_total{outcome="queued"} 1' in body
    assert 'st_eph_pool_recruit_total{outcome="unknown"} 1' in body


def test_corrupt_observation_does_not_block_recruitment_or_live_metrics(tmp_path):
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\nmax_agents = 2\n")
    eph.ledger_dir(tmp_path).mkdir()
    (eph.ledger_dir(tmp_path) / "recruit.json").write_text("{")
    out, _ = fill(tmp_path, [row("a")])
    assert len(out.queued) == 1
    body = recruit.metrics(tmp_path)
    assert "st_eph_pool_live 0" in body
    assert "UNKNOWN" in body and "ready_candidates" not in body


@pytest.mark.parametrize("outcome", ["full", "held"])
def test_no_read_attempt_keeps_original_ready_sample(tmp_path, outcome):
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\nmax_agents = 8\nrecruit = true\n")
    for suffix in "abcde":
        eph.write(tmp_path, {"name": "eph-task-" + suffix * 6, "state": eph.LIVE, "item": suffix})
    pol = policy(max_agents=8)
    rows = [row(f"ready-{i}") for i in range(10)] + [row("held", labels=["hold"])]
    out, _ = fill(tmp_path, rows, pol=pol, admits=lambda h: outcome == "full")
    assert len(out.queued) == (3 if outcome == "full" else 0)

    _, reads = fill(tmp_path, [], pol=pol, now=NOW + 1800, disk_hold=lambda: "below floor")
    assert not reads
    body = recruit.metrics(tmp_path)
    assert f'st_eph_pool_recruit_total{{outcome="{outcome}"}} 1' in body
    assert "st_eph_pool_live 5\n" in body
    assert "st_eph_pool_ready_candidates 10\n" in body
    assert f"st_eph_pool_ready_timestamp_seconds {NOW}\n" in body
    assert 'st_eph_pool_skipped{reason="held"} 1' in body


# --- forge resolution ------------------------------------------------------------
#
# The forge_by_repo mapping is optional: the launch resolves an unmapped repo's
# forge from its checkout origin. The recruit read every unmapped repo's PRs
# from GitHub instead, so a self-hosted repo answered 404 and all its ready work
# sat as pr-unknown while the pool reported nothing to recruit.

def test_an_unmapped_self_hosted_repo_is_read_and_recruited_on_its_own_forge(tmp_path):
    asked = []

    def heads(repo):
        asked.append(repo)
        return []
    out, _ = fill(tmp_path, [row("a", labels=["repo:o/m"]), row("b")], heads=heads,
                  forge_token=True, forge_of=lambda repo: "forgejo" if repo == "o/m" else "github")
    by_item = {t["item"]: t for t in eph.tickets(tmp_path)}
    assert sorted(by_item) == ["a", "b"] and sorted(asked) == ["o/m", "o/n"]
    assert by_item["a"]["forge"] == FORGEJO and by_item["b"]["forge"] == GITHUB
    assert out.skipped == {}


@pytest.mark.parametrize("answer", [None, "gitlab", RuntimeError("probe failed")])
def test_an_unresolved_forge_is_unknown_and_its_pr_list_is_not_guessed(tmp_path, answer):
    asked = []

    def forge_of(repo):
        if repo != "o/m":
            return "github"
        if isinstance(answer, Exception):
            raise answer
        return answer

    def heads(repo):
        asked.append(repo)
        return []
    out, _ = fill(tmp_path, [row("a", labels=["repo:o/m"]), row("b")], heads=heads,
                  forge_of=forge_of)
    assert [t["item"] for t in eph.tickets(tmp_path)] == ["b"]
    assert asked == ["o/n"] and out.skipped == {"pr-unknown": 1}


def test_a_resolved_self_hosted_repo_still_needs_a_forge_token(tmp_path):
    out, _ = fill(tmp_path, [row("a", labels=["repo:o/m"])], forge_of=lambda repo: "forgejo")
    assert eph.tickets(tmp_path) == [] and out.skipped == {"forge-token": 1}


def test_the_recruit_resolves_forges_as_the_launch_does(monkeypatch):
    resolved, reads = [], []

    def request_forge(req, policy=None, *, cfg=None):
        resolved.append(req.repo)
        if req.repo == "o/bad":
            raise eph.Refused("forge checkout repository mismatch")
        return "forgejo" if req.repo == "o/self" else "github"
    monkeypatch.setattr(cli, "_request_forge", request_forge)
    monkeypatch.setattr(cli, "_spawn_api", lambda rec, cfg: lambda path: reads.append(
        (rec["forge"], path)) or [{"head": {"ref": "wt/x"}}])
    forge_of, pr_heads = cli._recruit_forge_reader(policy(), None)
    assert pr_heads("o/self") == ["wt/x"] and pr_heads("o/gh") == ["wt/x"]
    assert pr_heads("o/bad") is None and forge_of("o/bad") is None
    assert [forge for forge, _ in reads] == ["forgejo", "github"]
    # One resolution per repo per fill: the probe can be a remote read.
    assert sorted(resolved) == ["o/bad", "o/gh", "o/self"]


def test_the_job_forge_credential_counts_as_a_forge_token(monkeypatch):
    for name in ("SHANTY_FORGE_TOKEN", "SHANTY_FORGE_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)

    class Cfg:
        credentials = [{"name": "SHANTY_FORGE_TOKEN_FILE", "deliver": "file", "to": ["crew", "jobs"]}]
    assert cli._recruit_forge_token(policy(), Cfg()) is True
    Cfg.credentials = []
    assert cli._recruit_forge_token(policy(), Cfg()) is False


def priority_lanes(monkeypatch, floors):
    from shantytown import governor
    from shantytown.protocols import WorkItem

    def lane(cfg, governors, card, root):
        tier = governor.Tier(50, min_priority=floors[card.harness])
        return card.harness, None, governor.Verdict(governor.Reading(source="test"), pct=60, tier=tier, engaged=(tier,))

    def context(a, item):
        a._spawn_item_snapshot = WorkItem(item, priority=1)
        return ""

    monkeypatch.setattr(cli, "_spawn_item_context", context)
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")
    monkeypatch.setattr(cli, "_account_launch_refusal", lambda a, card: "")
    monkeypatch.setattr(cli, "_governors", lambda a: (cli.config.load(a.root), {"base": object()}))
    monkeypatch.setattr(cli, "_governor_for", lane)
    monkeypatch.setattr(cli, "_fleet_balance", lambda a, harnesses=None: gb.Balance(gb.PREFER, "codex"))
    monkeypatch.setattr(eph, "kick_drain", lambda *args, **kwargs: None)


@pytest.mark.parametrize("pin,other,expected", [(False, 1, ["claude"]), (True, 1, []), (False, 0, [])])
def test_drain_rechecks_priority_before_reservation(store, monkeypatch, pin, other, expected):
    root, _, launched = store
    floors = {"codex": 1, "claude": 1}
    priority_lanes(monkeypatch, floors)
    args = ["--ephemeral", "--job", "task", "--repo", "o/n", "--item"]
    assert _st(root, *args, "it-1", "--harness", "claude") == cli.OK
    assert _st(root, *args, "it-2", *(["--harness", "codex"] if pin else [])) == cli.OK
    ticket, = eph.tickets(root)
    assert ticket["harness"] == "codex"
    assert _st(root, "--stop", launched[0].name) == cli.OK
    floors.update(codex=0, claude=other)
    assert _st(root, "--drain") == cli.OK
    assert _st(root, "--drain") == cli.OK
    assert [card.harness for card in launched[1:]] == expected
    if not expected:
        # A floor can change between passes. The original ticket must still be runnable.
        held, = eph.tickets(root)
        assert held["id"] == ticket["id"]
        assert held["enqueued_at"] == ticket["enqueued_at"]
        assert held["priority"] == 1
        assert "Dispatch it when usage falls" in held["held"]
        monkeypatch.setattr(cli.time, "time", lambda: held["not_before"] + 1)
        floors["codex"] = 1
        assert _st(root, "--drain") == cli.OK
        assert [card.harness for card in launched[1:]] == ["codex"]
    assert not eph.tickets(root)


def test_recruit_checks_each_priority(store, monkeypatch):
    root, _, _ = store
    priority_lanes(monkeypatch, {"codex": 0, "claude": 1})
    admits = cli._spawn_admits(SimpleNamespace(root=root), cli.config.load(root), "boss")
    result, _ = fill(root, [row("low", priority=2, lane="now"), row("high", priority=1),
                            row("top", priority=0)], admits=admits,
                     balance=gb.Balance(gb.PREFER, "codex"))
    assert [(t["item"], t["harness"]) for t in result.queued] == [
        ("top", "codex"), ("high", "claude")]


def test_drain_keeps_same_ticket_when_alternative_account_is_busy(store, monkeypatch):
    from shantytown.fleet_governor import CapacityWait
    root, _, launched = store
    priority_lanes(monkeypatch, {"codex": 0, "claude": 1})
    monkeypatch.setattr(cli, "_account_launch_refusal",
                        lambda a, card: CapacityWait("busy") if card.harness == "claude" else "")
    ticket = eph.ticket_for(eph.Request("task", "it-1", repo="o/n"), harness="codex",
                            priority=1, requester="pool", now=recruit.time.time())
    ticket["auto_harness"] = True
    eph.enqueue(root, ticket)
    assert _st(root, "--drain") == cli.OK
    assert not launched and not eph.live(root)
    # The refused launch never started an agent, so it leaves no clock running.
    held, = eph.tickets(root)
    wait = held.pop("account_wait")
    assert (wait["harness"], wait["why"]) == ("claude", "busy")
    assert ticket["enqueued_at"] <= held["item_priority_at"] <= recruit.time.time()
    assert held == dict(ticket, recoveries=0, item_priority=1,
                        item_priority_at=held["item_priority_at"])
    monkeypatch.setattr(cli, "_account_launch_refusal", lambda a, card: "")
    assert _st(root, "--drain") == cli.OK
    assert [card.harness for card in launched] == ["claude"]
    rec, = eph.live(root)
    assert rec["deadline"] > rec["spawned_at"] + 60
    assert not eph.tickets(root)


def test_busy_eligible_harness_does_not_block_next_priority(store, monkeypatch):
    from shantytown.protocols import WorkItem
    root, _, launched = store
    config = root / "shantytown.toml"
    config.write_text(config.read_text().replace("max_agents = 1", "max_agents = 2")
                      + "max_agents_by_harness = { claude = 1 }\n")
    priority_lanes(monkeypatch, {"codex": 0, "claude": 1})

    def context(a, item):
        a._spawn_item_snapshot = WorkItem(item, priority=0 if item == "next" else 1)
        return ""

    monkeypatch.setattr(cli, "_spawn_item_context", context)
    assert _st(root, "--ephemeral", "--job", "task", "--repo", "o/n",
               "--item", "busy", "--harness", "claude") == cli.OK
    for item in ("first", "next"):
        ticket = eph.ticket_for(eph.Request("task", item, repo="o/n"), harness="claude",
                                priority=1, requester="pool", now=recruit.time.time())
        eph.enqueue(root, dict(ticket, auto_harness=True))
    assert _st(root, "--drain") == cli.OK
    assert [t["item"] for t in eph.tickets(root)] == ["first"]
    assert [card.harness for card in launched] == ["claude", "codex"]


def test_drain_preview_counts_the_alternate_slot_once():
    tickets = [dict(id=i, job="task", harness="codex", state=eph.QUEUED,
                    auto_harness=True) for i in ("a", "b")]
    plan = eph.drain_plan(tickets, [dict(harness="codex")], cap=3,
                          harness_caps={"codex": 1, "claude": 1}, shares={})
    assert plan == [dict(tickets[0], harness="claude")]
    assert tickets[0]["harness"] == "codex"


def test_ready_event_uses_normalized_priority(store, monkeypatch):
    root, _, _ = store
    priority_lanes(monkeypatch, {"codex": 0, "claude": 1})
    admits = cli._spawn_admits(SimpleNamespace(root=root), cli.config.load(root), "boss")
    event = dict(item="ready", event_id="ready", revision="v1")
    ticket, why = recruit.enqueue_ready_work(root, policy(), event, row("ready", priority="P1"),
                                             admits=admits, balance=gb.Balance(gb.PREFER, "codex"))
    assert ticket and ticket["harness"] == "claude" and ticket["auto_harness"], why


def test_grouped_ready_requires_complete_list(monkeypatch):
    from shantytown.sd import SdTracker
    tracker = SdTracker(repo=".", store="fixture.db", prefix="it")
    monkeypatch.setattr(tracker, "directive_rows", lambda rows: rows)
    calls = []

    def read(*args):
        calls.append(args)
        return subprocess.CompletedProcess(args, status, body, "")

    monkeypatch.setattr(tracker, "_bd", read)
    status, body = 0, json.dumps([row("it-a")])
    assert recruit.grouped_ready(tracker) == [row("it-a")]
    assert calls == [("ready", "--hauls", "--json", "--limit", "0")]
    for status, body in [(9, "[]"), (0, ""), (0, '{"issues":[]}'), (0, "[null]"),
                         (0, '[{"id":"it-a","issue_type":"haul"}]')]:
        with pytest.raises((RuntimeError, ValueError)):
            recruit.grouped_ready(tracker)


def test_recruit_skips_deferred_even_after_deadline(tmp_path):
    fill(tmp_path, [row("waiting", status="deferred", defer_until="2020-01-02T00:00:00Z")])
    assert not eph.tickets(tmp_path)


def test_recruit_drain_fills_other_lane_without_duplicating_held_work(recruiting, monkeypatch):
    import time
    from shantytown import queue_priority, queue_startup

    root, _, launched = recruiting
    monkeypatch.setattr(queue_priority, "refresh", lambda *args: False)
    for item in ("it-1", "it-older"):
        req = eph.Request(job="task", item=item, repo="o/n", harness="codex")
        eph.enqueue(root, eph.ticket_for(req, harness="codex", priority=1, requester="boss",
                                        now=time.time() - 60))
        queue_startup.record(root, "codex", queued=True, delivered=False,
                             failure="no composer on screen; nothing typed")
    pending = eph.tickets(root)
    assert _st(root, "--drain") == cli.OK
    assert [(r["item"], r["harness"]) for r in eph.live(root)] == [("it-2", "claude")]
    assert len(launched) == 1
    assert eph.tickets(root) == pending
    monkeypatch.setattr(eph, "kick_drain", lambda *args, **kwargs: None)
    assert _st(root, "--ephemeral", "--job", "task", "--repo", "o/n",
               "--harness", "codex", "--item", "it-recovery") == cli.OK
    assert queue_startup.held(root) == set()
    assert eph.tickets(root) == pending
    assert len(launched) == 2


def test_startup_hold_keeps_ordinary_and_p0_room_on_other_lane(tmp_path):
    from shantytown import queue_startup

    pol = policy(max_agents=4, priority_slots=1, max_agents_by_harness={"claude": 3, "codex": 4})
    fill(tmp_path, [row("held-1", priority=1), row("held-2", priority=1), row("held-3", priority=0)],
         pol=pol, admits=lambda h: h == "codex")
    pending = eph.tickets(tmp_path)
    assert {t["harness"] for t in pending} == {"codex"}
    assert recruit.slot_room(tmp_path, pol) == (1, 1)
    for _ in range(2):
        queue_startup.record(tmp_path, "codex", queued=True, delivered=False,
                             failure="no composer on screen; nothing typed")
    assert recruit.slot_room(tmp_path, pol) == (4, 3)
    status = recruit.status_lines(tmp_path, pol, eph.pool_state(tmp_path), [], pending, NOW)
    assert "4 recruitable slot(s) (3 ordinary, 1 P0-only)" in status[0]
    # Even a P0 cannot use the held lane, and held items are never queued twice.
    rows = [row("held-3", priority=0), row("urgent", priority=0)]
    assert not fill(tmp_path, rows, pol=pol, admits=lambda h: h == "codex")[0].queued
    out, _ = fill(tmp_path, [*rows, *(row(f"new-{i}", priority=1) for i in range(4))], pol=pol)
    assert [(t["item"], t["harness"]) for t in out.queued] == [
        ("urgent", "claude"), ("new-0", "claude"), ("new-1", "claude")]
    assert [t for t in eph.tickets(tmp_path) if t["harness"] == "codex"] == pending


def test_startup_hold_during_probe_blocks_selection_but_counts_claim(tmp_path):
    from shantytown import queue_startup

    def admits(harness):
        if harness == "codex":
            for _ in range(2):
                queue_startup.record(tmp_path, harness, queued=True, delivered=False,
                                     failure="no composer on screen; nothing typed")
        return True

    pol = policy(harness_by_job={"task": "codex"})
    out, _ = fill(tmp_path, [row("a")], pol=pol, admits=admits)
    assert [t["harness"] for t in out.queued] == ["claude"]
    event = {"item": "b", "event_id": "event", "revision": 1}
    ticket, why = recruit.enqueue_ready_work(tmp_path, pol, event, row("b"), admits=lambda h: True)
    assert not why and ticket["harness"] == "claude"
    claim = dict(ticket, state=eph.CLAIMED, harness="codex")
    assert recruit.free_slots(tmp_path, pol, [], [claim]) == 1
    assert recruit.free_slots(tmp_path, pol, [claim], []) == 1
    queue_startup.record(tmp_path, "codex", queued=False, delivered=True, failure="")
    assert recruit.harness_room(tmp_path, pol, "codex") > 0


@pytest.mark.parametrize("value", ['""', '"  "', '" sprint"', 'false', '1', '["sprint"]'])
def test_invalid_required_ready_label(tmp_path, value):
    from shantytown import config
    (tmp_path / "shantytown.toml").write_text(
        f"[ephemeral.pool]\nrequire_ready_label = {value}\n")
    with pytest.raises(config.ConfigError, match="require_ready_label"):
        config.load(tmp_path)


def sprint_task(item, **overrides):
    return row(item, **{"labels": ["repo:o/n", "sprint"], "priority": 0,
                        "issue_type": "task", **overrides})


def test_labelled_refill_filters_before_pick_limit(tmp_path):
    from shantytown import config
    (tmp_path / "shantytown.toml").write_text(
        '[ephemeral.pool]\nrequire_ready_label = "sprint"\nrecruit_max_priority = 0\n')
    pol = config.load(tmp_path).ephemeral
    assert not pol.recruit
    rows = [sprint_task(f"epic-{i}", issue_type="epic") for i in range(recruit.PICK_LIMIT)]
    rows += [row("missing", labels=["repo:o/n", "sprint"], priority=0),
             sprint_task("haul", issue_type="haul"), sprint_task("group", bound_members=[]),
             sprint_task("human", labels=["repo:o/n", "Sprint", "sprint-next"]),
             sprint_task("lower", priority=1), sprint_task("owned", assignee="someone"),
             sprint_task("work")]
    from dataclasses import replace
    fill(tmp_path, rows, pol=replace(pol, recruit=True, max_agents=4))
    assert [t["item"] for t in eph.tickets(tmp_path)] == ["work"]


def test_labelled_refill_on_slot_release_skips_every_previous_attempt(tmp_path):
    from shantytown import ephemeral_archive
    pol = policy(max_agents=1, require_ready_label="sprint")
    rows = [sprint_task(item) for item in ("a", "b", "c")]
    failed = finished("eph-task-aaaaaa", "a", "failed", NOW - 86400)
    eph.write(tmp_path, failed)
    ephemeral_archive.move(tmp_path, failed)
    probe = dict(finished("eph-task-bbbbbb", "b", "done", NOW), read_only=True)
    eph.write(tmp_path, dict(probe, state=eph.LIVE))
    assert fill(tmp_path, rows, pol=pol)[1] == []
    eph.write(tmp_path, probe)
    fill(tmp_path, rows, pol=pol, admits=lambda h: False)
    assert not eph.tickets(tmp_path)
    out, _ = fill(tmp_path, rows, pol=pol)
    assert out.skipped["attempted"] == 2
    assert [t["item"] for t in eph.tickets(tmp_path)] == ["c"]
    fill(tmp_path, rows, pol=policy(max_agents=3, require_ready_label="sprint"))
    assert [t["item"] for t in eph.tickets(tmp_path)] == ["c"]
    fill(tmp_path, rows, pol=policy(max_agents=3))
    assert sorted(t["item"] for t in eph.tickets(tmp_path)) == ["a", "b", "c"]


@pytest.mark.parametrize("archive", [False, True])
def test_labelled_refill_rechecks_late_attempt(tmp_path, archive):
    from shantytown import ephemeral_archive

    def heads(repo):
        with eph.lock(tmp_path):
            probe = dict(finished("eph-task-aaaaaa", "a", "done", NOW), read_only=True)
            eph.write(tmp_path, probe)
            if archive:
                ephemeral_archive.move(tmp_path, probe)
        return []

    fill(tmp_path, [sprint_task("a")], pol=policy(require_ready_label="sprint"), heads=heads)
    assert not eph.tickets(tmp_path)


def test_ranked_p0_room_after_ordinary_queue(tmp_path):
    pol = policy(max_agents=10, priority_slots=2, recruit_reserve=1)
    for suffix in "abcde":
        eph.write(tmp_path, dict(name="eph-task-" + suffix * 6, state=eph.LIVE,
                                 item=suffix, priority=1, harness="codex"))

    def only_codex(h):
        return h == "codex"

    fill(tmp_path, [row("one", priority=1), row("two", priority=1)], pol=pol, admits=only_codex)
    assert len(eph.tickets(tmp_path)) == 2
    out, reads = fill(tmp_path, [row("ordinary")], pol=pol)
    assert reads == [1] and not out.queued
    status = recruit.status_lines(tmp_path, pol, eph.pool_state(tmp_path), eph.live(tmp_path),
                                  eph.tickets(tmp_path), NOW)
    assert "2 recruitable slot(s)" in status[0] and "2 P0-only" in status[0]
    rows = [row("ordinary"), *(row(f"urgent-{i}", priority=0) for i in range(3))]
    out, _ = fill(tmp_path, rows, pol=pol, admits=only_codex)
    assert out.free == len(out.queued) == 2
    assert all(t["priority"] == 0 for t in out.queued)
    assert fill(tmp_path, rows, pol=pol)[1] == []


def test_ranked_parallel_releases_recount_p0_room(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    pol = policy(max_agents=2, priority_slots=1)
    fill(tmp_path, [row("ordinary")], pol=pol)
    ready = Barrier(2, timeout=5)

    def release(item):
        def heads(repo):
            ready.wait()
            return []

        return fill(tmp_path, [row(item, priority=0)], pol=pol, heads=heads)[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(release, ["first", "second"]))
    assert [out.free for out in results] == [1, 1]
    assert sum(len(out.queued) for out in results) == 1
    assert len(eph.tickets(tmp_path)) == 2


def test_ranked_p0_respects_harness_cap_and_governor(tmp_path):
    pol = policy(max_agents=5, priority_slots=1, max_agents_by_harness={"codex": 2})
    rows = [row("first", priority=0), row("second", priority=0), row("third", priority=0)]
    out, _ = fill(tmp_path, rows, pol=pol, admits=lambda h: h == "codex")
    assert [t["harness"] for t in out.queued] == ["codex", "codex"]


def test_ranked_dry_run_shows_p0_only_room(recruiting, capsys):
    root, _, _ = recruiting
    toml = root / "shantytown.toml"
    toml.write_text(toml.read_text().replace("max_agents = 2", "max_agents = 2\npriority_slots = 1"))
    fill(root, [row("ordinary")])
    assert _st(root, "--recruit", "--dry-run") == cli.OK
    assert "1 free slot(s) from ranked ready work (1 P0-only)" in capsys.readouterr().out
    assert len(eph.tickets(root)) == 1


def test_ranked_recounts_expired_hold_before_enqueue(tmp_path, monkeypatch):
    pol = policy(priority_slots=1)
    out, _ = fill(tmp_path, [row("ordinary"), row("held-job", priority=0)], pol=pol)
    held, = [t for t in out.queued if t["priority"] == 0]
    with eph.lock(tmp_path):
        eph.release(tmp_path, held["id"], held="busy", not_before=NOW + 1)
    monkeypatch.setattr(recruit.time, "time", lambda: NOW)

    def heads(repo):
        monkeypatch.setattr(recruit.time, "time", lambda: NOW + 1)
        return []

    out, _ = fill(tmp_path, [row("new", priority=0)], pol=pol, heads=heads, now=None)
    assert out.free == 1 and not out.queued


def ordinary_backlog(root, waiting):
    for suffix in "abcde":
        eph.write(root, dict(name="eph-task-" + suffix * 6, state=eph.LIVE,
                             item=suffix, priority=1, harness="codex"))
    with eph.lock(root):
        for i in range(waiting):
            req = eph.Request("task", f"waiting-{i}", repo="o/n")
            eph.enqueue(root, eph.ticket_for(req, harness="codex", priority=2,
                                             requester="test", now=NOW))


@pytest.mark.parametrize("waiting", [0, 1, 4])
def test_ordinary_backlog_cannot_take_p0_slots(tmp_path, waiting):
    pol = policy(max_agents=7, priority_slots=2, recruit_reserve=0)
    ordinary_backlog(tmp_path, waiting)
    assert recruit.slot_room(tmp_path, pol) == (2, 0)
    assert not fill(tmp_path, [row("ordinary")], pol=pol)[0].queued
    rows = [row(f"urgent-{i}", priority=0) for i in range(3)]
    out, _ = fill(tmp_path, rows, pol=pol, admits=lambda h: h == "codex")
    assert out.free == len(out.queued) == 2
    assert recruit.slot_room(tmp_path, pol) == (0, 0)
    assert len(eph.tickets(tmp_path)) == waiting + 2


def test_backlog_respects_queued_p0_review_reserve_and_unknown(tmp_path):
    pol = policy(max_agents=8, priority_slots=2, recruit_reserve=1)
    ordinary_backlog(tmp_path, 3)
    out, reads = fill(tmp_path, RuntimeError("private"), pol=pol)
    assert reads == [1] and out.free == 2 and not out.queued
    assert out.line() == "recruit: UNKNOWN ready read (unavailable); nothing recruited"
    assert len(fill(tmp_path, [row("first", priority=0)], pol=pol)[0].queued) == 1
    assert recruit.slot_room(tmp_path, pol) == (1, 0)
    rows = [row("second", priority=0), row("third", priority=0)]
    assert len(fill(tmp_path, rows, pol=pol)[0].queued) == 1
    assert recruit.slot_room(tmp_path, pol) == (0, 0)


def test_backlog_cannot_hide_harness_limit(tmp_path):
    pol = policy(max_agents=7, priority_slots=2, max_agents_by_harness={"codex": 6})
    ordinary_backlog(tmp_path, 3)
    rows = [row("first", priority=0), row("second", priority=0)]
    out, _ = fill(tmp_path, rows, pol=pol, admits=lambda h: h == "codex")
    assert out.free == 2 and len(out.queued) == 1
    assert not fill(tmp_path, rows, pol=pol, admits=lambda h: h == "codex")[0].queued


def test_claim_counts_even_after_ordinary_limit_drops(tmp_path):
    pol = policy(max_agents=7, priority_slots=2)
    ordinary_backlog(tmp_path, 2)
    waiting, claimed = eph.tickets(tmp_path)
    claimed["state"] = eph.CLAIMED
    assert recruit.slot_room(tmp_path, pol, queued=[waiting, claimed]) == (1, 0)


@pytest.mark.parametrize("change, required, labels, refused", [
    ({}, "sprint", ("Sprint",), True),
    ({}, "sprint", ("sprint",), False),
    ({}, None, (), False),
    ({"recruit": {"requester": "chaski", "source": recruit.READY_WORK_SOURCE}}, "sprint", (), False),
    ({"requester": "boss", "recruit": None}, "sprint", (), False),
])
def test_only_a_ranked_pick_is_refused_for_a_lost_label(change, required, labels, refused):
    ticket = {"item": "a", "requester": recruit.REQUESTER,
              "recruit": {"source": "drain", "tier": "now"}, **change}
    why = recruit.label_refusal(ticket, required, SimpleNamespace(labels=labels))
    assert bool(why) is refused
    assert recruit.label_refusal(ticket, required, None) == ""
