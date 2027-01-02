"""A job's result reaches its item although the board was away when it reported.

The board here is made up. It answers through the real Seeds adapter with the exit
code and the message that were measured while a board's reader was away."""
from __future__ import annotations

import json
import re
import subprocess
import time
from types import SimpleNamespace

import pytest

from shantytown import cli, ephemeral as eph, ephemeral_archive as archive, files, job_evidence
from shantytown import job_item_status as jis, pr_events, result_delivery as rd, seeds_plate
from shantytown.files import FilesTracker
from shantytown.sd import SdTracker, StoreProof
from shantytown.tmux import NullPanes

from test_ephemeral import NOW, _rec, _st, store  # noqa: F401

AWAY = "push read UNKNOWN: local transport or pinned input unavailable"
TEXT = "before -> after: the full text of the result, long enough to be told from any other"


class Board(SdTracker):
    """Rows in memory. `away_after` names the write after which reads fail."""

    def __init__(self):
        super().__init__(quipu="http://board.invalid", prefix="it")
        self._proof = StoreProof(location_source="--quipu", database_path=None, quipu_url=self.quipu,
                                 prefix="it", graph="urn:board")
        self._native_projection = False
        self.rows, self.away, self.away_after, self.drop = {}, False, None, None
        self.calls = []
        # Simulated time: what one call takes, and the one write that lands late.
        self.now, self.takes, self.late, self.landing, self.sent = None, 0, None, [], []
        # The host's clocks: how wrong its wall clock is, and when it started.
        self.wrong, self.booted, self.boot = 0, NOW - 1000, "boot-1"

    def clock(self):
        """The true time. No code under test can read it."""
        return time.time() if self.now is None else self.now

    def wall(self):
        return self.clock() + self.wrong

    def uptime(self):
        return self.clock() - self.booted

    def restart(self):
        self.booted, self.boot = self.now, f"{self.boot}x"

    def spend(self, seconds):
        if self.now is not None:
            self.now += seconds

    def put(self, name, **fields):
        self.rows[name] = dict(id=name, title="work", status="open", assignee=None, revision=1, priority=2,
                               issue_type="task", description="d", labels=[], comments=[], comments_total=0,
                               dependencies=[], parent=None) | fields
        return self.rows[name]

    def prove_store(self):
        return self._proof

    def _bd(self, *args):
        return self._bd_in(None, *args)

    def _bd_in(self, repo, *args, **kw):
        args = self._translate(args)
        verb = "comment" if args[:2] == ["comments", "add"] or args[:2] == ("comments", "add") else args[0]
        self.calls.append(verb)
        for due, land in [pair for pair in self.landing if pair[0] <= self.clock()]:
            self.landing.remove((due, land))
            land()
        if verb in ("create", "comment"):
            self.sent.append((verb, self.clock()))
            if self.late and self.late.verb == verb and self.late.key in str(args):
                return self.lose(args)
        self.spend(self.takes)
        if verb in ("show", "list", "comments", "ready") and self.away:
            return subprocess.CompletedProcess(args, 5, json.dumps({"error": {"code": "REFUSED", "message": AWAY}}),
                                               "sd: " + AWAY)
        if verb == self.drop:          # the answer and the write are both lost
            self.away = True
            raise subprocess.TimeoutExpired(["sd", *args], 60)
        code, out = getattr(self, "do_" + verb)(list(args[1:]))
        if verb == self.away_after:
            self.away, self.away_after = True, None
        return subprocess.CompletedProcess(args, code, json.dumps(out), "")

    def lose(self, args):
        """The write is sent `late.before` s into its command and lands 250 s later; no answer comes."""
        late, self.late = self.late, None
        values = list(args[1:])
        if late.verb == "comment":     # the caller deletes the file
            item, text = args[2], open(args[args.index("--file") + 1]).read()
            land = lambda: self.say(item, text)                      # noqa: E731
        else:
            land = lambda: self.do_create(values)                    # noqa: E731
        self.landing.append((self.now + late.before + 250, land))
        self.spend(late.before + late.silent)
        raise late.ends

    @staticmethod
    def flags(args):
        return {m[1]: m[2] for a in args if (m := re.match(r"--([a-z-]+)=(.*)", a, re.S))}

    def do_show(self, args):
        row = self.rows.get(args[0])
        if row is None:
            return 3, {"error": {"code": "NOT_FOUND"}}
        children = [dict(id=r["id"], status=r["status"], dependency_type="parent-child")
                    for r in self.rows.values() if r["parent"] == row["id"]]
        return 0, [dict(row, dependents=children, comments_total=len(row["comments"]))]

    def do_list(self, args):
        rows = [r for r in self.rows.values()
                if "--title-contains" not in args or args[args.index("--title-contains") + 1] in r["title"]]
        return 0, {"issues": rows, "has_more": False, "total": len(rows)}

    def do_ready(self, args):
        return 0, []

    def do_create(self, args):
        f = self.flags(args)
        name = f"{f['parent']}.{len(self.rows)}"
        self.put(name, title=args[0], parent=f["parent"], description=f["description"], status=f["status"])
        return 0, {"id": name}

    def do_update(self, args):
        row, f = self.rows[args[0]], self.flags(args)
        if int(f.get("if-revision", row["revision"])) != row["revision"]:
            return 4, {"error": {"code": "CONFLICT"}}
        for key in ("status", "assignee", "external-ref"):
            if key in f:
                row[key.replace("-", "_")] = f[key] or None
        if "transition-comment" in f:
            self.say(row["id"], f["transition-comment"])
        row["revision"] += 1
        return 0, [row]

    def do_comment(self, args):
        self.say(args[1], open(args[args.index("--file") + 1]).read())
        return 0, {"issue_id": args[1]}

    def do_comments(self, args):
        return 0, self.rows[args[1]]["comments"]

    def say(self, name, text):
        comments = self.rows[name]["comments"]
        comments.append({"id": len(comments) + 1, "text": text, "created_at": "2027-01-02T00:00:00Z"})

    def evidence(self):
        return [r for r in self.rows.values() if r["title"].startswith("Ephemeral run result")]

    def told(self, name="it-1"):
        """The result comments, without the one that settles the item."""
        return [c["text"] for c in self.rows[name]["comments"] if "Written by st when task job" not in c["text"]]


