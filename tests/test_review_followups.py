import json
import sqlite3
from types import SimpleNamespace

import pytest

from shantytown import review_followups as follow, review_scope as scope
from shantytown.sd import SdTracker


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
        if ident == "task-1":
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
