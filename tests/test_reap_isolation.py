"""One job's damaged data must not cost the other jobs of a reap pass their ending.

A malformed publication receipt of one live job raised through the whole pass, and
every job listed after it kept its slot. The receipt is written by the job itself."""
from __future__ import annotations

import json
import os
import types

import pytest

from shantytown import cli, config
from shantytown import ephemeral as eph
from shantytown import pr_preflight as preflight
from shantytown import publication_receipt as receipts
from shantytown.tmux import NullPanes

from test_result_delivery import board  # noqa: F401

NOW = 1_800_000_000.0
HEAD = "a" * 40
BEFORE, DAMAGED, AFTER = "eph-task-00000a", "eph-task-00000b", "eph-task-00000c"


def _job(root, name, state=eph.LIVE, **fields):
    req = eph.Request(job="task", item=f"it-{name[-1]}", repo="owner/repo", pr=None)
    rec = eph.plan(req, root=root, policy=config.Ephemeral(max_agents=10), actor="boss",
                   administrator="boss", host=None, now=NOW, name=name,
                   role_of=lambda n: "administrator" if n == "boss" else None)
    workspace = root / "trees" / name
    (workspace / ".work").mkdir(parents=True)
    rec.update(dict(state=state, repo="owner/repo", workspace=str(workspace)), **fields)
    eph.write(root, rec)
    return rec


def _receipt(name, **fields):
    return dict(repo="owner/repo", pr=7, branch=f"wt/{name}", head=HEAD, verified=True) | fields


def _document(name, receipt=None, **fields):
    return dict(version=1, job=name, publication=receipt or _receipt(name)) | fields


def _file(root, name):
    return root / "trees" / name / receipts.FILE


def _put(root, name, content):
    text = content if isinstance(content, str) else json.dumps(content)
    _file(root, name).write_text(text)