@pytest.fixture
def board(monkeypatch):
    made = Board()
    made.put("it-1")
    def tracker(a, default="files"):
        return made
    tracker.board = made
    monkeypatch.setattr(cli, "_tracker", tracker)
    real = {name: getattr(rd, name) for name in ("WRITE_GRACE_S", "CLAIM_LAG_S")}
    for name in real:
        monkeypatch.setattr(rd, name, 0)
    clock = SimpleNamespace(time=made.wall, monotonic=made.clock, CLOCK_BOOTTIME=7,
                            clock_gettime=lambda which: made.uptime())
    monkeypatch.setattr(rd, "time", clock)
    monkeypatch.setattr(job_evidence, "time", clock)
    monkeypatch.setattr(job_evidence, "boot_id", lambda: made.boot, raising=False)
    made.grace = lambda: [monkeypatch.setattr(rd, name, value) for name, value in real.items()]
    return made


def writer(root):
    args = SimpleNamespace(root=root)
    return cli._spawn_result_evidence(args), lambda name: cli._spawn_item_comment(args, actor=name)


def at(now):
    """Set the simulated clock, which then runs by what the board's calls take."""
    board = getattr(cli._tracker, "board", None)
    if board:
        board.now = now
    return board


def sent(state, at=NOW, **fields):
    """The receipt of a write that was sent at `at`, on the boot that the board starts with."""
    return dict(state=state, kind="child", at=at, boot="boot-1", up=at - NOW + 1000, **fields)


def tick(root, *, now=NOW + 1, clock=None):
    """The problems of one pass. What it only put off is in `board.planned`."""
    board = at(now)
    create, comment_of = writer(root)
    board.planned, problems = rd.retry(root, create, comment_of, clock=clock or board.clock)
    return problems


def by_hand(root, name, *, now=NOW + 1, **kw):
    at(now)
    create, comment_of = writer(root)
    return rd.settle(root, name, writer=create, comment=comment_of(name), by_hand=True, **kw)


def ended(root, *, old=False, receipt=None, summary=TEXT, cause="report", **fields):
    """An ended job. `old`: it ended under a version that asked for no delivery."""
    rec = _rec(root, **fields)
    at(NOW)
    rec = eph.record_result(root, rec["name"], "done", summary, cause, NOW)
    if old:
        rec.pop("evidence_delivery")
    if receipt is not None:
        rec["report_evidence"] = dict(receipt)
    rec["state"] = eph.DONE
    eph.write(root, rec)
    return rec


def receipt_of(root, rec):
    return eph.read(root, rec["name"]).get("report_evidence")


# --- the report, the gap and the tick ------------------------------------------

@pytest.mark.parametrize("job, verdict, extra", [
    ("task", "done", ("--item-outcome", "completes")), ("task", "blocked", ()),
    ("review", "request-changes", ("--head", "a" * 40)),
])
@pytest.mark.parametrize("gap", ["before the read", "create", "comment"])
def test_a_report_in_a_gap_ends_with_one_evidence_item_and_one_comment(
        store, board, monkeypatch, capsys, job, verdict, extra, gap):
    root, panes, _ = store
    monkeypatch.setattr(cli, "_spawn_post_review_comment", lambda *a, **k: ("", ""))
    monkeypatch.setattr(cli, "_spawn_request_changes", lambda *a, **k: ([], ""))
    monkeypatch.setattr(eph, "detached_teardown", lambda *a: None)
    monkeypatch.setattr(jis, "SETTLE_GRACE_S", 0)
    assert _st(root, "--ephemeral", "--job", job, "--item", "it-1", "--harness", "claude", "--repo", "o/n",
               *(("--pr", "3") if job == "review" else ())) == cli.OK
    [rec] = eph.records(root)
    for field in ("review_scope", "review_bar", "tagged_followups"):
        rec.pop(field, None)
    eph.write(root, rec)
    if gap == "before the read":
        board.away = True
    else:
        board.away_after = gap
    with monkeypatch.context() as inside:
        inside.setenv("SHANTY_AGENT", rec["name"])
        inside.setattr(panes, "verified_actor", rec["name"])
        inside.chdir(rec["workspace"])
        _st(root, "--report", "--verdict", verdict, "--summary", TEXT, *extra)
    assert board.away, "the gap never began, so this proves nothing"
    before = receipt_of(root, rec)
    assert before["state"] == ("not-written" if gap == "before the read" else "unknown")
    assert len(board.evidence()) == (gap != "before the read")
    # The tick of a board that is still away changes nothing on it.
    _st(root, "--reap")
    assert len(board.evidence()) == (gap != "before the read") and receipt_of(root, rec) == before
    board.away = False
    for _ in range(3):
        _st(root, "--reap")
        [child] = board.evidence()
        assert TEXT in child["description"] and (child["parent"], child["status"]) == ("it-1", "closed")
        [told] = board.told()
        assert told.startswith(f"Ephemeral {job}: ") and told.endswith(f"Evidence: {child['id']}.")
    assert receipt_of(root, rec)["state"] == "posted" and receipt_of(root, rec)["item"] == child["id"]
    if job == "task":
        [closing] = [c["text"] for c in board.rows["it-1"]["comments"] if c["text"] not in board.told()]
        assert child["id"] in closing
        assert board.rows["it-1"]["status"] == ("closed" if verdict == "done" else "open")


def test_an_item_that_its_own_job_closed_in_the_gap_still_gets_the_result(tmp_path, board):
    rec = ended(tmp_path, receipt=dict(state="not-written", kind="child", at=NOW))
    board.rows["it-1"]["status"] = "closed"
    assert tick(tmp_path) == []
    assert len(board.evidence()) == len(board.told()) == 1
    assert receipt_of(tmp_path, rec)["state"] == "posted"


