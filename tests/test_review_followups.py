import hashlib
import json
import sqlite3
import subprocess
from types import SimpleNamespace

import pytest

from shantytown import (cli, ephemeral as eph, ephemeral_archive as archive,
                        publication_providers as providers, review_followups as follow,
                        review_scope as scope)
from shantytown.sd import SdTracker
from tests.test_ephemeral import _rec, _st, store  # noqa: F401


class Board(SdTracker):
    def __init__(self, fault=None):
        self.fault = fault
        self.creates, self.moves, self.items = [], [], {}
        self.lookups = 0
        self.sources = {"task-1", "it-1"}
        self.reads_left = None  # None: the board answers. A number: it fails after so many reads.

    def _answers(self):
        if self.reads_left is None:
            return True
        self.reads_left -= 1
        return self.reads_left >= 0

    def prove_store(self):
        if self.fault == "authority":
            raise PermissionError("private diagnostic")
        return True

    def get(self, ident):
        if not self._answers():
            raise LookupError("private diagnostic")
        if ident in self.sources:
            return SimpleNamespace(id=ident)
        return self.items[ident]

    def create(self, **fields):
        self.creates.append(fields)
        if self.fault == "delivery":
            raise TimeoutError
        if self.fault == "outage":
            self.reads_left = 0
        ident = f"new-{len(self.creates)}"
        self.items[ident] = SimpleNamespace(id=ident, title=fields["title"],
            status=fields.get("status", "open"),
            description=fields["description"], priority=fields["priority"], issue_type=fields["type"],
            lane=None, revision=4, assignee=None)
        if self.fault == "crash":
            raise SystemExit
        if self.fault in ("create", "outage"):
            raise TimeoutError
        return self.items[ident]

    def update(self, ident, **fields):
        self.moves.append((ident, fields))
        if self.fault == "denied":
            raise PermissionError
        self.items[ident].status, self.items[ident].lane = fields["status"], fields["lane"]
        if self.fault == "update outage":
            self.reads_left = 0
        if self.fault in ("update", "update outage"):
            raise TimeoutError

    def _bd(self, *args):
        # sd's exit codes: 7 when it cannot reach the board, 3 for an absent item.
        if not self._answers():
            return SimpleNamespace(returncode=7, stdout="")
        if args[0] == "show":
            return SimpleNamespace(returncode=0 if args[1] in self.sources else 3, stdout="")
        assert args[0] == "list"
        self.lookups += 1
        return SimpleNamespace(returncode=0, stdout=json.dumps(dict(
            issues=[dict(id=i) for i in self.items], total=len(self.items), has_more=False)))


LINE = "1. [P3 low-risk] Rename dialog | Cosmetic. Check title."
SUMMARY = f"APPROVE\n{scope.IN}\n{scope.OUT}\n{LINE}"


def route(root, board, summary=SUMMARY, *, head="a"*40, **changes):
    rec = dict(job="review", repo="Example/Project", pr=9, name="eph-review-one",
               item="task-1", head=head, review_scope="Save safely")
    spec = dict(principal=rec["name"], request=rec.copy(), review=rec.copy())
    rec.update(changes)
    result = dict(summary=summary, review=dict(head=head),
                  verdict="approve" if summary.startswith("APPROVE") else "request-changes")
    follow.consume(root, rec, spec, result, lambda: board)


def ledger(root):
    path = root / "review-followups.sqlite3"
    assert path.stat().st_mode & 0o077 == 0
    with sqlite3.connect(path) as db:
        return db.execute("SELECT item, state FROM filings").fetchall()


@pytest.mark.parametrize("line", [
    LINE.replace("1.", "１."),
    "  ２.\t[P3 low-risk]  Rename dialog\t|\tCosmetic. Check title.  ",
    "3.  [P3 low-risk]\u00a0Rename dialog|Check title.",
])
def test_counted_tag_is_private_and_filed_once(tmp_path, line):
    summary = SUMMARY.replace(LINE, line)
    scope.validate("approve", summary, tagged_followups=True)
    assert scope.groups(summary, tagged_followups=True) == ([], [line.strip()])
    assert "Rename dialog" not in follow.public_summary(summary)
    board = Board()
    for report in (summary, summary, SUMMARY):
        route(tmp_path, board, report)
        assert ledger(tmp_path) == [("new-1", "filed")]
        assert board.items["new-1"].lane == "later"
        assert len(board.creates) == len(board.moves) == 1


