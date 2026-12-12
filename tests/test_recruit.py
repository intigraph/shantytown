"""The ephemeral pool recruits from ranked ready work (shantytown/recruit.py)."""
import json
import subprocess

import pytest

from shantytown import cli
from shantytown import ephemeral as eph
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
    ({"labels": ["repo:o/n", "parked"]}, {}, "parked"),
    ({"title": "later #parked"}, {}, "parked"),
    ({"labels": ["repo:o/n", "decision-needed"]}, {}, "decision-needed"),
    ({"assignee": "crew/owen"}, {}, "assigned"),
    ({}, {"claimed": frozenset({"x"})}, "claimed"),
    ({}, {"cooling": frozenset({"x"})}, "cooling"),
    ({"labels": []}, {}, "repo-unknown"),
    ({"labels": ["repo:o/n", "repo:o/m"]}, {}, "repo-unknown"),
    ({"labels": ["repo:not-a-slug"]}, {}, "repo-unknown"),
    ({}, {"repo_full": frozenset({"o/n"})}, "repo-full"),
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


def test_harness_claude_first_then_codex_only_for_p0_p1():
    refused = set()
    assert recruit.harness_for({"priority": 2}, lambda h: True, refused) == "claude"
    no_claude = lambda h: h != "claude"
    refused = set()
    assert recruit.harness_for({"priority": 1}, no_claude, refused) == "codex"
    assert recruit.harness_for({"priority": 2}, no_claude, refused) is None
    asked = []
    refused = set()
    for p in (0, 1):
        recruit.harness_for({"priority": p}, lambda h: asked.append(h) or False, refused)
    # A refusal ends the fill for that harness: each governor is asked once.
    assert asked == ["claude", "codex"]


# --- fill ------------------------------------------------------------------------

def policy(**changes):
    return Ephemeral(**{"max_agents": 2, "recruit": True, **changes})


def fill(root, rows, *, pol=None, admits=lambda h: True, heads=lambda repo: [], **kw):
    reads = []

    def read_ready():
        reads.append(1)
        if isinstance(rows, Exception):
            raise rows
        return rows
    out = recruit.fill(root, pol or policy(), read_ready=read_ready, admits=admits,
                       pr_heads=heads, now=NOW, log=lambda line: None, **kw)
    return out, reads


def test_fill_queues_ranked_work_into_free_slots_as_pool_tickets(tmp_path):
    out, reads = fill(tmp_path, [row("a", lane="later"), row("b", lane="next"), row("c")])
    assert reads == [1]
    ts = eph.tickets(tmp_path)
    assert sorted(t["item"] for t in ts) == ["b", "c"]
    assert {t["requester"] for t in ts} == {"pool"}
    assert {(t["job"], t["repo"], t["harness"]) for t in ts} == {("task", "o/n", "claude")}
    assert "2 of 2 free slot(s) filled" in out.line()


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


def test_disk_floor_holds_the_fill(tmp_path):
    out, reads = fill(tmp_path, [row("a")], disk_hold=lambda: "below floor")
    assert reads == [] and eph.tickets(tmp_path) == []


def test_governor_refusals_are_the_brake(tmp_path):
    out, _ = fill(tmp_path, [row("a", priority=2), row("b", priority=1)],
                  admits=lambda h: h == "codex")
    assert [(t["item"], t["harness"]) for t in eph.tickets(tmp_path)] == [("b", "codex")]
    eph.settle(tmp_path, eph.tickets(tmp_path)[0]["id"])
    out, _ = fill(tmp_path, [row("a", priority=0)], admits=lambda h: False)
    assert eph.tickets(tmp_path) == [] and "refused claude, codex" in out.line()


def test_a_harness_cap_moves_work_to_the_fallback_or_stops(tmp_path):
    pol = policy(max_agents_by_harness={"claude": 0})
    fill(tmp_path, [row("a", priority=2), row("b", priority=0)], pol=pol)
    assert [(t["item"], t["harness"]) for t in eph.tickets(tmp_path)] == [("b", "codex")]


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
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\nmax_agents = 2\n")
    assert eph.kick_drain(tmp_path) is False and started == []
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\nmax_agents = 2\nrecruit = true\n")
    assert eph.kick_drain(tmp_path) is True
    assert started and started[0][-1] == "--drain"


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
                    + "recruit = true\n")
    rows = [row("it-1", lane="next", priority=1), row("it-2", lane="later")]

    class Ready:
        def exact(self):
            return rows

    class Adapter:
        def ready(self):
            return Ready()
    from shantytown import feed_check
    monkeypatch.setattr(feed_check, "backend_adapter", lambda root, reg, cwd=None: Adapter())
    monkeypatch.setattr(cli, "_spawn_governor_refusal", lambda a, card: "")
    monkeypatch.setattr(cli, "_lifecycle_api", lambda rec: lambda path: [])
    monkeypatch.setattr(cli, "_spawn_item_comment", lambda a: lambda item, body: 1)
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")
    return root, panes, launched


def test_recruit_command_is_off_until_configured(store, monkeypatch, capsys):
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


def test_a_job_cannot_recruit(recruiting, monkeypatch):
    root, _panes, _launched = recruiting
    monkeypatch.setenv("SHANTY_AGENT", "eph-task-abcdef")
    assert _st(root, "--recruit") == cli.REFUSED
    assert eph.tickets(root) == []