@pytest.mark.parametrize("state, wait", [("unknown", 300), ("creating", 420), ("posting", 420), (None, 300)])
def test_an_unanswered_write_waits_until_it_can_no_longer_land(tmp_path, board, state, wait):
    board.grace()
    rec = ended(tmp_path, receipt=state and sent(state))
    assert tick(tmp_path, now=NOW + wait - 1) == [] and board.calls == []
    if state:
        assert by_hand(tmp_path, rec["name"], now=NOW + wait - 1)[0] == rd.WAIT and not board.evidence()
    assert tick(tmp_path, now=NOW + wait + 1) == []
    assert len(board.evidence()) == len(board.told()) == 1


@pytest.mark.parametrize("state, wait", [("unknown", 300), ("creating", 420), ("posting", 420)])
@pytest.mark.parametrize("hand", [True, False])
@pytest.mark.parametrize("known", [{}, dict(at=NOW), dict(at=NOW, boot="boot-1", up="?"), dict(at=True, up=1.0)])
def test_a_receipt_without_both_clocks_waits_the_full_time_from_its_first_look(
        tmp_path, board, state, wait, hand, known):
    """Its age by the wall clock proves nothing: a week may be one wrong step of that clock."""
    board.grace()
    rec = ended(tmp_path, old=hand, receipt=dict(state=state, kind="child", **known))
    first = NOW + 8 * 86400                 # also past the time after which a failure is left to a person

    def look(now, **kw):
        return (by_hand(tmp_path, rec["name"], now=now, **kw)[0] if hand else tick(tmp_path, now=now))
    if hand:
        was = receipt_of(tmp_path, rec)
        assert look(first - 500, dry_run=True) == rd.WAIT and receipt_of(tmp_path, rec) == was
    if hand:
        assert look(first) == rd.WAIT
    else:
        assert look(first) == [] and "can still land" in board.planned[0]
    assert receipt_of(tmp_path, rec)["at"] == first and receipt_of(tmp_path, rec)["state"] == state
    assert look(first + wait - 1) == (rd.WAIT if hand else []) and not board.sent
    assert look(first + wait) == (rd.POSTED if hand else [])
    assert receipt_of(tmp_path, rec)["state"] == "posted"
    exactly_once(board, [rec])


def test_a_lost_create_and_a_lost_comment_are_never_sent_blindly(tmp_path, board):
    board.grace()
    rec = ended(tmp_path, receipt=dict(state="not-written", kind="child"))
    board.takes, board.drop = 7, "create"
    [problem] = tick(tmp_path, now=NOW + 1)
    assert "TimeoutExpired after 60 s" in problem and TEXT not in problem
    lost = receipt_of(tmp_path, rec)
    # The time of the write, not of the pass that made three reads before it.
    assert lost["state"] == "unknown" and lost["at"] >= board.sent[-1][1] > NOW + 20
    board.drop, board.away = "comment", False
    assert tick(tmp_path, now=lost["at"] + 299) == [] and not board.evidence()
    tick(tmp_path, now=lost["at"] + 300)
    lost = receipt_of(tmp_path, rec)
    assert lost["state"] == "unknown" and len(board.evidence()) == 1
    assert lost["at"] >= board.sent[-1][1]
    board.drop, board.away = None, False
    assert tick(tmp_path, now=lost["at"] + 299) == [] and not board.told()
    assert tick(tmp_path, now=lost["at"] + 300) == []
    assert len(board.evidence()) == len(board.told()) == 1


# --- a slow board: writes that land late, and the time of one pass ---------------------

def queue(root, board, count):
    """`count` undelivered jobs, each with its own item, in the order a pass takes them."""
    for n in range(1, count + 1):
        board.put(f"it-{n}")
        ended(root, item=f"it-{n}", receipt=dict(state="not-written", kind="child"))
    return eph.records(root)


def run_until_posted(root, board, *, every=None):
    """Tend passes until all is posted. `every`: seconds between two starts, else back to back."""
    took, start = [], NOW + 1
    for _ in range(200):
        tick(root, now=start)
        took.append(board.now - start)
        if all(receipt_of(root, rec)["state"] == "posted" for rec in eph.records(root)):
            return took
        start = start + every if every else board.now + 10
    raise AssertionError("the results never arrived")


def exactly_once(board, jobs):
    board.spend(1000)
    board._bd("list")               # whatever is still on its way lands now
    assert not board.landing
    parents = [child["parent"] for child in board.evidence()]
    assert sorted(parents) == sorted(rec["item"] for rec in jobs)
    assert [len(board.told(rec["item"])) for rec in jobs] == [1] * len(jobs)
    assert [verb for verb, _ in board.sent].count("create") == len(jobs)
    assert [verb for verb, _ in board.sent].count("comment") == len(jobs)


TIMEOUT = subprocess.TimeoutExpired(["sd"], 30)


@pytest.mark.parametrize("every", [None, 300])
@pytest.mark.parametrize("verb", ["create", "comment"])
@pytest.mark.parametrize("takes, count", [(7, 1), (7, 2), (20, 1), (20, 2)])
@pytest.mark.parametrize("ends, before, silent", [
    (TIMEOUT, 0, 0),                # the answer is lost at once
    (TIMEOUT, 0, 30),
    (KeyboardInterrupt(), 50, 0),   # the process dies; its claim is older than the reads and the sending
])
def test_a_write_that_lands_after_250_s_is_never_sent_twice(
        tmp_path, board, every, verb, takes, count, ends, before, silent):
    board.grace()
    jobs = queue(tmp_path, board, count)
    board.takes = takes
    board.late = SimpleNamespace(verb=verb, key=jobs[-1]["item"] if verb == "comment" else jobs[-1]["name"],
                                 ends=ends, before=before, silent=silent)
    try:
        run_until_posted(tmp_path, board, every=every)
    except KeyboardInterrupt:
        for _ in range(60):
            tick(tmp_path, now=board.now + 10)
    assert board.late is None, "the late write never happened, so this proves nothing"
    exactly_once(board, jobs)
    assert all(receipt_of(tmp_path, rec)["state"] == "posted" for rec in jobs)


@pytest.mark.parametrize("takes", [0, 7, 20, 29, 40])
def test_a_pass_keeps_its_time_inside_one_job_too(tmp_path, board, takes):
    """After the limit no step starts. Only the first job may make one write after its
    look, because a board whose look alone takes the whole time would get nothing."""
    board.grace()
    jobs = queue(tmp_path, board, 4)
    board.takes = takes
    took = run_until_posted(tmp_path, board, every=300)
    look = write = 3 * takes
    assert max(took) <= (rd.RETRY_BUDGET_S if takes < 8 else max(rd.RETRY_BUDGET_S, look) + write)
    assert len(took) == 1 if not takes else len(took) <= 2 * len(jobs)
    exactly_once(board, jobs)


