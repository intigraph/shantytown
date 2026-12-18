"""Independent negative controls for the crew velocity emitter.

These pin what the emitter must REFUSE to do, whatever implementation closes
its gaps: an unreadable children count is never zero, a moved item revision
never gets closed, the emitter is silent unless configured, and nothing it
reads from Quipu is unbounded or unlabelled. Each check is also shown saying
no, so a control that cannot fail is not mistaken for coverage.
"""
from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from shantytown import cli, config
from shantytown import crew_velocity as cv

SHA = "c" * 40
WHOLE = cv.MergeProof("merged", "o/r", SHA, whole_scope=True, proof="o/r#5")


class Board:
    """A fake board: the comment bumps the revision; the close is a CAS."""

    def __init__(self, item):
        self.item = item
        self.comments, self.closes, self.close_attempts = [], [], []
        self.after_comment = None  # another writer, between comment and close

    def read(self, _item_id):
        return self.item

    def comment(self, item_id, body, if_revision):
        if self.item.revision != if_revision:
            raise RuntimeError("CONFLICT: revision moved before the comment")
        self.comments.append((item_id, body, if_revision))
        self.item = replace(self.item, revision=self.item.revision + 1)
        if self.after_comment:
            self.item = self.after_comment(self.item)
        return if_revision + 1

    def close(self, item_id, reason, if_revision):
        self.close_attempts.append((item_id, if_revision))
        if self.item.revision != if_revision:
            raise RuntimeError("CONFLICT: revision moved before the close")
        self.closes.append(item_id)
        self.item = replace(self.item, status="closed", revision=self.item.revision + 1)


def _checker(tmp_path, board, name="stale.json"):
    return cv.StaleReady(tmp_path / name, board.read, lambda _id: WHOLE,
                         comment=board.comment, close=board.close)


# ---------------------------------------------------------------- (a) children

def test_children_default_is_unknown_not_zero():
    assert cv.ItemRead("w-1", 3, "open").open_children is None
    assert cv.exclusion(cv.ItemRead("w-1", 3, "open")) == "children UNKNOWN"
    # The control says no: a counted zero is not excluded.
    assert cv.exclusion(cv.ItemRead("w-1", 3, "open", open_children=0)) is None


def test_unknown_children_never_close_even_with_every_port_bound(tmp_path):
    board = Board(cv.ItemRead("w-1", 3, "open", open_children=None))
    counts = _checker(tmp_path, board).sweep(["w-1"])
    assert counts == {"merged_on_main": 1, "unverified": 1, "closed": 0}
    assert board.comments == [] and board.close_attempts == []
    # The same item with a counted zero does close, so the refusal above is
    # the UNKNOWN children and not some unrelated block.
    board = Board(cv.ItemRead("w-1", 3, "open", open_children=0))
    assert _checker(tmp_path, board, "zero.json").sweep(["w-1"])["closed"] == 1


def _binding(tmp_path, monkeypatch, tracker, toml=""):
    from shantytown import ephemeral as eph
    cfg_path = tmp_path / "shantytown.toml"
    cfg_path.write_text('[velocity]\ncensus = "%s"\nrepos = ["o/r"]\n%s'
                        % (tmp_path / "out" / "v.json", toml))
    cfg = config.load(tmp_path)
    record = {"item": "w-1", "repo": "o/r", "pr": 5, "name": "eph-x"}
    monkeypatch.setattr(eph, "records", lambda root, include_archive=False, where=None:
                        [r for r in [record] if where is None or where(r)])
    monkeypatch.setattr(eph, "live", lambda root: [])
    monkeypatch.setattr(cli, "_tracker", lambda a, **k: tracker)
    monkeypatch.setattr(cli, "_priority_snapshot",
                        lambda a: ([{"id": "w-1", "priority": 1, "assignee": "lead-a"}], []))
    monkeypatch.setattr(cli, "_live_by_governor", lambda *a: {"base": 0})
    monkeypatch.setattr(cv, "gh_repo_events",
                        lambda repo, cutoff, **_k: cv.repo_row(cutoff - cv.MERGE_COVERAGE_S - 1,
                                                               [], [], cutoff))
    monkeypatch.setattr(cv, "gh_merge_proof", lambda links, **_k: WHOLE)
    lead = SimpleNamespace(name="lead-a", role="lead", retired=False,
                           effective_roles=lambda: ("lead",))
    verdict = SimpleNamespace(max_agents=7, signal_lost=False)
    cli._crew_velocity(SimpleNamespace(root=str(tmp_path)), cfg, [lead], None,
                       {"base": object()}, {"base": verdict})
    census = json.loads((tmp_path / "out" / "v.json").read_text())
    ledger = json.loads((tmp_path / "velocity" / "stale-ready.json").read_text())
    return census, ledger