@pytest.mark.parametrize("line", [
    "１. [P3 low-risk]  | reason",
    "1. [P3 low-risk] | extra | reason",
    "1. [P3 low-risk] Rename dialog |  ",
    "1.[P3 low-risk] Rename dialog | reason",
])
def test_empty_or_malformed_tag_refused_before_counting(line):
    with pytest.raises(ValueError):
        scope.validate("approve", SUMMARY.replace(LINE, line), tagged_followups=True)


def test_mixed_private_findings_and_replay(tmp_path):
    board = Board()
    blocker = "1. [P2 low-risk] Preserve edits | Lost work"
    summary = f"""REQUEST CHANGES
{scope.IN}
{blocker}
{scope.OUT}
{LINE}
2. [P2 low-risk] Fix typo | Outside scope. Check password=supersecret
3. [P1 low-risk] urgent | check
4. ordinary P2 low-risk | check
5. [P3 low-risk] Rename dialog | revised reason
Note [P2 low-risk] check elsewhere/repo#8
6. [P0 low-risk] token | check"""
    route(tmp_path, board, summary)
    route(tmp_path, board, summary)
    route(tmp_path, board, SUMMARY.replace("1.", "9."), head="b"*40)
    assert [c["priority"] for c in board.creates] == [3, 2]
    for fields in board.creates:
        assert fields["type"] == "task" and fields["status"] == "blocked"
        assert not {"parent", "assignee", "deps", "lane"} & fields.keys()
        assert f"example/project#9 at {'a'*40} (item task-1)" in fields["description"]
        assert "supersecret" not in str(fields) and "Preserve edits" not in str(fields)
    assert board.moves == [(i, dict(status="open", lane="later", if_revision=4)) for i in board.items]
    assert ledger(tmp_path) == [(i, "filed") for i in board.items]
    assert blocker in follow.public_summary(summary)
    assert "Rename dialog" not in follow.public_summary(summary)


@pytest.mark.parametrize("changes", [dict(review_scope=None), dict(review_scope="  "),
    dict(job="task"), dict(item="task-2"), dict(repo="another/repo"), dict(pr=True),
    dict(name="eph-review-other"), dict(summary=SUMMARY + "\n2. malformed"),
    dict(summary=SUMMARY.replace("[P3 low-risk]", "P3 low-risk"))])
def test_no_authority_from_report(tmp_path, changes):
    route(tmp_path, Board(), **changes)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("fault,creates,moves,item,state", [
    ("delivery", 1, 0, None, "pending"),
    ("create", 1, 0, "new-1", "pending"),
    ("denied", 1, 1, "new-1", "pending"),
    ("update", 1, 1, "new-1", "filed"),
])
def test_uncertain_writes_only_read_back(tmp_path, capsys, fault, creates, moves, item, state):
    board = Board(fault)
    route(tmp_path, board)
    assert ledger(tmp_path) == [(item, state)]
    expected = ("open", "later") if state == "filed" else ("blocked", None)
    assert all((i.status, i.lane) == expected for i in board.items.values())
    board.fault = None
    route(tmp_path, board)
    assert len(board.creates) == creates and len(board.moves) == moves
    assert ledger(tmp_path) == [(item, state)]
    assert all((i.status, i.lane) == expected for i in board.items.values())
    assert "private diagnostic" not in capsys.readouterr().err
    if fault in ("delivery", "create"):
        assert board.lookups
    if fault == "denied":
        board.items[item].lane = "later"
        route(tmp_path, board)
        assert ledger(tmp_path) == [(item, "pending")]
        board.items[item].status = "open"
        route(tmp_path, board)
        assert ledger(tmp_path) == [(item, "filed")]
        assert len(board.moves) == 1