@pytest.mark.parametrize("gap", ["before the create", "between create and comment"])
def test_a_job_that_was_cut_off_goes_on_in_the_very_next_pass(tmp_path, board, gap):
    board.grace()
    jobs = queue(tmp_path, board, 2)
    cut = jobs[1] if gap == "before the create" else jobs[0]
    say = board.say
    if gap == "before the create":          # the board becomes slow after the first job
        board.say = lambda *args: (say(*args), setattr(board, "takes", 30))
    else:
        board.takes = 20
    assert tick(tmp_path, now=NOW + 1) == []
    assert [p for p in board.planned if p.startswith(cut["name"]) and "next pass" in p]
    assert receipt_of(tmp_path, cut)["state"] == ("not-written" if gap == "before the create" else "created")
    assert not board.told(cut["item"])
    board.say, board.takes = say, 7
    tick(tmp_path, now=board.now + 1)          # far sooner than an unanswered write would wait
    assert receipt_of(tmp_path, cut)["state"] == "posted" and len(board.told(cut["item"])) == 1
    run_until_posted(tmp_path, board)
    exactly_once(board, jobs)


def reap(root):
    return cli._spawn_reap(cli._parse_args(["--root", str(root), "agent", "spawn", "--reap"]), quiet=True)


@pytest.fixture
def quiet_host(tmp_path, monkeypatch):
    """A whole reap pass that reads no pane and starts no drain."""
    (tmp_path / "crew").mkdir()
    monkeypatch.setattr(cli, "_panes", lambda _a: NullPanes(live=set()))
    monkeypatch.setattr(eph, "kick_drain", lambda *a, **k: None)


def test_a_planned_wait_is_named_by_every_pass_and_is_no_fault_of_the_cleanup(
        tmp_path, board, quiet_host, capsys):
    """Exit 2 is for the pass in which the write got no answer, not for the minutes after it."""
    board.grace()
    [rec] = queue(tmp_path, board, 1)
    board.now, board.drop = NOW + 1, "create"
    assert reap(tmp_path) == cli.CANNOT_TELL
    assert "TimeoutExpired" in capsys.readouterr().err
    board.drop, board.away = None, False
    for _ in range(3):
        board.spend(60)
        assert reap(tmp_path) == cli.OK
        [said] = [x for x in capsys.readouterr().err.splitlines() if rec["name"] in x]
        assert "not proven on item it-1" in said and "can still land" in said and not board.evidence()
    board.spend(300)
    assert reap(tmp_path) == cli.OK and rec["name"] not in capsys.readouterr().err
    assert len(board.evidence()) == len(board.told()) == 1


def test_a_pass_that_used_up_its_time_names_what_is_left_and_is_no_fault(
        tmp_path, board, quiet_host, monkeypatch, capsys):
    board.grace()
    monkeypatch.setitem(rd.retry.__kwdefaults__, "clock", board.clock)
    jobs = queue(tmp_path, board, 4)
    board.now, board.takes = NOW + 1, 20
    assert reap(tmp_path) == cli.OK
    err = capsys.readouterr().err
    assert f"{jobs[0]['name']}: result not proven on item {jobs[0]['item']}" in err and "the next pass adds its link" in err
    assert "results not tried in this pass: 3; the next pass goes on" in err


def test_a_planned_wait_does_not_hide_a_result_that_could_not_be_proven(
        tmp_path, board, quiet_host, capsys):
    board.grace()
    waits, fails = queue(tmp_path, board, 2)
    eph.write(tmp_path, dict(waits, report_evidence=sent("unknown")))
    gone = board.rows.pop(fails["item"])
    board.now = NOW + 1
    assert reap(tmp_path) == cli.CANNOT_TELL
    err = capsys.readouterr().err
    assert f"{waits['name']}: result not proven on item {waits['item']}: an unanswered write" in err
    assert f"{fails['name']}: result not proven on item {fails['item']}: the board could not be read" in err
    board.rows[fails["item"]] = gone
    board.spend(400)
    assert reap(tmp_path) == cli.OK
    exactly_once(board, [waits, fails])


# --- a wall clock that steps, and a host that restarts, in the middle of the wait ---------

DIED = KeyboardInterrupt()


def lose_one(root, board, lost, ends):
    """One job with one unanswered write that lands 250 s after it was sent."""
    board.grace()
    [job] = queue(root, board, 1)
    if lost == "link":                       # the child is there already; only the link is sent
        child(board, job)
    board.takes = 1
    board.late = SimpleNamespace(verb="create" if lost == "create" else "comment", ends=ends, before=0,
                                 silent=0 if ends is DIED else 30,
                                 key=job["name"] if lost == "create" else job["item"])
    try:
        tick(root, now=NOW + 1)
    except KeyboardInterrupt:
        pass
    assert board.late is None and receipt_of(root, job)["state"] != "posted"
    return job


def go_on(root, board, job, hand):
    """A try every 10 s. Returns how long after the write was sent the result was proven."""
    _, began = board.sent[-1]
    for _ in range(200):
        now = board.now + 10
        by_hand(root, job["name"], now=now) if hand else tick(root, now=now)
        if receipt_of(root, job)["state"] == "posted":
            return board.now - began
    raise AssertionError("the result never arrived")


def once(board, job, lost):
    board.spend(1000)
    board._bd("list")
    assert not board.landing and len(board.evidence()) == len(board.told(job["item"])) == 1
    assert [verb for verb, _ in board.sent] == (["comment"] if lost == "link" else ["create", "comment"])


