"""Queued launches start in priority order instead of racing for one lock.

Each test that needs concurrent launches forks real processes: the claims, the
line and the admission lock are file locks, and the kernel frees them only when
a process ends.
"""
import json
import os
import signal
import sys
import threading
import time

import pytest

from shantytown import cli, ephemeral as eph, fleet_governor as fg, launch_line
from test_ephemeral import _policy, _rec, _st, store  # noqa: F401 -- fixture

NOW = 1_800_000_000.0


def _tk(root, item, priority=2, *, rank=None, at=NOW, harness="claude", **extra):
    n = len(eph.tickets(root)) + 1
    t = eph.ticket_for(eph.Request(job="task", item=item, repo="o/n"), harness=harness,
                       priority=priority, requester="boss", now=at, token=lambda: f"{n:012x}")
    t.update(rank=rank, **extra)
    eph.enqueue(root, t)
    return t


def _claim(root, *, cap, now=None, **kw):
    with eph.lock(root):
        return eph.claim_next(root, cap=cap, item_state=lambda i: "open",
                              now=time.time() if now is None else now, **kw)[0]


# --- the order ----------------------------------------------------------------

def test_the_queue_order_is_priority_then_board_rank_then_age(tmp_path):
    _tk(tmp_path, "p2-old", 2, at=NOW)
    _tk(tmp_path, "p1-unranked-old", 1, at=NOW + 1)
    _tk(tmp_path, "p1-rank-3", 1, rank="3", at=NOW + 2)
    _tk(tmp_path, "p1-rank-minus-10", 1, rank="-10.5", at=NOW + 3)
    _tk(tmp_path, "p1-rank-3-younger", 1, rank="3", at=NOW + 4)
    _tk(tmp_path, "p0-youngest", 0, at=NOW + 5)
    _tk(tmp_path, "p1-damaged-rank", 1, rank="first!", at=NOW + 6)
    assert [t["item"] for t in eph.tickets(tmp_path)] == [
        "p0-youngest", "p1-rank-minus-10", "p1-rank-3", "p1-rank-3-younger",
        "p1-unranked-old", "p1-damaged-rank", "p2-old"]


# --- the claim reserves the slot --------------------------------------------------

def test_six_claims_for_four_free_slots_take_the_four_most_urgent(tmp_path):
    for item, priority in (("p3", 3), ("p1-b", 1), ("p2-b", 2), ("p0", 0), ("p1-a", 1),
                           ("p2-a", 2)):
        _tk(tmp_path, item, priority, rank={"p1-a": "1", "p2-a": "1"}.get(item))
    got = [_claim(tmp_path, cap=4) for _ in range(6)]
    assert [t and t["item"] for t in got] == ["p0", "p1-a", "p1-b", "p2-a", None, None]


def test_a_reservation_never_holds_up_a_more_urgent_ticket(tmp_path):
    _tk(tmp_path, "p2", 2)
    assert _claim(tmp_path, cap=1)["item"] == "p2"
    _tk(tmp_path, "p3", 3)
    assert _claim(tmp_path, cap=1) is None
    _tk(tmp_path, "p0", 0)
    assert _claim(tmp_path, cap=1)["item"] == "p0"


def test_a_claim_with_its_job_record_is_one_slot_not_two(tmp_path):
    _tk(tmp_path, "p0", 0)
    _tk(tmp_path, "p1", 1)
    t = _claim(tmp_path, cap=2)
    _rec(tmp_path, item="p0", ticket=t["id"], ticket_claim=t["claim_id"], now=time.time())
    assert _claim(tmp_path, cap=2)["item"] == "p1"


def test_a_claimer_that_crashed_frees_its_reservation(tmp_path):
    _tk(tmp_path, "p0", 0)
    _tk(tmp_path, "p1", 1)
    child = os.fork()
    if child == 0:
        _claim(tmp_path, cap=1)
        os.kill(os.getpid(), signal.SIGKILL)
    os.waitpid(child, 0)
    assert eph.tickets(tmp_path)[0]["state"] == eph.CLAIMED
    # Not one free slot is lost, and the crashed ticket keeps its turn.
    assert _claim(tmp_path, cap=1)["item"] == "p0"


