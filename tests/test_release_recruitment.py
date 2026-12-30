"""A finished job's slot, followed through the CLI to the job that fills it.

Ranking, the reserve and the drain each had their own tests, and none ran them as one
path. Recruitment could lose its directive reader, or offer the P0 reserve to ordinary
work, while every one of those stayed green. Here `--stop` ends a real ledger job, the
real kick starts the drain, and the drain reads RDF written by the capture writer.
Only the agent launch, the ready list and the graph transport are synthetic.
"""
import time
from types import SimpleNamespace

import pytest
from rdflib import Graph, Namespace, URIRef

from shantytown import cli, ephemeral as eph, feed_check, operator_capture, recruit, seeds_plate, work_item

from test_ephemeral import _st, store  # noqa: F401
from test_recruit import row

X = Namespace("https://example.invalid/ontology/")
ABOUT = URIRef(operator_capture.QUECHUA + "aboutWorkItem")
TASK = ("--ephemeral", "--job", "task", "--repo", "o/n", "--item")


@pytest.fixture
def pool(store, monkeypatch):  # noqa: F811
    """Two slots, one kept for P0, both busy. Ready: an ordinary item that wins on lane
    and rank, and a later one that only its captured directive can put first."""
    root, _panes, launched = store
    toml = root / "shantytown.toml"
    toml.write_text(toml.read_text().replace("max_agents = 1", "max_agents = 2\npriority_slots = 1")
                    .replace("recruit = false", "recruit = true"))
    monkeypatch.setenv("SHANTY_ONTO_NS", str(X))
    graph = Graph()
    record = operator_capture.Record("message", "Handle the request", "2026-01-01T00:00:00Z",
                                     "recipient", "session", "pane-prompt")
    for statement in ("message", "directive", "tracked:task.1"):
        graph.parse(data=operator_capture.turtle(str(X), record, statement), format="turtle")

    p = SimpleNamespace(root=root, graph=graph, launched=launched, reads=[], drains=[], comments=[],
                        level={"urgent": 0, "urgent-2": 0},
                        ready=[row("ordinary", lane="now", rank="1"),
                               row("task.1", lane="later", rank="9")])

    def ready():
        p.reads.append(1)
        return list(p.ready)

    def query(proof, sparql, timeout):
        rows = [{"target": str(r.target)} for r in graph.query(sparql)]
        return dict(rows=rows, count=len(rows), truncated=False)

    def context(a, item):
        a._spawn_item_snapshot = SimpleNamespace(
            id=item, title="t", status="open", priority=p.level.get(item, 2), rank=None,
            open_blockers=[], labels=[], description="", notes=None, assignee=None)
        return "context"

    def comment(item, body):
        if body.startswith("[pool]"):
            p.comments.append((item, body))
        return 1

    adapter = SimpleNamespace(tracker=SimpleNamespace(prove_store=lambda: object()),
                              recruitment_ready=lambda: SimpleNamespace(exact=ready))
    monkeypatch.setattr(seeds_plate, "root_context_query", query)
    monkeypatch.setattr(feed_check, "backend_adapter", lambda *a, **kw: adapter)
    monkeypatch.setattr(work_item, "exact",
                        lambda tracker, item: SimpleNamespace(priority=p.level.get(item, 2)))
    monkeypatch.setattr(cli, "_spawn_item_context", context)
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, item: "open")
    monkeypatch.setattr(cli, "_spawn_item_comment", lambda a, **_: comment)
    monkeypatch.setattr(cli, "_spawn_governor_refusal", lambda a, card: "")
    monkeypatch.setattr(cli, "_lifecycle_api", lambda rec: lambda path: [])

    popen = eph.subprocess.Popen

    def detached(argv, *args, **kw):
        # The kick's own command line, run in this process: a real child would have
        # none of these patches. Every other child (git) stays real.
        if "--drain" not in argv:
            return popen(argv, *args, **kw)
        p.drains.append(cli.main(argv[argv.index("--root"):]))

    monkeypatch.setattr(eph.subprocess, "Popen", detached)
    for item in ("urgent", "running"):
        assert _st(root, *TASK, item) == cli.OK
    assert items(p) == ["running", "urgent"] and not eph.tickets(root)
    p.drains.clear()
    p.reads.clear()
    return p


def items(p):
    return sorted(r["item"] for r in eph.live(p.root))


def release(p, item):
    """End the item's job as an operator does. The kick must follow without help."""
    name, = [r["name"] for r in eph.live(p.root) if r["item"] == item]
    before = len(p.drains)
    assert _st(p.root, "--stop", name) == cli.OK
    assert p.drains[before:] == [cli.OK]
    return name