@pytest.mark.parametrize("hand", [False, True])
@pytest.mark.parametrize("ends", [TIMEOUT, DIED])
@pytest.mark.parametrize("lost", ["create", "comment", "link"])
@pytest.mark.parametrize("step", [0, 30, 120, 200, 600, 30 * 86400, -30, -200, -600, -30 * 86400])
def test_a_step_of_the_wall_clock_neither_doubles_nor_loses_a_write(
        tmp_path, board, step, lost, ends, hand):
    job = lose_one(tmp_path, board, lost, ends)
    board.spend(30)
    board.wrong = step
    took = go_on(tmp_path, board, job, hand)
    once(board, job, lost)
    # A step back may add to the wait, but never more than the wait itself.
    assert took < (420 if ends is DIED else 330) * (2 if step < 0 else 1) + 60


@pytest.mark.parametrize("hand", [False, True])
@pytest.mark.parametrize("ends", [TIMEOUT, DIED])
@pytest.mark.parametrize("lost", ["create", "comment", "link"])
@pytest.mark.parametrize("step", [0, 600, -600])
@pytest.mark.parametrize("before", [10, 10 ** 6])
def test_a_restart_in_the_wait_counts_at_most_the_new_uptime(
        tmp_path, board, before, step, lost, ends, hand):
    """`before`: the uptime at the start, shorter and longer than what the new boot reaches."""
    board.booted = NOW - before
    job = lose_one(tmp_path, board, lost, ends)
    board.spend(60)
    board.restart()
    board.wrong = step
    took = go_on(tmp_path, board, job, hand)
    once(board, job, lost)
    # A try by hand always looks, so it finds the write as soon as that has landed.
    assert took > (250 if hand else 300) and took < (420 if ends is DIED else 330) * (2 if step < 0 else 1) + 150


@pytest.mark.parametrize("since, now, passed", [
    (("a", 100, 1000), ("a", 150, 1050), 50),
    (("a", 100, 1000), ("a", 150, 1650), 50),           # the wall clock went forward
    (("a", 100, 1000), ("a", 150, 1020), 20),           # back, but not behind the start
    (("a", 100, 1000), ("a", 150, 400), 50),            # back behind it: that measures nothing
    (("a", 100, 1000), ("b", 30, 9000), 30),            # restarted
    (("a", 100, 1000), ("b", 900, 9000), 900),
    (("a", 100, 1000), ("b", 900, 1200), 200),
    ((None, 100, 1000), ("b", 900, 9000), 800),         # unknown boot: the smaller of the two cases
    (("a", 100, 1000), (None, 900, 9000), 800),
    ((None, 100, 1000), (None, 30, 9000), 30),
])
def test_the_wait_counts_the_smaller_time(since, now, passed):
    since, now = (dict(zip(("boot", "up", "at"), row)) for row in (since, now))
    assert job_evidence.waited(since, now) == passed


@pytest.mark.parametrize("field", ["at", "up"])
@pytest.mark.parametrize("value", [None, True, "5", float("nan"), float("inf"), []])
def test_a_time_that_is_no_number_measures_nothing(field, value):
    now = dict(boot="a", up=5, at=5)
    assert job_evidence.waited(dict(now, **{field: value}), now) is None
    assert job_evidence.waited({k: v for k, v in now.items() if k != field}, now) is None


def test_the_real_clocks_of_this_host():
    first = job_evidence.moment()
    assert 0 <= job_evidence.waited(first, job_evidence.moment()) < 60
    assert first["up"] > 0 and json.loads(json.dumps(first)) == first


def test_the_time_limit_alone_never_leaves_a_job_to_a_person(tmp_path, board):
    jobs = queue(tmp_path, board, 1)
    board.takes = 40
    assert tick(tmp_path, now=NOW + rd.GIVE_UP_S + 1) == []
    [cut] = board.planned
    assert "next pass" in cut and "left to a person" not in cut
    assert tick(tmp_path, now=board.now + 1) == board.planned == []
    exactly_once(board, jobs)


def test_a_refused_create_was_not_sent(tmp_path, board, monkeypatch):
    rec = ended(tmp_path, receipt=dict(state="not-written", kind="child"))
    with monkeypatch.context() as refused:
        refused.setattr(Board, "do_create", lambda self, args: (5, {}))
        assert "CreateRefused" in tick(tmp_path)[0]
    assert receipt_of(tmp_path, rec)["state"] == "not-written"
    assert tick(tmp_path) == [] and len(board.evidence()) == 1


def test_a_comment_that_was_never_sent_is_sent_by_a_repeat_without_a_wait(tmp_path, board):
    rec = ended(tmp_path)
    create, comment_of = writer(tmp_path)
    board.away_after = "create"
    real, board.get = board.get, lambda key: SimpleNamespace(     # the read-back of the child alone answers
        id=key, status="closed", description=board.rows[key]["description"]) if board.away and key != "it-1" else real(key)
    with pytest.raises(job_evidence.NotWritten):
        job_evidence.deliver(tmp_path, rec["name"], create=create, comment=comment_of(rec["name"]))
    assert receipt_of(tmp_path, rec)["state"] == "created" and not board.told()
    board.away = False
    job_evidence.deliver(tmp_path, rec["name"], create=create, comment=comment_of(rec["name"]))
    assert len(board.evidence()) == len(board.told()) == 1


def test_a_receipt_that_changes_during_the_look_stops_the_write(tmp_path, board):
    rec = ended(tmp_path, receipt=dict(state="not-written", kind="child"))
    create, comment_of = writer(tmp_path)
    look = create.look

    def raced(*args):
        seen = look(*args)
        current = eph.read(tmp_path, rec["name"])
        current["report_evidence"] = dict(state="creating", kind="child", at=NOW)
        eph.write(tmp_path, current)
        return seen
    create.look = raced
    with pytest.raises(eph.Refused, match="changed meanwhile"):
        rd.settle(tmp_path, rec["name"], writer=create, comment=comment_of(rec["name"]))
    assert not board.evidence()


# --- who the tick delivers -------------------------------------------------------

def test_the_tick_sends_no_old_case(tmp_path, board):
    for state in ("unknown", "creating", "created", None):
        ended(tmp_path, old=True, receipt=state and dict(state=state, kind="child", at=NOW))
    assert tick(tmp_path) == [] and board.calls == []