class Tracker:
    """Every write method a closure could reach, each recording its call."""

    def __init__(self, children=None):
        from shantytown.protocols import WorkItem
        self.item = WorkItem("w-1", status="open", revision=3)
        self.writes = []
        self._children = children

    def get(self, _item_id):
        return self.item

    def open_children(self, ids):
        if self._children is None:
            raise AttributeError("no children reader")
        return self._children(ids)

    def __getattr__(self, name):
        if name in ("update", "close", "comment", "add_comment", "fenced_transition",
                    "transition", "create"):
            return lambda *a, **k: self.writes.append((name, a, k))
        raise AttributeError(name)


def _raise(error):
    def lookup(_ids):
        raise error
    return lookup


@pytest.mark.parametrize("children", [
    _raise(TimeoutError("children read timed out")),
    _raise(OSError("connection reset")),
    _raise(ValueError("plate query did not prove completeness")),
    lambda ids: {},                              # partial: the parent missing
    lambda ids: {i: None for i in ids},          # explicit UNKNOWN
], ids=["timeout", "transport", "incomplete", "partial", "unknown"])
def test_tend_binding_unreadable_children_count_unverified_never_zero(
        tmp_path, monkeypatch, children):
    tracker = Tracker(children)
    census, ledger = _binding(tmp_path, monkeypatch, tracker)
    assert census["complete"] is True
    assert census["merged_on_main"] == 1 and census["unverified"] == 1
    assert ledger["w-1"]["state"] == "unverified"
    assert "children" in ledger["w-1"]["why"]
    assert tracker.writes == []


# ---------------------------------------------------------------- (b) revision CAS

def test_revision_moved_after_the_comment_is_never_closed(tmp_path):
    board = Board(cv.ItemRead("w-1", 3, "open", open_children=0))
    board.after_comment = lambda item: replace(item, revision=item.revision + 1)
    counts = _checker(tmp_path, board).sweep(["w-1"])
    assert counts["closed"] == 0 and counts["unverified"] == 1
    assert board.closes == [] and board.item.status == "open"


def test_close_conflict_is_unverified_and_not_retried_blind(tmp_path):
    board = Board(cv.ItemRead("w-1", 3, "open", open_children=0))
    real_close = board.close

    def close(item_id, reason, if_revision):
        board.close_attempts.append((item_id, if_revision))
        raise RuntimeError("CONFLICT")
    board.close = close
    checker = _checker(tmp_path, board)
    assert checker.sweep(["w-1"])["unverified"] == 1
    assert board.item.status == "open" and len(board.close_attempts) == 1
    board.close = real_close
    second = _checker(tmp_path, board).sweep(["w-1"])
    assert second["closed"] == 0 and board.closes == []
    assert len(board.comments) == 1, "a posted ref must not be posted twice"


def test_comment_refused_on_a_moved_revision_never_reaches_close(tmp_path):
    board = Board(cv.ItemRead("w-1", 3, "open", open_children=0))
    reads = iter([cv.ItemRead("w-1", 3, "open", open_children=0)])
    board.item = replace(board.item, revision=4)  # moved before the comment
    checker = cv.StaleReady(tmp_path / "stale.json",
                            lambda _id: next(reads, board.item), lambda _id: WHOLE,
                            comment=board.comment, close=board.close)
    assert checker.sweep(["w-1"])["closed"] == 0
    assert board.comments == [] and board.close_attempts == []


def test_close_is_fenced_on_the_revision_the_comment_produced(tmp_path):
    board = Board(cv.ItemRead("w-1", 3, "open", open_children=0))
    assert _checker(tmp_path, board).sweep(["w-1"])["closed"] == 1
    assert board.comments[0][2] == 3 and board.close_attempts == [("w-1", 4)]


# ---------------------------------------------------------------- (c) off by default

def test_velocity_is_off_in_the_default_configuration(tmp_path):
    cfg = config.load(tmp_path)
    assert cfg.velocity_census == "" and cfg.velocity_writer == ""
    assert getattr(cfg, "velocity_close_stale_ready", False) is False


