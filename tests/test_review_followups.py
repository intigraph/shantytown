import json
import sqlite3
from types import SimpleNamespace

import pytest

from shantytown import cli, ephemeral as eph, review_followups as follow, review_scope as scope
from shantytown.sd import SdTracker
from tests.test_ephemeral import _rec, _st, store  # noqa: F401


class Board(SdTracker):
    def __init__(self, fault=None):
        self.fault = fault
        self.creates, self.moves, self.items = [], [], {}
        self.lookups = 0

    def prove_store(self):
        if self.fault == "authority":
            raise PermissionError("private diagnostic")
        return True

    def get(self, ident):
        if ident in ("task-1", "it-1"):
            return SimpleNamespace(id=ident)
        return self.items[ident]

    def create(self, **fields):
        self.creates.append(fields)
        if self.fault == "delivery":
            raise TimeoutError
        ident = f"new-{len(self.creates)}"
        self.items[ident] = SimpleNamespace(id=ident, title=fields["title"],
            status=fields.get("status", "open"),
            description=fields["description"], priority=fields["priority"], issue_type=fields["type"],
            lane=None, revision=4, assignee=None)
        if self.fault == "crash":
            raise SystemExit
        if self.fault == "create":
            raise TimeoutError
        return self.items[ident]

    def update(self, ident, **fields):
        self.moves.append((ident, fields))
        if self.fault == "denied":
            raise PermissionError
        self.items[ident].status, self.items[ident].lane = fields["status"], fields["lane"]
        if self.fault == "update":
            raise TimeoutError

    def _bd(self, *args):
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
    ("authority", 0, 0, None, "pending"),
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
        if forge != "github":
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