def test_the_tick_has_a_limit_and_serves_the_longest_waiting_first(tmp_path, board):
    board.away = True
    names = {ended(tmp_path, receipt=dict(state="not-written", kind="child"))["name"]
             for _ in range(rd.RETRY_LIMIT + 3)}
    first = tick(tmp_path, now=NOW + 10)
    assert len(first) == rd.RETRY_LIMIT
    second = {p.split(":")[0] for p in tick(tmp_path, now=NOW + 20)}
    assert names - {p.split(":")[0] for p in first} <= second
    clock = iter([0, 0, rd.RETRY_BUDGET_S])
    assert len(tick(tmp_path, now=NOW + 30, clock=lambda: next(clock))) == 1


def test_the_tick_gives_up_at_last_and_the_list_keeps_the_job(tmp_path, board):
    rec = ended(tmp_path, receipt=dict(state="not-written", kind="child"))
    del board.rows["it-1"]
    assert "left to a person" not in tick(tmp_path, now=NOW + 60)[0]
    assert "left to a person" in tick(tmp_path, now=NOW + rd.GIVE_UP_S + 1)[0]
    assert tick(tmp_path, now=NOW + rd.GIVE_UP_S + 2) == []
    assert [row["job"] for row in rd.listing(tmp_path, writer(tmp_path)[0].look)] == [rec["name"]]


def test_alert_jobs_keep_the_stricter_rule(tmp_path, board):
    rec = _rec(tmp_path, job="triage", request_id="e" * 64)
    assert job_evidence.requires_alert_evidence(rec)
    rec = eph.record_result(tmp_path, rec["name"], "done", TEXT, "report", NOW)
    assert "evidence_delivery" not in rec

    def unsent(*a):
        raise job_evidence.NotWritten(LookupError("away"))
    with pytest.raises(job_evidence.NotWritten):
        job_evidence.write_child(tmp_path, rec["name"], rec, unsent, was=None, alert=True)
    assert receipt_of(tmp_path, rec)["state"] == "unknown"
    assert tick(tmp_path) == []
    with pytest.raises(eph.Refused, match="alert job"):
        by_hand(tmp_path, rec["name"])
    assert not board.evidence()


def test_a_record_stays_hot_until_its_result_is_delivered(tmp_path, board, monkeypatch):
    monkeypatch.setattr(archive, "result_event_delivered", lambda *a: True)
    rec = ended(tmp_path, receipt=dict(state="not-written", kind="child"))
    rec["item_status"] = {}
    eph.write(tmp_path, rec)
    later = NOW + archive.ARCHIVE_AFTER_S * 2
    assert archive.keep_reason(tmp_path, eph.read(tmp_path, rec["name"]), later) == "result evidence not delivered"
    tick(tmp_path)
    assert archive.keep_reason(tmp_path, eph.read(tmp_path, rec["name"]), later) != "result evidence not delivered"


def test_one_ending_asks_for_the_delivery_and_for_the_review_of_its_draft(tmp_path, board, monkeypatch):
    """Two features record their request in the same write, and each keeps the record hot."""
    from shantytown import review_handoff
    monkeypatch.setattr(archive, "result_event_delivered", lambda *a: True)
    monkeypatch.setattr(review_handoff, "enabled", lambda root: True)
    monkeypatch.setattr(review_handoff, "binding", lambda rec: {"repo": "o/n"})
    rec = ended(tmp_path, receipt=dict(state="not-written", kind="child"))
    assert review_handoff.open_(rec) and job_evidence.delivery_pending(rec)
    rec["item_status"] = {}
    eph.write(tmp_path, rec)

    def kept():
        return archive.keep_reason(tmp_path, eph.read(tmp_path, rec["name"]), NOW + archive.ARCHIVE_AFTER_S * 2)
    assert kept() == "review handoff pending"
    rec[review_handoff.FIELD]["state"] = review_handoff.ADMITTED
    eph.write(tmp_path, rec)
    assert kept() == "result evidence not delivered"
    assert tick(tmp_path) == [] and kept() not in ("review handoff pending", "result evidence not delivered")


# --- the old cases, by name ---------------------------------------------------------

def child(board, rec, name="it-1.9", **fields):
    board.put(name, **dict(dict(title=job_evidence.title(rec), parent="it-1", status="closed",
                                description=eph.report_text(rec)), **fields))
    return name


def rows(root):
    return {row["job"]: row for row in rd.listing(root, writer(root)[0].look)}


def nothing_written(board):
    return not {"create", "comment", "update"} & set(board.calls)


@pytest.mark.parametrize("case", ["missing", "child", "linked", "text", "start", "closed", "two", "open-child",
                                  "stray", "lost-child", "away"])
def test_an_old_case_is_listed_and_delivered_at_most_once(tmp_path, board, case):
    rec = ended(tmp_path, old=True, receipt=dict(state="unknown", kind="child", error="LookupError")
                | ({"item": "it-1.7"} if case == "lost-child" else {}), summary=TEXT + " and more" * 20)
    if case in ("child", "linked", "two", "open-child", "stray"):
        child(board, rec, **{"open-child": dict(status="open"), "stray": dict(parent="it-2")}.get(case, {}))
    if case == "two":
        child(board, rec, "it-1.8")
    if case == "linked":
        board.say("it-1", "Posted by hand, see it-1.9.")
    if case == "text":
        board.say("it-1", "Result, by hand:\n" + rec["result"]["summary"].replace(" ", "\n"))
    if case == "start":
        board.say("it-1", TEXT + " (shortened)")
    board.rows["it-1"]["status"] = "closed" if case == "closed" else "open"
    board.away = case == "away"
    row = rows(tmp_path)[rec["name"]]
    assert row["answer"] == dict(missing="missing", closed="missing", child="child", linked="child",
                                 text="comment", start="comment").get(case, "UNKNOWN")
    assert row["item_state"] == ("UNKNOWN" if case == "away" else "closed" if case == "closed" else "open")
    assert row["verdict"] == "done" and rec["name"] in rd.line(row)
    assert nothing_written(board) and receipt_of(tmp_path, rec)["state"] == "unknown"

    was = json.dumps([board.rows, eph.read(tmp_path, rec["name"])])
    assert by_hand(tmp_path, rec["name"], dry_run=True)[0] in (rd.WOULD, rd.REFUSED, rd.UNKNOWN)
    assert json.dumps([board.rows, eph.read(tmp_path, rec["name"])]) == was

    for _ in range(2):
        state, why = by_hand(tmp_path, rec["name"])
        if case in ("missing", "child", "linked"):
            assert state == rd.POSTED and receipt_of(tmp_path, rec)["state"] == "posted"
            assert len(board.evidence()) == len(board.told()) == 1
            assert board.evidence()[0]["id"] in board.told()[0]
        else:
            assert state == (rd.UNKNOWN if case == "away" else rd.REFUSED) and why
            assert nothing_written(board)
            assert json.dumps([board.rows, eph.read(tmp_path, rec["name"])]) == was
    assert board.calls.count("comment") == (case in ("missing", "child"))
    assert rows(tmp_path) == {} or state != rd.POSTED