def test_crash_after_create_leaves_blocked_task(tmp_path):
    board = Board("crash")
    with pytest.raises(SystemExit):
        route(tmp_path, board)
    assert ledger(tmp_path) == [(None, "pending")]
    assert board.items["new-1"].status == "blocked"
    board.fault = None
    route(tmp_path, board)
    assert ledger(tmp_path) == [("new-1", "pending")]
    assert board.items["new-1"].status == "blocked"
    assert len(board.creates) == 1 and not board.moves


@pytest.mark.parametrize("change", [{}, {"revision": None}, {"assignee": "someone"},
                                    {"title": "other"}, {"status": "in_progress"}])
def test_sd_stages_then_opens_in_later(tmp_path, monkeypatch, change):
    tracker = SdTracker()
    monkeypatch.setattr(tracker, "prove_store", lambda: True)
    writes = []
    row = {}

    def command(*args):
        if args[0] == "create":
            writes.append(args)
            flags = dict(arg.split("=", 1) for arg in args if "=" in arg)
            row.update(id="new-1", title=args[1], status=flags.get("--status", "open"),
                       priority=int(flags["--priority"]), description=flags["--description"],
                       issue_type=flags["--type"], revision=7, assignee=None, lane=None)
            row.update(change)
        elif args[0] == "update":
            writes.append(args)
            row.update(status="open", lane="later", revision=8)
        data = {"id": "task-1"} if args[1] == "task-1" else row
        return SimpleNamespace(returncode=0, stdout=json.dumps(data), stderr="")

    monkeypatch.setattr(tracker, "_bd", command)
    route(tmp_path, tracker)
    route(tmp_path, tracker)
    assert "--status=blocked" in writes[0]
    assert writes[1:] == ([] if change else [
        ("update", "new-1", "--status=open", "--lane=later", "--if-revision=7", "--json")])
    assert ledger(tmp_path) == [("new-1", "pending" if change else "filed")]


# --- an attended review, from its own report command to the reap pass ---------

CHANGES = SUMMARY.replace("APPROVE", "REQUEST CHANGES").replace(
    scope.IN, scope.IN + "\n1. Save truncates the file | Check the original survives")


@pytest.fixture
def review(store, monkeypatch):  # noqa: F811
    """Launch, report and reap through the commands. Only the forge, the
    signer and the board are fakes."""
    root, panes, _ = store
    monkeypatch.setattr(eph, "detached_teardown", lambda *a: None)
    monkeypatch.setattr(cli, "_spawn_post_review_comment", lambda *a, **k: ("", "posted"))
    monkeypatch.setattr(cli, "_spawn_request_changes", lambda *a, **k: ([], ""))
    monkeypatch.setattr(cli, "_spawn_land_approval", lambda *a, **k: ("armed", "armed"))

    def report(summary=SUMMARY, *, forge="github", pr=3, head="a"*40, reported=None):
        monkeypatch.delenv("SHANTY_AGENT", raising=False)
        panes.verified_actor = "boss"
        known = {r["name"] for r in eph.records(root)}
        assert _st(root, "--ephemeral", "--job", "review", "--item", "it-1", "--harness", "claude",
                   "--repo", "o/n", "--pr", str(pr), "--head", head) == cli.OK
        rec, = [r for r in eph.records(root) if r["name"] not in known]
        if providers.provider_for(forge).bound_review:
            rec["forge"] = forge
            eph.write(root, rec)
            eph.bind_review_target(root, rec)
        with monkeypatch.context() as job:
            job.setenv("SHANTY_AGENT", rec["name"])
            panes.verified_actor = rec["name"]
            job.chdir(rec["workspace"])
            verdict = "approve" if summary.startswith("APPROVE") else "request-changes"
            assert _st(root, "--report", "--verdict", verdict, "--head", reported or head,
                       "--summary", summary) in (cli.OK, cli.CANNOT_TELL)
        panes.verified_actor = "boss"
        ended = eph.read(root, rec["name"])
        assert ended["result"]["verdict"] == verdict
        return rec["name"]

    def reap(board):
        with monkeypatch.context() as tick:
            tick.setattr(cli, "_tracker", lambda *a, **k: board)
            _st(root, "--reap")

    return SimpleNamespace(root=root, report=report, reap=reap,
                           state=lambda name: eph.read(root, name).get("followup_filing"))