def test_the_cap_refusal_tells_running_jobs_from_reserved_slots(tmp_path):
    _rec(tmp_path, item="it-live", state=eph.LIVE, name="eph-task-aaaaaa")
    _rec(tmp_path, item="it-new", name="eph-task-bbbbbb")
    ahead = [dict(_tk(tmp_path, "p0", 0), state=eph.CLAIMED), _tk(tmp_path, "p1", 1)]
    why = eph.cap_refusal(tmp_path, _policy(max_agents=4), "claude", "task", ahead)
    assert "over cap: 4/4" in why
    assert ("eph-task-aaaaaa, eph-task-bbbbbb (starting), q-000000000001 (starting), "
            "q-000000000002 (queued ahead)") in why
    assert eph.cap_refusal(tmp_path, _policy(max_agents=4), "claude", "task") == ""


# --- the line -------------------------------------------------------------------

def _entry(priority, n, rank=None):
    return {"id": f"q-{n}", "priority": priority, "rank": rank, "enqueued_at": NOW + n}


def test_the_line_lets_the_most_urgent_launch_in_first(tmp_path):
    order, threads = [], []

    def go(entry):
        with launch_line.turn(tmp_path, entry, time.monotonic() + 120):
            order.append(entry["id"])

    # The wait for arrivals used to run out silently: in a serial whole-suite run
    # q-4 was not in line yet when the front came free, q-3 took it, and the
    # line's order was blamed for a slow arrival. Each waiter is now in line
    # before the next starts, and one that never arrives fails as that.
    with launch_line.turn(tmp_path, _entry(3, 0), time.monotonic() + 120):
        for entry in (_entry(2, 1), _entry(1, 2), _entry(1, 3, "5"), _entry(0, 4)):
            threads.append(threading.Thread(target=go, args=(entry,)))
            threads[-1].start()
            until = time.monotonic() + 60
            while (entry["id"] not in [e["id"] for e in launch_line.waiting(tmp_path)]
                   and time.monotonic() < until):
                time.sleep(0.02)
            assert entry["id"] in [e["id"] for e in launch_line.waiting(tmp_path)], \
                f"{entry['id']} never got in line"
        assert order == []
    for t in threads:
        t.join(120)
    assert order == ["q-4", "q-3", "q-2", "q-1"]
    assert not list(launch_line.line_dir(tmp_path).glob("place-*"))


def test_a_killed_launcher_gives_up_its_place_and_the_front(tmp_path):
    ready, tell = os.pipe()
    child = os.fork()
    if child == 0:
        with launch_line.turn(tmp_path, _entry(0, 1), time.monotonic() + 30):
            os.write(tell, b"x")
            time.sleep(60)
        os._exit(0)
    os.read(ready, 1)
    with pytest.raises(fg.AdmissionBusy, match="1 launch.* still ahead"):
        with launch_line.turn(tmp_path, _entry(1, 2), time.monotonic() + 0.3):
            pytest.fail("passed a live launch")
    os.kill(child, signal.SIGKILL)
    os.waitpid(child, 0)
    with launch_line.turn(tmp_path, _entry(1, 2), time.monotonic() + 10):
        assert [e["id"] for e in launch_line.waiting(tmp_path)] == ["q-2"]


@pytest.fixture
def pause(monkeypatch):
    """Run `then` between a launch's first look at the line and its try for the
    front, where a slow launch used to miss a more urgent one that joined."""
    def arm(then):
        real, looks = launch_line.waiting, []

        def waiting(root):
            seen = real(root)
            looks.append(1)
            if len(looks) == 1:
                then()
            return seen
        monkeypatch.setattr(launch_line, "waiting", waiting)
    return arm