def test_a_closed_item_whose_evidence_is_complete_only_gets_its_receipt(tmp_path, board):
    rec = ended(tmp_path, old=True, receipt=dict(state="unknown", kind="child"))
    board.say("it-1", f"Evidence: {child(board, rec)}")
    board.rows["it-1"]["status"] = "closed"
    assert by_hand(tmp_path, rec["name"])[0] == rd.POSTED and nothing_written(board)


@pytest.mark.parametrize("gap", ["create", "comment"])
def test_the_board_goes_away_in_the_middle_of_a_delivery_by_hand(tmp_path, board, gap):
    rec = ended(tmp_path, old=True)
    board.away_after = gap
    assert by_hand(tmp_path, rec["name"])[0] == rd.UNKNOWN
    assert by_hand(tmp_path, rec["name"])[0] == rd.UNKNOWN          # still away
    board.away = False
    assert by_hand(tmp_path, rec["name"])[0] == by_hand(tmp_path, rec["name"])[0] == rd.POSTED
    assert len(board.evidence()) == len(board.told()) == 1


def test_an_incomplete_comment_list_is_unknown_and_never_missing(tmp_path, board, monkeypatch):
    rec = ended(tmp_path, old=True)
    real = Board.do_show
    monkeypatch.setattr(Board, "do_show", lambda self, args: (
        0, [dict(real(self, args)[1][0], comments_total=7)]))
    assert rows(tmp_path)[rec["name"]]["answer"] == "UNKNOWN"
    assert by_hand(tmp_path, rec["name"])[0] == rd.UNKNOWN and nothing_written(board)


def test_words_that_say_nothing_about_this_job_are_not_its_result(tmp_path, board):
    """st quotes a summary in its closing comment, and words an ending the same each time."""
    short = ended(tmp_path, old=True, summary="ok")
    idle = ended(tmp_path, old=True, summary="ended by st (idle timeout) after a long time without a turn", cause="idle timeout")
    quoted = ended(tmp_path, old=True)
    board.say("it-1", "ok, looked at it")
    board.say("it-1", idle["result"]["summary"])
    board.say("it-1", f"Not finished: the job reported blocked: {TEXT}\n{jis.marker(quoted)}")
    assert {row["answer"] for row in rows(tmp_path).values()} == {"missing"}
    board.say("it-1", f"{idle['name']}: {idle['result']['summary']}")
    board.say("it-1", f"{short['name']} said ok")
    found = rows(tmp_path)
    assert found[idle["name"]]["answer"] == found[short["name"]]["answer"] == "comment"


def test_the_list_stops_asking_a_board_that_does_not_answer(tmp_path, board):
    for n in range(rd.SILENT + 2):
        board.put(f"it-{n}")
        ended(tmp_path, old=True, item=f"it-{n}")
    board.away = True
    found = rows(tmp_path)
    assert {row["answer"] for row in found.values()} == {"UNKNOWN"} and len(found) == rd.SILENT + 2
    assert board.calls.count("show") == rd.SILENT
    assert sum("not read" in row["why"] for row in found.values()) == 2


def test_the_two_commands(store, board, capsys):
    root, _, _ = store
    assert _st(root, "--undelivered-results") == cli.OK and "every ended job" in capsys.readouterr().out
    rec = ended(root, old=True)
    assert _st(root, "--undelivered-results") == cli.OK
    assert f"{rec['name']}" in (out := capsys.readouterr().out) and "missing" in out
    assert _st(root, "--deliver-result", rec["name"], "--dry-run") == cli.OK and not board.evidence()
    assert _st(root, "--deliver-result", rec["name"]) == cli.OK and len(board.evidence()) == 1
    assert _st(root, "--deliver-result", "eph-task-ffffff") == cli.REFUSED
    other = ended(root, old=True)
    board.away = True
    assert _st(root, "--undelivered-results") == cli.CANNOT_TELL
    assert _st(root, "--deliver-result", other["name"]) == cli.CANNOT_TELL
    board.away, board.rows["it-1"]["status"] = False, "closed"
    assert _st(root, "--deliver-result", other["name"]) == cli.REFUSED


def test_a_job_that_was_queued_again_has_no_result_of_its_own(tmp_path, board):
    rec = ended(tmp_path)
    rec["result"] = dict(verdict="failed", cause="launch requeued", summary="Requeued", at=NOW)
    eph.write(tmp_path, rec)
    assert rows(tmp_path) == {}
    with pytest.raises(eph.Refused, match="queued again"):
        by_hand(tmp_path, rec["name"])


def test_the_files_tracker_delivers_too(tmp_path, monkeypatch):
    tracker = FilesTracker(tmp_path / "items")
    parent = tracker.create("Work")
    monkeypatch.setattr(cli, "_tracker", lambda a: tracker)
    rec = ended(tmp_path, old=True, item=parent.id)
    assert by_hand(tmp_path, rec["name"])[0] == by_hand(tmp_path, rec["name"])[0] == rd.POSTED
    [found] = files.run_results(tracker, job_evidence.title(rec)).exact()
    assert found["parent"] == parent.id and found["status"] == "closed"
    assert len(json.loads(tracker._path(parent.id).read_text())["comments"]) == 1


# --- the exact read on a shared board ------------------------------------------------

SEEDS = "https://seeds.local/"
PROOF = SimpleNamespace(graph=SEEDS + "project/x", quipu_url="http://quipu.invalid")
PARENT = dict(kind="parent", item=None, parent=None, status=None, text=None)
RESULT = dict(kind="result", item=SEEDS + "item/it-1.2", parent=SEEDS + "item/it-1", status="closed", text="t")