def _tend(tmp_path, monkeypatch, toml=None):
    from shantytown.tmux import NullPanes
    (tmp_path / "crew").mkdir(exist_ok=True)
    if toml is not None:
        (tmp_path / "shantytown.toml").write_text(toml)
    monkeypatch.setattr(cli, "Tmux", lambda *a, **kw: NullPanes())
    monkeypatch.setattr(cli, "runs_fleet_sweeps", lambda *a, **kw: True)
    calls = []
    monkeypatch.setattr(cli, "_crew_velocity", lambda *a, **k: calls.append(a) or "stub")
    cli._tend_once(SimpleNamespace(root=tmp_path, dry_run=False, backend="files",
                                   repo=None, registry="files"))
    return calls


def test_default_tend_pass_emits_nothing(tmp_path, monkeypatch):
    assert _tend(tmp_path, monkeypatch) == []
    assert not (tmp_path / "velocity").exists()
    assert not list(tmp_path.rglob("*velocity*.json"))


def test_configured_tend_pass_does_emit(tmp_path, monkeypatch):
    """The control above says no only because velocity is unconfigured."""
    census = tmp_path / "out" / "v.json"
    calls = _tend(tmp_path, monkeypatch, f'[velocity]\ncensus = "{census}"\nrepos = ["o/r"]\n')
    assert len(calls) == 1


def test_census_without_closure_opt_in_writes_nothing_to_the_board(tmp_path, monkeypatch):
    tracker = Tracker(lambda ids: {i: 0 for i in ids})
    census, ledger = _binding(tmp_path, monkeypatch, tracker)
    assert census["complete"] is True and census["merged_on_main"] == 1
    assert tracker.writes == []
    assert ledger["w-1"]["state"] != "closed"


# ---------------------------------------------------------------- (d) Quipu reads

_LIMIT = re.compile(r"\bLIMIT\s+\d+\b", re.IGNORECASE)


def unbounded_or_unlabelled(requests) -> list[str]:
    """Every Quipu query must name its operation and declare a row limit."""
    bad = []
    for headers, body in requests:
        operation = {k.lower(): v for k, v in headers.items()}.get("x-quipu-operation")
        if not operation or operation == "query":
            bad.append(f"unlabelled: {body[:80]!r}")
        try:
            query = json.loads(body).get("query", "")
        except (ValueError, AttributeError):
            query = ""
        if query.lstrip().upper().startswith("SELECT") and not _LIMIT.search(query):
            bad.append(f"unbounded: {query[:80]!r}")
    return bad


def test_the_quipu_read_check_says_no():
    good = ({"X-Quipu-Operation": "velocity-x"}, json.dumps({"query": "SELECT ?s WHERE {} LIMIT 5"}))
    assert unbounded_or_unlabelled([good]) == []
    assert unbounded_or_unlabelled([({}, good[1])])
    assert unbounded_or_unlabelled([({"X-Quipu-Operation": "query"}, good[1])])
    assert unbounded_or_unlabelled([(good[0], json.dumps({"query": "SELECT ?s WHERE {}"}))])


def _recorded_reads(monkeypatch):
    from shantytown import quipu_read_budget
    import urllib.request
    seen = []

    def record(url_or_request, *a, **k):
        request = url_or_request
        if isinstance(request, urllib.request.Request) and "/query" in request.full_url:
            seen.append((dict(request.header_items()), (request.data or b"").decode()))
        raise OSError("no Quipu in this test")
    monkeypatch.setattr(quipu_read_budget, "open_read", lambda url, request, **k: record(request))
    monkeypatch.setattr(urllib.request, "urlopen", record)
    return seen


@pytest.mark.parametrize("children", [None, lambda ids: {i: 0 for i in ids}],
                         ids=["no-children-reader", "children-reader"])
def test_velocity_binding_issues_no_unbounded_or_unlabelled_quipu_read(
        tmp_path, monkeypatch, children):
    seen = _recorded_reads(monkeypatch)
    _binding(tmp_path, monkeypatch, Tracker(children))
    assert unbounded_or_unlabelled(seen) == []


def test_velocity_sources_declare_operation_and_limit_on_any_quipu_query():
    """Static: SPARQL in the velocity path is bounded; HTTP reads are labelled."""
    sources = [Path(cv.__file__).read_text()]
    import inspect
    sources.append(inspect.getsource(cli._crew_velocity))
    for text in sources:
        for select in re.findall(r"SELECT\b[^\"']*", text):
            assert _LIMIT.search(select), select
        if "urlopen" in text or "open_read" in text:
            assert "X-Quipu-Operation" in text or "declared_read_operation" in text
