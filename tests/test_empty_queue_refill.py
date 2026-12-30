"""The last job of a pool with an empty queue must refill the slot it frees.

An empty queue once ended the release path before any drain started, so the pool
sat idle although ready work was waiting. Other tests hold the parts: the kick
(test_recruit), a drain started by hand (test_recruit) and the priority ceiling
(test_ephemeral). Each of them can pass while the chain is broken. These tests run
the chain: account_slot_released, the real kick_drain, and the exact command it
starts, run in this process so that the fixture's stubs apply."""
import pytest

from shantytown import cli, config, feed_check
from shantytown import ephemeral as eph

from test_ephemeral import store  # noqa: F401 — the shared offline spawn fixture

ITEM_STATE = cli._spawn_item_state      # the real claim read, which the fixture stubs

LAST = "eph-task-aaaaaa"
# More room than ready work: a full pool must not be what keeps the P1 item out
# or what stops a second launch of the P0 item.
SLOTS = 3


def ready_row(ident, priority, **fields):
    return {"id": ident, "title": f"work {ident}", "status": "open", "priority": priority,
            "labels": ["repo:o/n"], "rank": None, "created_at": "2026-12-01T00:00:00Z", **fields}


@pytest.fixture
def pool(store, monkeypatch):  # noqa: F811
    root, panes, launched = store
    toml = root / "shantytown.toml"
    toml.write_text(toml.read_text().replace("max_agents = 1", f"max_agents = {SLOTS}")
                    .replace("recruit = false", "recruit = true")
                    + "[ephemeral.pool]\nrecruit_max_priority = 0\n")
    policy = config.load(root).ephemeral
    assert (policy.recruit, policy.recruit_max_priority, policy.ready_capacity) == (True, 0, None)

    # The P1 item is in the better lane, so only the ceiling can exclude it. The
    # list never changes: a drain that trusted it would launch the P0 item again.
    rows = [ready_row("it-p1", 1, lane="now"), ready_row("it-p0", 0, lane="later")]
    reads = []

    class Ready:
        def exact(self):
            reads.append(1)
            return rows

    class Adapter:
        def recruitment_ready(self):
            return Ready()

    monkeypatch.setattr(feed_check, "backend_adapter", lambda root, reg, cwd=None: Adapter())
    monkeypatch.setattr(cli, "_spawn_governor_refusal", lambda a, card: "")
    monkeypatch.setattr(cli, "_lifecycle_api", lambda rec: lambda path: [])
    monkeypatch.setattr(cli, "_spawn_item_comment", lambda a, **_: lambda item, body: 1)
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")

    # The last job has ended and nothing is queued behind it.
    eph.write(root, {"name": LAST, "job": "task", "item": "it-last", "harness": "codex",
                     "state": eph.DONE, "ended_at": 1_800_000_000.0, "result": {"verdict": "done"}})
    assert eph.live(root) == [] and eph.tickets(root) == []
    return root, panes, launched, reads, rows


def release(root, monkeypatch):
    """Release a slot; return the st arguments of each drain it started."""
    started = []
    with monkeypatch.context() as patch:
        patch.setattr(eph.subprocess, "Popen", lambda argv, **kw: started.append(argv))
        eph.account_slot_released(root)
    return [argv[argv.index("--root"):] for argv in started]


@pytest.mark.parametrize("overlap", [False, True], ids=["one-after-another", "during-the-launch"])
def test_last_release_on_an_empty_queue_admits_the_p0_item_once(pool, monkeypatch, overlap):
    root, panes, launched, reads, _rows = pool
    first, = release(root, monkeypatch)
    duplicate, = release(root, monkeypatch)
    assert first == duplicate == ["--root", str(root), "agent", "spawn", "--drain"]

    codes = []
    if overlap:
        def second_drain(a):
            panes.behaviour["during"] = None
            codes.append(cli.main(duplicate))
        panes.behaviour["during"] = second_drain
        codes.append(cli.main(first))
    else:
        codes += [cli.main(first), cli.main(duplicate)]

    assert codes == [cli.OK, cli.OK]
    assert len(reads) == 2      # the duplicate looked for work too, and declined it
    job, = eph.live(root)
    assert job["item"] == "it-p0"
    assert [card.name for card in launched] == [job["name"]]
    assert eph.tickets(root) == []
    assert {r["item"] for r in eph.records(root)} == {"it-last", "it-p0"}