@pytest.mark.parametrize("forge", ["github", "forgejo"])
@pytest.mark.parametrize("summary", [SUMMARY, CHANGES])
def test_an_attended_review_files_its_followup_in_the_reap_pass(review, forge, summary):
    board = Board()
    name = review.report(summary, forge=forge)
    assert review.state(name) == {"state": "pending"} and not board.creates
    result = eph.read(review.root, name)["result"]
    review.reap(board)
    fields, = board.creates
    assert "Rename dialog" in fields["title"] and fields["priority"] == 3
    assert f"o/n#3 at {'a'*40} (item it-1)" in fields["description"]
    assert board.items["new-1"].lane == "later"
    assert ledger(review.root) == [("new-1", "filed")]
    assert review.state(name) == {"state": "filed", "requested": 1, "filed": 1}
    review.reap(board)
    assert len(board.creates) == len(board.moves) == 1
    assert eph.read(review.root, name)["result"] == result


@pytest.mark.parametrize("case", ["moved head", "another pull request", "not seeds"])
def test_a_refused_filing_is_named_on_the_record(review, capsys, case):
    board = Board()
    name = review.report(forge="forgejo", reported="b"*40 if case == "moved head" else None)
    if case == "another pull request":
        eph.write(review.root, {**eph.read(review.root, name), "pr": 4})
    review.reap(SimpleNamespace() if case == "not seeds" else board)
    assert review.state(name)["state"] == "refused" and review.state(name)["reason"]
    assert f"{name}: review follow-ups refused" in capsys.readouterr().err
    review.reap(board)
    assert not board.creates and not (review.root / "review-followups.sqlite3").exists()


def test_an_unavailable_board_delays_the_filing(review, capsys):
    board = Board("authority")
    name = review.report()
    review.reap(board)
    assert review.state(name) == {"state": "pending"}
    err = capsys.readouterr().err
    assert "tracker unproved (PermissionError)" in err and "private diagnostic" not in err
    board.fault = None
    review.reap(board)
    assert review.state(name)["state"] == "filed" and len(board.creates) == 1


def test_a_lost_delivery_is_unproved_and_never_sent_again(review):
    board = Board("delivery")
    name = review.report(CHANGES)
    result = eph.read(review.root, name)["result"]
    review.reap(board)
    unproved = review.state(name)
    assert unproved["state"] == "unproved" and (unproved["requested"], unproved["filed"]) == (1, 0)
    board.fault = None
    review.reap(board)
    assert len(board.creates) == 1 and review.state(name) == unproved
    assert eph.read(review.root, name)["result"] == result


def test_a_failing_intake_stops_neither_the_reap_nor_the_request(review, monkeypatch, capsys):
    name = review.report()
    with monkeypatch.context() as broken:
        broken.setattr(follow, "file_pending", lambda *a: 1 / 0)
        review.reap(Board())
    assert "filing unproved (ZeroDivisionError)" in capsys.readouterr().err
    assert review.state(name) == {"state": "pending"}


def test_an_overlapping_pass_does_not_hide_a_filing(review):
    board = Board()
    name = review.report()
    first = eph.records(review.root)
    review.reap(board)
    filed = review.state(name)
    assert filed["state"] == "filed"
    follow._settle(review.root, first[0]["name"], dict(state="unproved", reason="late"))
    assert review.state(name) == filed


def test_a_review_without_tagged_followups_asks_for_nothing(review):
    board = Board()
    name = review.report(SUMMARY.replace(LINE, "Nit about spacing"))
    review.reap(board)
    assert review.state(name) is None and not board.creates
    assert list(follow.unfiled(review.root)) == []


def _ended(root, name, *, summary=SUMMARY, **fields):
    return _rec(root, name=name, job="review", repo="o/n", pr=3, head="a"*40, reviewed_head="a"*40,
                state=eph.DONE, ended_at=1.0, review_scope="Save safely", tagged_followups=True,
                result=dict(verdict="approve", summary=summary, cause="report", at=1.0), **fields)


def test_an_unreadable_report_leaves_a_state(tmp_path):
    rec = _ended(tmp_path, "eph-review-odd")
    eph.write(tmp_path, {**rec, "state": eph.LIVE, "result": None})
    eph.record_result(tmp_path, rec["name"], "approve", SUMMARY + "\n2 hooks failed", "report", 2.0)
    after = eph.read(tmp_path, rec["name"])
    assert after["result"]["verdict"] == "approve"
    assert after["followup_filing"]["state"] == "unproved"