def test_the_shared_read_is_by_the_exact_title_and_shows_the_parent(monkeypatch):
    asked = []
    monkeypatch.setattr(seeds_plate, "_query", lambda proof, text, timeout: (
        asked.append(text), {"rows": [PARENT, RESULT]})[1])
    assert seeds_plate.run_results(PROOF, "it-1", "Ephemeral run result: x").exact() == [
        dict(id="it-1.2", parent="it-1", status="closed", text="t")]
    assert 'name> "Ephemeral run result: x" ' in asked[0] and "#seeds-ephemeral" in asked[0]


@pytest.mark.parametrize("answer", [
    [], [RESULT], [PARENT, PARENT], [PARENT, dict(RESULT, item="https://elsewhere/1")],
    [PARENT, dict(RESULT, kind="?")], [PARENT, *[RESULT] * 99],
])
def test_an_odd_or_cut_answer_is_never_none(monkeypatch, answer):
    monkeypatch.setattr(seeds_plate, "_query", lambda *a: {"rows": answer})
    with pytest.raises(ValueError):
        seeds_plate.run_results(PROOF, "it-1", "Ephemeral run result: x")


# --- what readers are told -------------------------------------------------------------

@pytest.mark.parametrize("state", ["unknown", "not-written", "creating", None])
def test_a_closing_comment_without_a_link_names_the_ledger(tmp_path, board, state):
    rec = _rec(tmp_path, item_status={"claim": {"state": "done"}}, item_statement={"outcome": "completes"},
               report_evidence=state and dict(state=state, kind="child"))
    board.rows["it-1"].update(status="in_progress", assignee=rec["name"])
    eph.record_result(tmp_path, rec["name"], "done", TEXT, "report", NOW)
    assert jis.attempt(tmp_path, rec["name"], lambda: board) == ""
    [comment] = board.rows["it-1"]["comments"]
    assert board.rows["it-1"]["status"] == "closed"
    assert f"Result text: only in the job ledger of {rec['name']}." in comment["text"].splitlines()


def test_a_closing_comment_with_a_link_does_not(tmp_path):
    rec = _rec(tmp_path, report_evidence=dict(state="posted", kind="child", item="it-1.2"))
    rec["result"] = dict(verdict="done", cause="report", summary=TEXT, at=NOW)
    assert jis._comment(rec, "Completed.", "").splitlines() == ["Completed.", "Evidence: it-1.2", jis.marker(rec)]


def test_a_waiting_comment_that_names_the_ledger_still_binds_its_pull_request():
    name, event = "eph-task-aaa111", dict(repo="o/n", pr=168)
    rec = dict(name=name, report_evidence=dict(state="unknown"), result=dict(verdict="done"))
    first = f"Waiting for merge: {pr_events.pr_address(event)}"
    row = dict(kind="waiting", item="it-9", author=name, text=jis._comment(rec, first, pr_events.pr_address(event)))
    assert "job ledger" in row["text"] and pr_events.shared_item(event, None, [row]) == ("it-9", "")


@pytest.mark.parametrize("receipt, says", [
    (dict(state="unknown", kind="child"), "job ledger of"), (dict(state="not-written", kind="child"), "job ledger of"),
    (dict(state="posted", kind="child", item="it-1.2"), "evidence item it-1.2"),
])
def test_the_wake_never_sends_a_reader_to_an_item_that_says_nothing(tmp_path, receipt, says):
    rec = ended(tmp_path, receipt=receipt)
    text = eph.wake_text(rec)
    assert says in text and "Read the result on the item." not in text and TEXT not in text


# --- a queued task whose item cannot be read at its launch --------------------------------

@pytest.mark.parametrize("words, field, value", [
    ("The pull request opens with hold.", "hold", True), ("Plain work.", "pr", None)])
def test_a_queued_task_waits_for_its_item(store, board, monkeypatch, capsys, words, field, value):
    root, _, launched = store
    board.put("it-2")
    args = ("--ephemeral", "--job", "task", "--harness", "claude", "--repo", "o/n", "--item")
    assert _st(root, *args, "it-1") == _st(root, *args, "it-2") == cli.OK
    [first], [ticket] = eph.records(root), eph.tickets(root)
    board.rows["it-2"]["description"] = words               # only the item says it
    monkeypatch.setattr(eph, "kick_drain", lambda root: None)
    assert _st(root, "--stop", first["name"]) == cli.OK
    launched.clear()
    with monkeypatch.context() as gap:
        gap.setattr(Board, "show_with_comments", lambda self, item: (_ for _ in ()).throw(LookupError(AWAY)))
        _st(root, "--drain")
    assert launched == []
    [kept] = eph.tickets(root)
    assert kept["id"] == ticket["id"] and "it-2 UNKNOWN at launch" in kept["held"]
    monkeypatch.setattr(eph, "HOLD_RETRY_S", 0)
    kept["not_before"] = 0
    eph.enqueue(root, kept)
    _st(root, "--drain")
    [card] = launched
    assert eph.read(root, card.name).get(field) == value


@pytest.mark.parametrize("queued", [True, False])
def test_unread_comments_keep_a_queued_task_and_only_warn_a_new_one(tmp_path, monkeypatch, capsys, queued):
    from shantytown import work_item
    args = SimpleNamespace(root=tmp_path, _ticket={"id": "q-1"} if queued else None, _spawn_shared_tracker=object(),
                           _spawn_item_snapshot=SimpleNamespace(description="", notes=""), _spawn_item_shown=None)
    req = eph.Request(job="task", item="it-1", repo="o/n")
    monkeypatch.setattr(work_item, "_comments", lambda *a: (_ for _ in ()).throw(RuntimeError(AWAY)))
    if queued:
        with pytest.raises(eph.Passing, match="comments of it-1 UNKNOWN"):
            cli._spawn_adopt_task_pr(args, req, "")
    else:
        assert cli._spawn_adopt_task_pr(args, req, "") == (req, None)
        assert "PR adoption UNKNOWN" in capsys.readouterr().err