GOOD = json.dumps(_document(DAMAGED))
DAMAGE = {
    "empty": "",
    "cut": GOOD[:len(GOOD) // 2],
    "not-utf8": b"\xff\xfe{",
    "too-deep": "[" * 16000,
    "oversized": " " * 16385,
    "null": "null",
    "list": "[]",
    "version-type": _document(DAMAGED, version="1"),
    "publication-type": _document(DAMAGED, publication=["owner/repo", 7]),
    "pr-type": _document(DAMAGED, _receipt(DAMAGED, pr="7")),
    "head-type": _document(DAMAGED, _receipt(DAMAGED, head=7)),
    "verified-type": _document(DAMAGED, _receipt(DAMAGED, verified="yes")),
    "foreign-job": _document(AFTER),
    "foreign-repository": _document(DAMAGED, _receipt(DAMAGED, repo="other/repo")),
    "foreign-repository-branch": _document(
        DAMAGED, _receipt(DAMAGED, repo="other/repo", pr=None, branch_only=True)),
    "directory": "dir",
    "fifo": "fifo",
    "link": "link",
}


def _damage(root, kind):
    path, content = _file(root, DAMAGED), DAMAGE[kind]
    if kind == "directory":
        path.mkdir()
        (path / "kept").write_text("x")
    elif kind == "fifo":
        os.mkfifo(path)
    elif kind == "link":
        target = root / "elsewhere.json"
        target.write_text(GOOD)
        path.symlink_to(target)
    elif isinstance(content, bytes):
        path.write_bytes(content)
    else:
        _put(root, DAMAGED, content)


def _state_of(path):
    meta = path.lstat()
    content = path.read_bytes() if path.is_file() else None
    return meta.st_ino, meta.st_mode, meta.st_size, meta.st_mtime_ns, content


def _three(root, **damaged):
    for name in (BEFORE, DAMAGED, AFTER):
        _job(root, name, **(damaged if name == DAMAGED else {}))


class Ending:
    def __init__(self, root):
        self.root, self.names = root, []

    def __call__(self, name, *_):
        self.names.append(name)
        rec = eph.read(self.root, name)
        rec.update(state=eph.DONE, ended_at=NOW, torn_down_at=NOW,
                   result=dict(verdict="failed", summary="", cause="died", at=NOW))
        with eph.lock(self.root):
            eph.write(self.root, rec)


def _reap(root, end, **kw):
    kw.setdefault("pane_alive", lambda _pane: False)
    return eph.reap(root, end=end, now=NOW + 7200, **kw)


@pytest.fixture
def forge(monkeypatch):
    """A forge and checkouts that agree with every receipt `_receipt` makes."""
    def git(workspace, *args):
        name = os.path.basename(str(workspace))
        return {"remote": "https://github.com/owner/repo.git", "symbolic-ref": f"wt/{name}"}.get(args[0], HEAD)

    def api(path):
        return {"number": 7, "head": {"sha": HEAD, "ref": f"wt/{DAMAGED}",
                                      "repo": {"full_name": "owner/repo"}}}
    monkeypatch.setattr(preflight, "git", git)
    monkeypatch.setattr(preflight, "verify_origin", lambda *a, **k: None)
    monkeypatch.setattr(receipts, "_bound_api", lambda _rec: api)


@pytest.mark.parametrize("kind", DAMAGE)
def test_a_damaged_receipt_holds_only_its_own_job(tmp_path, forge, kind):
    _three(tmp_path)
    _damage(tmp_path, kind)
    record, file = eph.read(tmp_path, DAMAGED), _state_of(_file(tmp_path, DAMAGED))
    end = Ending(tmp_path)
    for _ in range(2):      # the next pass looks at it again, and ends nobody twice
        problems = []
        lines = _reap(tmp_path, end, problems=problems)
        assert end.names == [BEFORE, AFTER]
        [line] = [text for text in lines + problems if DAMAGED in text]
        assert line in problems and line.startswith(f"{DAMAGED}: publication UNKNOWN: ")
        assert "receipt" in line.partition("UNKNOWN: ")[2] and "slot retained" in line
        assert eph.read(tmp_path, DAMAGED) == record
        assert [r["name"] for r in eph.live(tmp_path)] == [DAMAGED]
        assert _state_of(_file(tmp_path, DAMAGED)) == file


def test_a_repaired_receipt_is_recorded_by_the_next_pass(tmp_path, forge):
    _three(tmp_path)
    _damage(tmp_path, "cut")
    end = Ending(tmp_path)
    _reap(tmp_path, end)
    assert "publication" not in eph.read(tmp_path, DAMAGED)
    _put(tmp_path, DAMAGED, GOOD)
    lines = _reap(tmp_path, end)
    assert f"{DAMAGED}: publication recorded" in lines
    assert eph.read(tmp_path, DAMAGED)["publication"] == _receipt(DAMAGED)
    assert end.names == [BEFORE, AFTER, DAMAGED]


def test_a_good_receipt_is_recorded_and_its_job_ends_as_before(tmp_path, forge):
    _three(tmp_path)
    _put(tmp_path, DAMAGED, GOOD)
    end, problems = Ending(tmp_path), []
    lines = _reap(tmp_path, end, problems=problems)
    assert f"{DAMAGED}: publication recorded" in lines and problems == []
    assert end.names == [BEFORE, DAMAGED, AFTER]
    assert eph.read(tmp_path, DAMAGED)["publication"] == _receipt(DAMAGED)


@pytest.mark.parametrize("error", [
    eph.Refused("publication receipt branch differs"), preflight.Refused("forge response unverified")])
def test_a_sound_receipt_the_forge_does_not_confirm_never_outlives_the_deadline(
        tmp_path, monkeypatch, error):
    """Only the file's own damage holds a slot: an offline forge would hold them all."""
    _three(tmp_path)

    def merge(_root, name):
        if name == DAMAGED:
            raise error
    monkeypatch.setattr(receipts, "merge", merge)
    end = Ending(tmp_path)
    lines = _reap(tmp_path, end)
    assert end.names == [BEFORE, DAMAGED, AFTER]
    assert f"{DAMAGED}: publication receipt retained: {error}" in lines
    assert "publication" not in eph.read(tmp_path, DAMAGED)


def test_a_dry_run_says_the_same_and_ends_nobody(tmp_path):
    _three(tmp_path)
    _damage(tmp_path, "empty")
    problems = []
    lines = _reap(tmp_path, lambda *_: pytest.fail("a dry run ended a job"), dry_run=True,
                  problems=problems)
    assert [line.partition(":")[0] for line in lines if "torn down" in line] == [BEFORE, AFTER]
    assert [line.partition(":")[0] for line in problems] == [DAMAGED]


# --- the other calls of the same loop ------------------------------------------

def _untrusted(root):
    eph.record_path(root, DAMAGED).chmod(0o660)


def _prompt(root, monkeypatch):
    """The prompt clock writes the record, and a write refuses an untrusted file."""
    _three(root, deadline=NOW + 9000)
    _untrusted(root)
    return dict(pane_alive=lambda pane: DAMAGED in pane, prompting=lambda _pane: True)


def _usage_limit(root, monkeypatch):
    from shantytown import job_usage
    _three(root, harness="codex")
    _untrusted(root)
    monkeypatch.setattr(job_usage, "codex_usage_limit",
                        lambda rec, _root: {} if rec["name"] == DAMAGED else None)
    return {}


def _idle(root, monkeypatch):
    _three(root, deadline=None, last_turn_at="yesterday")
    return dict(pane_alive=lambda pane: DAMAGED in pane)


def _deadline(root, monkeypatch):
    _three(root, deadline="soon")
    return {}


def _report_mark(root, monkeypatch):
    _three(root, state=eph.ENDING)
    (eph.ledger_dir(root) / eph._reporter_file(DAMAGED)).mkdir()
    return {}


@pytest.mark.parametrize("fault", [_prompt, _usage_limit, _idle, _deadline, _report_mark])
def test_another_fault_of_one_job_does_not_end_the_pass(tmp_path, monkeypatch, fault):
    extra, problems, end = fault(tmp_path, monkeypatch), [], Ending(tmp_path)
    _reap(tmp_path, end, problems=problems, **extra)
    assert end.names == [BEFORE, AFTER]
    [line] = problems
    assert line.startswith(f"{DAMAGED}: state UNKNOWN (") and line.endswith("left to a later pass")
    assert DAMAGED in {r["name"] for r in eph.live(tmp_path)}


def test_an_ending_that_fails_does_not_cost_the_next_job_its_own(tmp_path):
    _three(tmp_path)
    done, problems = Ending(tmp_path), []

    def end(name, *rest):
        if name == DAMAGED:
            raise IsADirectoryError(21, "Is a directory")
        return done(name, *rest)
    _reap(tmp_path, end, problems=problems)
    assert done.names == [BEFORE, AFTER]
    assert [line.partition(":")[0] for line in problems] == [DAMAGED]


@pytest.mark.parametrize("damaged", [True, False])
def test_the_command_says_cannot_tell_for_a_damaged_receipt(tmp_path, monkeypatch, capsys, damaged):
    """A pass that left a job UNKNOWN must not report a clean exit."""
    monkeypatch.setattr(cli, "_panes", lambda _a: NullPanes(live=set()))
    monkeypatch.setattr(eph, "kick_drain", lambda *a, **k: None)
    (tmp_path / "crew").mkdir()
    _three(tmp_path)
    if damaged:
        _damage(tmp_path, "empty")
    done = Ending(tmp_path)
    monkeypatch.setattr(cli, "_spawn_end", lambda _a, name, *rest, **k: done(name))
    code = cli._spawn_reap(types.SimpleNamespace(**vars(
        cli._parse_args(["--root", str(tmp_path), "agent", "spawn", "--reap"]))), reclaim=False)
    said = capsys.readouterr().err
    assert (f"{DAMAGED}: publication UNKNOWN" in said) is damaged
    assert code == (cli.CANNOT_TELL if damaged else cli.OK)
    assert done.names == ([BEFORE, AFTER] if damaged else [BEFORE, DAMAGED, AFTER])


@pytest.mark.parametrize("repaired_first", ["receipt", "board"])
@pytest.mark.parametrize("away", ["one item", "whole board"])
@pytest.mark.parametrize("kind", ["cut", "foreign-job", "link"])
def test_a_damaged_receipt_and_an_unproven_result_are_each_named_in_one_pass(
        tmp_path, forge, board, monkeypatch, capsys, kind, away, repaired_first):  # noqa: F811
    """Two faults of two jobs: neither hides the other, and the healthy job ends once."""
    (tmp_path / "crew").mkdir()
    _three(tmp_path)
    for name in (BEFORE, DAMAGED, AFTER):
        board.put(f"it-{name[-1]}")
    _damage(tmp_path, kind)
    kept, real, finished = eph.read(tmp_path, DAMAGED), eph.teardown, []
    monkeypatch.setattr(eph, "teardown",
                        lambda root, name, **kw: (real(root, name, **kw), finished.append(name))[0])
    monkeypatch.setattr(eph, "account_slot_released", lambda *a, **k: None)
    monkeypatch.setattr(eph, "kick_drain", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_panes", lambda _a: NullPanes(live=set()))
    hidden = board.rows.pop(f"it-{AFTER[-1]}") if away == "one item" else None
    board.away = away == "whole board"

    def reap():
        args = cli._parse_args(["--root", str(tmp_path), "agent", "spawn", "--reap"])
        code, said = cli._spawn_reap(args, quiet=True), capsys.readouterr().err.splitlines()
        return code, *(sorted(name for line in said if what in line for name in (BEFORE, DAMAGED, AFTER)
                              if f" {name}: " in line) for what in ("publication UNKNOWN", "result not proven"))

    def repair_receipt():
        _file(tmp_path, DAMAGED).unlink()       # a person found that nothing was published

    def repair_board():
        board.away = False
        board.rows.update({hidden["id"]: hidden} if hidden else {})

    unproven = [BEFORE, AFTER] if board.away else [AFTER]
    for _ in range(2):
        assert reap() == (cli.CANNOT_TELL, [DAMAGED], unproven)
        assert finished == [BEFORE, AFTER] and eph.read(tmp_path, DAMAGED) == kept
    if repaired_first == "receipt":
        repair_receipt()
        # That job ends now, and its own result meets the same board.
        assert reap() == (cli.CANNOT_TELL, [], sorted([*unproven, DAMAGED]) if board.away else unproven)
        repair_board()
    else:
        repair_board()
        assert reap() == (cli.CANNOT_TELL, [DAMAGED], [])
        repair_receipt()
    for _ in range(2):
        assert reap() == (cli.OK, [], [])
    assert finished == [BEFORE, AFTER, DAMAGED]
    assert sorted(child["parent"] for child in board.evidence()) == ["it-a", "it-b", "it-c"]
    assert [len(board.told(f"it-{letter}")) for letter in "abc"] == [1, 1, 1]