def test_an_older_review_is_listed_and_never_filed(tmp_path, capsys):
    old = _ended(tmp_path, "eph-review-old", summary=SUMMARY + " password=supersecret")
    old["result"]["optional_followups"] = 1
    eph.write(tmp_path, old)
    _ended(tmp_path, "eph-review-done", followup_filing={"state": "filed"})
    _ended(tmp_path, "eph-review-waits", followup_filing={"state": "pending"})
    before = {p: p.read_bytes() for p in tmp_path.rglob("*.json")}
    assert follow.main([str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "eph-review-old  o/n#3  it-1  never requested\n  1. [P3 low-risk] Rename dialog" in out
    assert "eph-review-waits" in out and "eph-review-done" not in out and "supersecret" not in out
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*.json")}
    assert not (tmp_path / "review-followups.sqlite3").exists()
    board = Board()
    follow.file_pending(tmp_path, lambda: board)
    assert len(board.creates) == 1 and "followup_filing" not in eph.read(tmp_path, old["name"])
    assert follow.main([str(tmp_path / "missing")]) == 2


def test_a_pass_starts_no_filing_after_its_budget(tmp_path):
    for n in ("one", "two"):
        _ended(tmp_path, f"eph-review-{n}", followup_filing={"state": "pending"},
               summary=SUMMARY.replace("dialog", f"dialog {n}"))
    board, ticks = Board(), iter([0, 0, follow.BUDGET_S, 0, 0])
    follow.file_pending(tmp_path, lambda: board, clock=lambda: next(ticks))
    assert len(board.creates) == 1
    follow.file_pending(tmp_path, lambda: board, clock=lambda: next(ticks))
    assert len(board.creates) == 2


# --- a board that is down loses no filing -------------------------------------

def test_a_failed_read_writes_no_row_and_the_replay_files_once(tmp_path):
    for board in (Board("authority"), Board()):
        if not board.fault:
            board.reads_left = 0
        route(tmp_path, board)
        assert ledger(tmp_path) == [] and not board.creates
    board.reads_left = None
    for _ in range(2):
        route(tmp_path, board)
        assert ledger(tmp_path) == [("new-1", "filed")] and len(board.creates) == 1


@pytest.mark.parametrize("forge", ["github", "forgejo"])
@pytest.mark.parametrize("summary", [SUMMARY, CHANGES])
def test_a_board_that_is_down_once_delays_the_filing(review, capsys, forge, summary):
    board = Board()
    board.reads_left = 0
    name = review.report(summary, forge=forge)
    result = eph.read(review.root, name)["result"]
    review.reap(board)
    waits = review.state(name)
    assert waits["state"] == "pending" and (waits["requested"], waits["filed"]) == (1, 0)
    err = capsys.readouterr().err
    assert f"{name}: review follow-ups pending" in err and "private diagnostic" not in err
    assert not board.creates
    board.reads_left = None
    for _ in range(2):
        review.reap(board)
        assert review.state(name) == {"state": "filed", "requested": 1, "filed": 1}
        assert len(board.creates) == len(board.moves) == 1
    assert eph.read(review.root, name)["result"] == result


@pytest.mark.real_store  # The `sd` here is a script in the test's own folder.
def test_a_configured_but_unreachable_store_is_not_proved(tmp_path, monkeypatch):
    """`sd where` names the configured store without asking it."""
    url, calls = "http://127.0.0.1:9", tmp_path / "calls"
    sd = tmp_path / "sd"
    sd.write_text(f"""#!/bin/sh
echo "$*" >> {calls}
case "$*" in
  *where*) echo '{{"location_source": "--quipu", "quipu_url": "{url}", "prefix": "it"}}' ;;
  *) echo "cannot reach quipu" >&2; exit 7 ;;
esac
""")
    sd.chmod(0o755)
    monkeypatch.setenv("SHANTY_SD_BIN", str(sd))
    rec = _ended(tmp_path, "eph-review-down", item="it-1", followup_filing={"state": "pending"})
    tracker = SdTracker(quipu=url, prefix="it")
    assert tracker.prove_store()
    line, = follow.file_pending(tmp_path, lambda: tracker)
    assert "pending" in line and "show it-1" in calls.read_text()
    assert "create" not in calls.read_text() and ledger(tmp_path) == []
    assert eph.read(tmp_path, rec["name"])["followup_filing"]["state"] == "pending"


def _archive(root, name):
    """The archive pass over a record that only its filing can keep hot."""
    events = root / "events"
    events.mkdir(exist_ok=True)
    key = hashlib.sha256(f"ephemeral:{name}:result".encode()).hexdigest()
    (events / f"ev-key-{key}.json").write_text(json.dumps({"delivered": True}))
    rec = eph.read(root, name)
    now = rec["ended_at"] + archive.ARCHIVE_AFTER_S + 3600
    reason = archive.keep_reason(root, rec, now)
    archive.archive_pass(root, now)
    assert (archive.archived_path(root, name) is None) == (reason is not None)
    return reason


def test_an_outage_longer_than_the_archive_window_loses_nothing(tmp_path):
    board = Board()
    name = _ended(tmp_path, "eph-review-long", item="it-1", followup_filing={"state": "pending"})["name"]
    assert _archive(tmp_path, name) == "review follow-up filing pending"
    board.reads_left = 0
    follow.file_pending(tmp_path, lambda: board)
    assert _archive(tmp_path, name) == "review follow-up filing pending"
    board.reads_left = None
    follow.file_pending(tmp_path, lambda: board)
    assert len(board.creates) == 1
    assert _archive(tmp_path, name) is None
    follow.file_pending(tmp_path, lambda: board)
    assert len(board.creates) == 1


@pytest.mark.parametrize("filing", [None, "pending", {"state": "filed"}, {"state": "refused"},
                                    {"state": "unproved"}])
def test_a_settled_or_malformed_filing_does_not_keep_a_record_hot(tmp_path, filing):
    name = _ended(tmp_path, "eph-review-over", followup_filing=filing)["name"]
    assert _archive(tmp_path, name) is None


def test_a_crash_before_the_item_is_noted_creates_no_second_one(review):
    board = Board("crash")
    name = review.report()
    with pytest.raises(SystemExit):
        review.reap(board)
    assert ledger(review.root) == [(None, "pending")] and len(board.items) == 1
    assert review.state(name) == {"state": "pending"}
    board.fault = None
    for _ in range(2):
        review.reap(board)
        assert len(board.creates) == 1 and ledger(review.root) == [("new-1", "pending")]
        assert review.state(name)["state"] == "unproved"


@pytest.mark.parametrize("fault,settled", [("outage", "unproved"), ("update outage", "filed")])
def test_a_failed_read_back_waits_and_sends_nothing_again(review, fault, settled):
    board = Board(fault)
    name = review.report()
    review.reap(board)
    assert review.state(name)["state"] == "pending"
    review.reap(board)
    assert review.state(name)["state"] == "pending"
    board.fault, board.reads_left = None, None
    review.reap(board)
    assert review.state(name)["state"] == settled
    assert len(board.creates) == 1 and len(board.moves) == (settled == "filed")


def test_an_outage_between_two_findings_keeps_the_second(tmp_path):
    board = Board()
    # The source, then the new item before and after it is opened.
    board.reads_left = 3
    summary = SUMMARY + "\n2. [P2 low-risk] Fix typo | Cosmetic. Check text."
    route(tmp_path, board, summary)
    assert ledger(tmp_path) == [("new-1", "filed")]
    board.reads_left = None
    for _ in range(2):
        route(tmp_path, board, summary)
        assert ledger(tmp_path) == [("new-1", "filed"), ("new-2", "filed")]
        assert [fields["priority"] for fields in board.creates] == [3, 2]


def test_an_absent_source_item_is_refused_and_not_waited_for(review):
    board = Board()
    board.sources.clear()
    name = review.report()
    review.reap(board)
    assert review.state(name) == {"state": "refused", "reason": "the source item is not on the board"}
    assert not board.creates and ledger(review.root) == []


# --- one failed source read ends that review for the pass ---------------------

THREE = (SUMMARY + "\n2. [P2 low-risk] Fix typo | Cosmetic. Check text."
         "\n3. [P3 low-risk] Sort imports | Cosmetic. Check order.")


class SlowBoard(Board):
    """Counts the calls that ask for a source item. `down` says how they fail."""
    def __init__(self, down=None):
        super().__init__()
        self.down, self.asked = down, []

    def get(self, ident):
        if ident in self.sources:
            self.asked.append(ident)
            if self.down == "timeout":
                raise subprocess.TimeoutExpired("sd", 30)
            if self.down:
                raise LookupError("private diagnostic")
        return super().get(ident)

    def _bd(self, *args):
        if args[0] == "show":
            self.asked.append(args[1])
            if self.down == "timeout":
                raise subprocess.TimeoutExpired("sd", 30)
            if self.down:
                return SimpleNamespace(returncode=7, stdout="")
        return super()._bd(*args)


# After a timeout nothing is asked again. Any other failure takes one more call,
# which tells an absent item from a board that is down.
@pytest.mark.parametrize("down,calls", [("timeout", 1), ("exit 7", 2)])
def test_a_failed_source_read_ends_the_review_for_this_pass(tmp_path, capsys, down, calls):
    board = SlowBoard(down)
    name = _ended(tmp_path, "eph-review-slow", item="it-1", summary=THREE,
                  followup_filing={"state": "pending"})["name"]
    line, = follow.file_pending(tmp_path, lambda: board)
    assert line.startswith(f"{name}: review follow-ups pending")
    assert board.asked == ["it-1"] * calls
    waits = eph.read(tmp_path, name)["followup_filing"]
    assert (waits["state"], waits["requested"], waits["filed"]) == ("pending", 3, 0)
    assert ledger(tmp_path) == [] and not board.creates
    err = capsys.readouterr().err
    assert "3 review follow-up(s) wait" in err and "private diagnostic" not in err
    board.down = None
    for _ in range(2):
        follow.file_pending(tmp_path, lambda: board)
        assert eph.read(tmp_path, name)["followup_filing"] == {
            "state": "filed", "requested": 3, "filed": 3}
        assert ledger(tmp_path) == [(f"new-{n}", "filed") for n in (1, 2, 3)]
        assert [fields["priority"] for fields in board.creates] == [3, 2, 3]


def test_a_source_read_that_fails_later_keeps_what_was_filed(tmp_path):
    board = SlowBoard()
    opened = board.update

    def update(ident, **fields):
        opened(ident, **fields)
        board.down = "timeout"

    board.update = update
    name = _ended(tmp_path, "eph-review-half", item="it-1", summary=THREE,
                  followup_filing={"state": "pending"})["name"]
    follow.file_pending(tmp_path, lambda: board)
    assert board.asked == ["it-1"] * 2 and ledger(tmp_path) == [("new-1", "filed")]
    waits = eph.read(tmp_path, name)["followup_filing"]
    assert (waits["state"], waits["requested"], waits["filed"]) == ("pending", 3, 1)
    board.update, board.down = opened, None
    follow.file_pending(tmp_path, lambda: board)
    assert eph.read(tmp_path, name)["followup_filing"]["state"] == "filed"
    assert len(board.creates) == len(board.moves) == 3


def test_a_failed_source_read_does_not_end_the_pass_for_other_reviews(tmp_path):
    board = SlowBoard()
    for ended, (name, item) in enumerate([("eph-review-first", "it-1"), ("eph-review-next", "task-1")]):
        rec = _ended(tmp_path, name, item=item, followup_filing={"state": "pending"},
                     summary=THREE.replace("dialog", item))
        eph.write(tmp_path, {**rec, "ended_at": float(ended + 1)})
    answers = board.get

    def get(ident):
        board.down = "timeout" if ident == "it-1" else None
        return answers(ident)

    board.get = get
    line, = follow.file_pending(tmp_path, lambda: board)
    assert line.startswith("eph-review-first: review follow-ups pending")
    assert board.asked.count("it-1") == 1
    assert eph.read(tmp_path, "eph-review-next")["followup_filing"] == {
        "state": "filed", "requested": 3, "filed": 3}
