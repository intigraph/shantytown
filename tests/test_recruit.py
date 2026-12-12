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
    ({}, {"reported_done": frozenset({"x"})}, "reported-done"),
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
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\nmax_agents = 2\nrecruit = false\n")
    assert eph.kick_drain(tmp_path) is False and started == []
    # Unset means on (aegis-dj67): the off switch above is the rollback.
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\nmax_agents = 2\n")
    assert eph.kick_drain(tmp_path) is True
    assert started and started[0][-1] == "--drain"


def test_the_pool_recruits_by_default_and_false_switches_it_off(tmp_path):
    from shantytown import config
    assert config.Ephemeral().recruit is True
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\nmax_agents = 2\n")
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
    monkeypatch.setattr(cli, "_spawn_item_comment", lambda a: lambda item, body: 1)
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
    # The fill no longer locks before the governor probe, so nothing else has
    # created the ledger directory the lock file lives in yet.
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
    assert out.queued == [] and "UNKNOWN ready read" in out.line()


# --- one ledger read per fill ------------------------------------------------------

def ended(name, item, verdict, at, *, job="task", state=eph.DONE):
    return {"name": name, "job": job, "item": item, "state": state, "ended_at": at,
            "result": {"verdict": verdict, "summary": "s", "cause": "report", "at": at}}


def test_an_item_whose_newest_task_reported_done_is_not_recruited_again(tmp_path):
    # Live: two items were relaunched about an hour after their DONE reports,
    # because the items were still open.
    eph.write(tmp_path, ended("eph-task-aaaaaa", "a", "done", NOW - 3600))
    eph.write(tmp_path, ended("eph-task-bbbbbb", "b", "merged", NOW - 60))
    out, _ = fill(tmp_path, [row("a"), row("b"), row("c")], pol=policy(max_agents=3))
    assert [t["item"] for t in eph.tickets(tmp_path)] == ["c"]
    assert out.skipped.get("reported-done") == 2


def test_only_the_newest_task_result_decides_reported_done():
    ledger = recruit.Ledger(records=[
        ended("eph-task-aaaaaa", "a", "done", NOW - 7200),
        ended("eph-task-bbbbbb", "a", "failed", NOW - 600),      # a later attempt re-opens a
        ended("eph-task-cccccc", "b", "failed", NOW - 7200),
        ended("eph-task-dddddd", "b", "done", NOW - 600),        # and a later done closes b
        ended("eph-review-eeeeee", "c", "done", NOW - 60, job="review"),
        ended("eph-task-ffffff", "d", "done", NOW + 60),          # a clock from the future
    ], tickets=[])
    assert ledger.ends(NOW)[1] == {"b"}


def test_blocked_cooling_keeps_its_window_and_finished_state():
    ledger = recruit.Ledger(records=[
        ended("eph-task-aaaaaa", "a", "blocked", NOW - 60),
        ended("eph-task-bbbbbb", "b", "blocked", NOW - eph.AFTER_REPORT_WINDOW_S - 60),
        ended("eph-task-cccccc", "c", "blocked", NOW - 60, state=eph.ENDING),
    ], tickets=[])
    assert ledger.ends(NOW)[0] == {"a"}
    # The one-pass rule and the spawn path's own rule agree on every item.
    for item in "abc":
        assert (item in ledger.ends(NOW)[0]) == bool(
            _blocked_end(ledger.records, item))


def _blocked_end(records, item):
    real = eph.records
    try:
        eph.records = lambda root: records
        return eph.recent_blocked_end(None, item, NOW)
    finally:
        eph.records = real


def test_fill_reads_a_large_ledger_once_and_never_scans_it_under_the_lock(tmp_path, monkeypatch):
    """4000 finished jobs: the first build read them O(n^2) times under the
    queue lock and held it for 23+ minutes. One fill must stay well under 2 s and
    read each record a bounded number of times."""
    import pathlib
    import time as clock
    n = 4000
    d = eph.ledger_dir(tmp_path)
    d.mkdir(parents=True)
    for i in range(n):
        rec = ended(f"eph-task-{i:06x}", f"old-{i % 900}", ("done", "blocked", "failed")[i % 3],
                    NOW - 60 - i)
        (d / f"{rec['name']}.json").write_text(json.dumps(rec))
    reads, scans_locked, locked = [0], [0], [False]
    real_read, real_records, real_lock = pathlib.Path.read_text, eph.records, eph.lock

    def counting_read(self, *a, **kw):
        if self.parent == d:
            reads[0] += 1
        return real_read(self, *a, **kw)

    def counting_records(root):
        scans_locked[0] += locked[0]
        return real_records(root)

    import contextlib

    @contextlib.contextmanager
    def watched_lock(root):
        with real_lock(root):
            locked[0] = True
            try:
                yield
            finally:
                locked[0] = False
    monkeypatch.setattr(pathlib.Path, "read_text", counting_read)
    monkeypatch.setattr(eph, "records", counting_records)
    monkeypatch.setattr(eph, "lock", watched_lock)
    started = clock.perf_counter()
    out, _ = fill(tmp_path, [row("new-1"), row("old-0"), row("old-1")], pol=policy(max_agents=3))
    took = clock.perf_counter() - started
    assert [t["item"] for t in out.queued] == ["new-1"]
    assert took < 2.0, f"fill took {took:.2f}s over {n} records"
    # One snapshot before the tracker read and one recount under the enqueue lock.
    # (plus the pool state file, read once per count)
    assert reads[0] <= 2 * n + 4, f"{reads[0]} ledger file reads for {n} records"
    assert scans_locked[0] <= 1


def test_a_queued_launch_puts_nothing_in_the_stop_event_feed(recruiting):
    """spawn-queue is not an agent. Its launch notices reached the administrator's
    stop hook as "spawn-queue stopped ... re-dispatch spawn-queue", one per job."""
    from shantytown.events import FilesEvents
    root, _panes, launched = recruiting
    assert _st(root, "--drain") == cli.OK
    assert len(launched) == 2
    assert "spawn-queue" not in {e.frm for e in FilesEvents(root / "events").pending("boss")}
    assert not [p for p in root.rglob("*.json") if '"spawn-queue"' in p.read_text()]