def test_a_paused_launch_does_not_pass_a_more_urgent_one(tmp_path, pause):
    order, urgent = [], _entry(0, 2)
    place = launch_line._place(tmp_path, urgent)
    pause(place.__enter__)

    def say(ahead):
        # The paused launch still waits here, so this proves the front is free.
        assert ahead == 1
        with launch_line.turn(tmp_path, urgent, time.monotonic() - 1):
            order.append("q-2")
        place.__exit__(None, None, None)

    with launch_line.turn(tmp_path, _entry(1, 1), time.monotonic() + 30, say=say):
        order.append("q-1")
    assert order == ["q-2", "q-1"]


def test_a_paused_launch_that_steps_back_keeps_its_time_limit(tmp_path, pause):
    place = launch_line._place(tmp_path, _entry(0, 2))
    pause(place.__enter__)
    with pytest.raises(fg.AdmissionBusy, match=r"1 launch\(es\) still ahead; retry after"):
        with launch_line.turn(tmp_path, _entry(1, 1), time.monotonic() - 1):
            pytest.fail("passed a more urgent launch")
    place.__exit__(None, None, None)


@pytest.mark.parametrize("mine, other", [
    (_entry(1, 1), _entry(1, 1)),       # the same key
    (_entry(1, 1), {"id": "q-2"}),      # no priority or age to read
    (_entry(1, 1), ["no ticket"]),
    ({}, {}),                           # neither can be read
])
def test_a_paused_launch_steps_back_only_for_a_more_urgent_one(tmp_path, pause, mine, other):
    # The limit has passed, so one step back would already be a refusal.
    place = launch_line._place(tmp_path, other)
    pause(place.__enter__)
    with launch_line.turn(tmp_path, mine, time.monotonic() - 1):
        pass
    place.__exit__(None, None, None)


def test_a_launcher_killed_after_it_joined_in_the_pause_gives_up_its_place(tmp_path, pause):
    ready, tell = os.pipe()
    children, said = [], []

    def join():
        children.append(os.fork())
        if children[-1] == 0:                      # pragma: no cover - child
            try:
                with launch_line._place(tmp_path, _entry(0, 2)):
                    os.write(tell, b"x")
                    time.sleep(60)
            finally:
                os._exit(0)
        os.read(ready, 1)

    def say(ahead):
        said.append(ahead)
        os.kill(children[0], signal.SIGKILL)
        os.waitpid(children[0], 0)

    pause(join)
    with launch_line.turn(tmp_path, _entry(1, 1), time.monotonic() + 10, say=say):
        assert [e["id"] for e in launch_line.waiting(tmp_path)] == ["q-1"]
    assert said == [1]


def test_the_wait_fits_inside_the_launch_grace():
    # The reaper ends a job that is still LAUNCHING after the grace.
    assert launch_line.WAIT_S <= eph.LAUNCH_GRACE_S / 2


def test_patient_waits_for_a_busy_lock_and_passes_every_other_refusal(tmp_path):
    tries = []

    def lock(error, free_after):
        import contextlib

        @contextlib.contextmanager
        def one():
            tries.append(1)
            if len(tries) <= free_after:
                raise error("no")
            yield "held"
        return one

    with fg.patient(lock(fg.AdmissionBusy, 2), time.monotonic() + 30) as got:
        assert got == "held" and len(tries) == 3
    tries.clear()
    with pytest.raises(fg.AdmissionBusy):
        with fg.patient(lock(fg.AdmissionBusy, 99), time.monotonic() - 1):
            pytest.fail("entered a busy lock")
    tries.clear()
    with pytest.raises(fg.AdmissionUnavailable):
        with fg.patient(lock(fg.AdmissionUnavailable, 99), time.monotonic() + 30):
            pytest.fail("entered a refused lock")
    assert len(tries) == 1


# --- whole launches -----------------------------------------------------------------