def replay(p, name):
    """The same end again, and its slot event delivered again."""
    before = len(p.drains)
    assert _st(p.root, "--stop", name) == cli.REFUSED
    eph.account_slot_released(p.root)
    assert p.drains[before:] == [cli.OK]


def test_a_full_pool_reads_and_starts_nothing(pool):
    assert _st(pool.root, "--drain") == cli.OK
    assert _st(pool.root, "--recruit") == cli.OK
    assert not pool.reads and not eph.tickets(pool.root)
    assert items(pool) == ["running", "urgent"] and len(pool.launched) == 2


@pytest.mark.parametrize("linked", [True, False], ids=["linked", "unlinked"])
@pytest.mark.parametrize("backwards", [False, True], ids=["forward", "reverse"])
def test_an_ordinary_release_admits_the_linked_directive_first(pool, backwards, linked):
    if backwards:
        pool.ready.reverse()
    if not linked:                  # the same path must then prefer the ordinary item
        pool.graph.remove((None, ABOUT, None))
    # The P0 ends first. Only its reserved slot is free, and that is no ordinary slot.
    urgent = release(pool, "urgent")
    assert not pool.reads and items(pool) == ["running"] and not eph.tickets(pool.root)

    running = release(pool, "running")
    chosen, tier = ("task.1", "directive") if linked else ("ordinary", "now")
    assert items(pool) == [chosen]
    job, = eph.live(pool.root)
    comment, = pool.comments
    assert job["priority"] == 2 and comment[0] == chosen and f"tier {tier}," in comment[1]
    assert len(pool.reads) == 1 and len(pool.launched) == 3

    for name in (urgent, running):
        replay(pool, name)
    assert items(pool) == [chosen] and not eph.tickets(pool.root)
    assert len(pool.reads) == 1 and len(pool.launched) == 3


def test_a_replay_with_room_left_does_not_recruit_the_same_item_twice(pool):
    # Above, a replay finds no ordinary slot. Here one is free and the ready list still
    # names the running item, so it is the claim on that item that must stop a second job.
    pool.ready[:] = [r for r in pool.ready if r["id"] == "task.1"]
    toml = pool.root / "shantytown.toml"
    toml.write_text(toml.read_text().replace("max_agents = 2", "max_agents = 3"))
    name = release(pool, "running")
    assert items(pool) == ["task.1", "urgent"]
    reads = len(pool.reads)
    replay(pool, name)
    assert len(pool.reads) == reads + 1
    assert items(pool) == ["task.1", "urgent"]
    assert len(pool.launched) == 3 and not eph.tickets(pool.root)


def test_release_honours_a_ticket_queued_after_ranking(pool, monkeypatch):
    # Leave another ordinary slot after the competing ticket. A capacity check
    # alone would let the stale first pick win it instead of the next item.
    toml = pool.root / "shantytown.toml"
    toml.write_text(toml.read_text().replace("max_agents = 2", "max_agents = 3"))
    rank = recruit.rank
    competing = []

    def race(*args, **kwargs):
        picks = rank(*args, **kwargs)
        if not competing:
            assert [p["item"] for p in picks] == ["task.1", "ordinary"]
            ticket = eph.ticket_for(eph.Request("task", "task.1", repo="o/n"),
                                    harness="claude", priority=2, requester="boss", now=time.time())
            with eph.lock(pool.root):
                eph.enqueue(pool.root, ticket)
            competing.append(ticket["id"])
        return picks

    monkeypatch.setattr(recruit, "rank", race)
    release(pool, "running")
    assert [item for item, _ in pool.comments] == ["ordinary"]
    assert items(pool) == ["ordinary", "task.1", "urgent"]
    job, = [r for r in eph.live(pool.root) if r["item"] == "task.1"]
    assert [job["ticket"]] == competing
    assert len(pool.launched) == 4 and not eph.tickets(pool.root)


def test_a_queued_p0_takes_the_reserve_past_older_ordinary_work(pool):
    for item in ("waiting", "urgent-2"):
        assert _st(pool.root, *TASK, item) == cli.OK
    assert {t["item"] for t in eph.tickets(pool.root)} == {"waiting", "urgent-2"}
    name = release(pool, "urgent")
    for _ in range(2):
        assert items(pool) == ["running", "urgent-2"]
        assert [t["item"] for t in eph.tickets(pool.root)] == ["waiting"]
        assert len(pool.launched) == 3 and not pool.reads
        replay(pool, name)
    # Order alone would explain that. With no P0 left the slot is free, and stays so.
    release(pool, "urgent-2")
    assert items(pool) == ["running"] and len(pool.launched) == 3
    assert [t["item"] for t in eph.tickets(pool.root)] == ["waiting"]