def test_the_same_release_starts_nothing_when_the_pool_does_not_recruit(pool, monkeypatch):
    root, _panes, launched, reads, _rows = pool
    toml = root / "shantytown.toml"
    toml.write_text(toml.read_text().replace("\nrecruit = true", "\nrecruit = false"))
    assert release(root, monkeypatch) == []
    assert launched == [] and reads == [] and eph.live(root) == []


@pytest.mark.parametrize("fresh", [True, False], ids=["eligible-p2", "none-eligible"])
def test_last_release_only_launches_fresh_sprint_work_once(pool, monkeypatch, fresh):
    root, _panes, launched, reads, rows = pool
    toml = root / "shantytown.toml"
    toml.write_text(toml.read_text().replace(
        "recruit_max_priority = 0",
        'recruit_max_priority = 2\nrequire_ready_label = "sprint-ready"'))
    policy = config.load(root).ephemeral
    assert (policy.require_ready_label, policy.recruit_max_priority) == ("sprint-ready", 2)

    # A done verdict or a recent failure would exclude this item even without
    # the sprint's previous-attempt check.
    last, = eph.records(root)
    eph.write(root, dict(last, ended_at=1_600_000_000.0, result={"verdict": "failed"}))
    sprint = {"issue_type": "task", "labels": ["repo:o/n", "sprint-ready"]}
    rows[:] = [ready_row("it-unlabelled", 0, issue_type="task"),
               ready_row("it-last", 1, **sprint),
               ready_row("it-below", 3, **sprint)]
    if fresh:
        rows.append(ready_row("it-fresh", 2, **sprint))

    first, = release(root, monkeypatch)
    duplicate, = release(root, monkeypatch)
    assert first == duplicate == ["--root", str(root), "agent", "spawn", "--drain"]
    assert [cli.main(first), cli.main(duplicate)] == [cli.OK, cli.OK]
    assert len(reads) == 2
    expected = ["it-fresh"] if fresh else []
    live = eph.live(root)
    assert [job["item"] for job in live] == expected
    assert [card.name for card in launched] == [job["name"] for job in live]
    assert eph.tickets(root) == []
    assert sorted(job["item"] for job in eph.records(root)) == sorted(["it-last", *expected])


@pytest.mark.parametrize("loses", [True, False], ids=["label-removed", "label-kept"])
def test_a_ranked_pick_that_loses_its_label_leaves_the_slot_to_the_next_row(pool, monkeypatch, loses):
    root, _panes, launched, reads, rows = pool
    toml = root / "shantytown.toml"
    # One slot: the first fill can queue only the leading row.
    toml.write_text(toml.read_text().replace(f"max_agents = {SLOTS}", "max_agents = 1").replace(
        "recruit_max_priority = 0",
        'recruit_max_priority = 2\nrequire_ready_label = "sprint-ready"'))
    monkeypatch.setattr(cli, "_spawn_item_state", ITEM_STATE)
    tracker = cli._tracker(cli._parse_args(["--root", str(root), "agent", "spawn", "--drain"]))
    sprint = {"issue_type": "task", "labels": ["repo:o/n", "sprint-ready"]}
    for row in (ready_row("it-lead", 0, **sprint), ready_row("it-next", 1, **sprint)):
        tracker.update(row["id"], **{k: v for k, v in row.items() if k != "id"})

    def reread():
        rows[:] = [dict(vars(tracker.get(i)), labels=list(tracker.get(i).labels))
                   for i in ("it-lead", "it-next")]

    queued = []

    def recruited(item, body):
        # Runs after the ready snapshot was ranked and queued, before the launch.
        queued.append(item)
        if loses and item == "it-lead":
            tracker.update("it-lead", remove_labels=("sprint-ready",))
        return 1

    monkeypatch.setattr(cli, "_spawn_item_comment", lambda a, **_: recruited)

    reread()
    first, = release(root, monkeypatch)
    assert cli.main(first) == cli.OK
    assert queued[0] == "it-lead" and len(reads) == 1
    assert [job["item"] for job in eph.live(root)] == ([] if loses else ["it-lead"])
    assert len(launched) == (0 if loses else 1)
    assert eph.tickets(root) == []

    reread()
    fresh, = release(root, monkeypatch)
    assert cli.main(fresh) == cli.OK
    job, = eph.live(root)
    assert job["item"] == ("it-next" if loses else "it-lead")
    assert [card.name for card in launched] == [job["name"]]
    assert eph.tickets(root) == []
    assert {r["item"] for r in eph.records(root)} == {"it-last", job["item"]}
    dropped = [(t["item"], t["reason"]) for t in eph.dropped(root, eph.time.time())]
    assert dropped == ([("it-lead", "item it-lead no longer has the required label sprint-ready")]
                       if loses else [])