@pytest.fixture
def pool(store, monkeypatch, tmp_path):  # noqa: F811
    """`store` with the real admission lock. A launch holds it for `census`
    seconds, then needs `boot` more until its agent has the job."""
    root, panes, _ = store
    toml = root / "shantytown.toml"
    toml.write_text(toml.read_text().replace("max_agents = 1", "max_agents = 4") + '''
[accounts.team]
harness = "codex"
model = "m"
credential_ref = "secret:TEAM_AUTH"
[accounts.team.governor]
source = "stub"
stub_pct = 1
max_agents = 9
[[accounts.team.governor.tier]]
at = 95
action = "drain"
''')
    log = tmp_path / "events"
    times = {"census": 0.2, "boot": 0.6}

    def say(kind, name):
        with log.open("a") as f:
            f.write(json.dumps([time.time(), kind, name]) + "\n")

    def admitted(a, card, panes_, runtime, **kw):
        item = eph.read(root, card.name)["item"]
        say("lock", item)
        time.sleep(times["census"])
        say("unlock", item)
        cli._release_admission(a, card)
        time.sleep(times["boot"])
        a._startup_delivered = True
        say("live", item)
        return cli.OK

    monkeypatch.setattr(cli, "_launch", cli._launch_locked)
    monkeypatch.setattr(cli, "_launch_admitted", admitted)
    monkeypatch.setattr(cli, "_spawn_governor_refusal", lambda a, card: "")
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")
    monkeypatch.setattr(cli, "_spawn_queue_notice", lambda *a, **k: None)
    monkeypatch.setattr(eph, "kick_drain", lambda r, **k: say("kick", ""))
    monkeypatch.setattr(eph, "account_slot_released", lambda r, **k: None)

    class Pool:
        pass
    p = Pool()
    p.root, p.times = root, times

    def fork(*args):
        pid = os.fork()
        if pid:
            return pid
        try:                                       # pragma: no cover - child
            out = os.open(tmp_path / f"child-{os.getpid()}", os.O_CREAT | os.O_WRONLY)
            os.dup2(out, 1), os.dup2(out, 2)
            sys.stdout, sys.stderr = os.fdopen(1, "w"), os.fdopen(2, "w")
            _st(root, *args)
            sys.stdout.flush(), sys.stderr.flush()
        finally:
            os._exit(0)

    p.fork = fork
    p.said = lambda: "".join(f.read_text() for f in tmp_path.glob("child-*"))
    p.events = lambda kind: [json.loads(x)[2] for x in
                             (log.read_text().splitlines() if log.exists() else ())
                             if json.loads(x)[1] == kind]
    p.at = lambda: {(k, n): t for t, k, n in map(json.loads, log.read_text().splitlines())}
    return p


SIX = (("p3", 3), ("p1", 1), ("p2-old", 2), ("p0", 0), ("p4", 4), ("p2-new", 2))


def test_six_tickets_and_four_free_slots_start_the_four_most_urgent(pool):
    for n, (item, priority) in enumerate(SIX):
        _tk(pool.root, item, priority, at=time.time() - 60 + n)
    for pid in [pool.fork("--drain") for _ in range(6)]:
        os.waitpid(pid, 0)
    assert sorted(pool.events("live")) == ["p0", "p1", "p2-new", "p2-old"]
    said = pool.said()
    assert "refused" not in said and "busy" not in said and "over cap" not in said
    assert [t["item"] for t in eph.tickets(pool.root)] == ["p3", "p4"]
    assert all(t["state"] == eph.QUEUED and not t.get("attempts")
               for t in eph.tickets(pool.root))
    assert {r["state"] for r in eph.records(pool.root)} == {eph.LIVE}


def test_launches_overlap_outside_the_admission_lock(pool):
    pool.times.update(census=0.3, boot=8.0)
    # Each harness reserves its own lane until startup settles.
    _tk(pool.root, "a", 1, harness="claude")
    _tk(pool.root, "b", 1, harness="codex")
    for pid in [pool.fork("--drain") for _ in range(2)]:
        os.waitpid(pid, 0)
    at = pool.at()
    first, second = sorted("ab", key=lambda i: at["lock", i])
    # Never two in the locked part, and the second does not wait for the first agent.
    assert at["unlock", first] <= at["lock", second] < at["live", first]


def test_a_launch_waits_longer_than_one_try_for_the_lock(pool, monkeypatch):
    # One try used to be all of it: the job was refused and lost its place.
    real, tries = fg.admission_lock, []

    def short(*args, **kw):
        tries.append(1)
        if len(tries) < 4:
            raise fg.AdmissionBusy("account admission busy; retry after the current launch")
        return real(*args, **kw)

    monkeypatch.setattr(fg, "admission_lock", short)
    _tk(pool.root, "a", 1)
    assert _st(pool.root, "--drain") == cli.OK
    assert len(tries) == 4 and pool.events("live") == ["a"]


def test_a_start_by_hand_does_not_pass_a_more_urgent_ticket(pool, capsys):
    toml = pool.root / "shantytown.toml"
    toml.write_text(toml.read_text().replace("max_agents = 4", "max_agents = 1"))
    _tk(pool.root, "p0", 0)
    hand = ("--ephemeral", "--job", "task", "--repo", "o/n", "--harness", "claude", "--item")
    assert _st(pool.root, *hand, "by-hand", "--priority", "2") == cli.OK
    assert "QUEUED" in capsys.readouterr().out and pool.events("live") == []
    # A slot is free and no job end will come: the line must be started here.
    assert pool.events("kick")
    assert _st(pool.root, "--drain") == cli.OK
    assert pool.events("live") == ["p0"]
    assert [t["item"] for t in eph.tickets(pool.root)] == ["by-hand"]


def test_a_more_urgent_start_by_hand_goes_ahead_of_the_queue(pool):
    _tk(pool.root, "p2", 2)
    assert _st(pool.root, "--ephemeral", "--job", "task", "--repo", "o/n", "--harness", "claude",
               "--item", "by-hand", "--priority", "0") == cli.OK
    assert pool.events("live") == ["by-hand"]


def test_a_refusal_for_another_reason_stays_visible(pool, monkeypatch, capsys):
    def admitted(a, card, *args, **kw):
        return cli._launch_refused(a, "no workspace for this job")
    monkeypatch.setattr(cli, "_launch_admitted", admitted)
    _tk(pool.root, "a", 1)
    assert _st(pool.root, "--drain") != cli.OK
    assert "refused: no workspace for this job" in capsys.readouterr().err
    (rec,) = eph.records(pool.root)
    assert rec["result"]["verdict"] == "failed"
    assert "no workspace for this job" in rec["result"]["summary"]


def test_a_harness_without_room_does_not_stop_the_other_one(pool, monkeypatch):
    from shantytown import codex_auth
    monkeypatch.setattr(codex_auth, "refusal", lambda root: "codex is signed out")
    _tk(pool.root, "codex-p0", 0, harness="codex")
    _tk(pool.root, "codex-p1", 1, harness="codex")
    _tk(pool.root, "claude-p2", 2)
    assert _st(pool.root, "--drain") == cli.OK
    assert pool.events("live") == ["claude-p2"]
    assert [t["item"] for t in eph.tickets(pool.root)] == ["codex-p0", "codex-p1"]


def test_one_drain_pass_scans_the_storage_once(pool, monkeypatch):
    from shantytown import fleet_storage
    scans = []
    monkeypatch.setattr(fleet_storage, "event", lambda *a, **k: scans.append(1))

    def admitted(a, card, *args, **kw):
        return cli._launch_refused(a, "no")
    monkeypatch.setattr(cli, "_launch_admitted", admitted)
    for item in ("a", "b", "c"):
        _tk(pool.root, item, 1)
    _st(pool.root, "--drain")
    assert len(eph.records(pool.root)) == 3 and scans == [1]
    # Outside a drain each job end still has its own pass.
    eph._storage_job_end(pool.root)
    assert scans == [1, 1]
