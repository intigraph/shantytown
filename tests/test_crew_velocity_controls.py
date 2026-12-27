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
from shantytown.answer import Answer
from shantytown import crew_velocity as cv
from shantytown import velocity_forge as vf

SHA = "c" * 40
WHOLE = cv.MergeProof("merged", "o/r", SHA, whole_scope=True, proof=f"o/r#5@{SHA}")


class Board:
    """Model a single transaction so a conflict cannot leave a comment."""

    def __init__(self, item):
        self.item = item
        self.comments, self.closes, self.close_attempts = [], [], []

    def read(self, _item_id):
        return self.item

    def close(self, item_id, body, if_revision, children):
        self.close_attempts.append((item_id, if_revision))
        if self.item.revision != if_revision or self.item.closed_children != children:
            raise cv.CloseConflict(item_id)
        self.closes.append(item_id)
        self.comments.append(body)
        self.item = replace(self.item, status="closed", revision=if_revision + 1,
                            comments=tuple(self.comments))


def _checker(tmp_path, board, name="stale.json"):
    return cv.StaleReady(tmp_path / name, board.read, lambda _id: WHOLE,
                         fences_children=True, close=board.close)


# ---------------------------------------------------------------- (a) children

def test_children_default_is_unknown_not_zero():
    assert cv.ItemRead("w-1", 3, "open").open_children is None
    assert cv.exclusion(cv.ItemRead("w-1", 3, "open")) == "children UNKNOWN"
    # The control says no: a counted zero is not excluded.
    assert cv.exclusion(cv.ItemRead("w-1", 3, "open", open_children=0, closed_children=())) is None


def test_unknown_children_never_close_even_with_every_port_bound(tmp_path):
    board = Board(cv.ItemRead("w-1", 3, "open", open_children=None))
    counts = _checker(tmp_path, board).sweep(["w-1"])
    assert counts == {"merged_on_main": 0, "unverified": 1, "closed": 0}
    assert board.comments == [] and board.close_attempts == []
    # The same item with a counted zero does close, so the refusal above is
    # the UNKNOWN children and not some unrelated block.
    board = Board(cv.ItemRead("w-1", 3, "open", open_children=0, closed_children=()))
    assert _checker(tmp_path, board, "zero.json").sweep(["w-1"])["closed"] == 1


def _binding(tmp_path, monkeypatch, tracker, toml=""):
    from shantytown import ephemeral as eph
    cfg_path = tmp_path / "shantytown.toml"
    cfg_path.write_text('[velocity]\ncensus = "%s"\nrepos = ["github.com/o/r"]\n%s'
                        % (tmp_path / "out" / "v.json", toml))
    with cfg_path.open("a") as stream:
        stream.write(f'accepted_scope."w-1" = {{ revision = 3, proof = "{WHOLE.proof}", children = [] }}\n')
    cfg = config.load(tmp_path)
    (tmp_path / "dispatch-receipts").mkdir(exist_ok=True)
    record = {"item": "w-1", "repo": "o/r", "pr": 5, "name": "eph-x", "forge": "github"}
    monkeypatch.setattr(eph, "records", lambda root, include_archive=False, where=None:
                        [r for r in [record] if where is None or where(r)])
    monkeypatch.setattr(eph, "live", lambda root: [])
    monkeypatch.setattr(cli, "_tracker", lambda a, **k: tracker)
    monkeypatch.setattr(cli, "_priority_snapshot",
                        lambda a, **kw: ([{"id": "w-1", "priority": 1, "assignee": "lead-a"}], []))
    monkeypatch.setattr(cli, "_live_by_governor", lambda *a: {"base": 0})
    monkeypatch.setattr(vf.Forges, "repo_work", lambda *args: None)
    monkeypatch.setattr(vf.Forges, "repo_events",
                        lambda self, source, cutoff: cv.repo_row(cutoff - cv.MERGE_COVERAGE_S - 1,
                                                               [], [], cutoff))
    monkeypatch.setattr(vf.Forges, "prefetch", lambda self, links: None)
    monkeypatch.setattr(vf.Forges, "merge_proof", lambda self, links: WHOLE)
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

    close_fence_covers_children = True

    def stranded_read(self, item_id):
        return {"id": item_id, "revision": 3, "status": "open", "labels": [],
                "dependencies": [], "dependents": [], "comments": []}

    def get(self, _item_id):
        return self.item

    def open_children(self, ids):
        if self._children is None:
            raise AttributeError("no children reader")
        return self._children(ids)

    def __getattr__(self, name):
        if name in ("update", "close", "comment", "add_comment", "fenced_close",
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
    lambda ids: Answer.complete_read({}, how="fixture"),  # missing parent
    lambda ids: Answer.complete_read(dict.fromkeys(ids), how="fixture"),  # explicit UNKNOWN
    lambda ids: Answer.capped(dict.fromkeys(ids, 0), how="fixture", caveat="partial"),
], ids=["timeout", "transport", "incomplete", "partial", "unknown", "capped-zero"])
def test_tend_binding_unreadable_children_count_unverified_never_zero(
        tmp_path, monkeypatch, children):
    tracker = Tracker(children)
    census, ledger = _binding(tmp_path, monkeypatch, tracker, "close_stale = true\n")
    assert census["complete"] is True
    assert census["merged_on_main"] == 0 and census["unverified"] == 1
    assert ledger["w-1"]["state"] == "unverified"
    assert "children" in ledger["w-1"]["why"]
    assert tracker.writes == []


# ---------------------------------------------------------------- (b) revision CAS

@pytest.mark.parametrize("change", [{"revision": 4}, {"closed_children": ("w-2",)}])
def test_moved_fence_refuses_both_comment_and_close(tmp_path, change):
    before = cv.ItemRead("w-1", 3, "open", open_children=0, closed_children=())
    board = Board(replace(before, **change))
    reads = iter([before])
    checker = cv.StaleReady(tmp_path / "stale.json",
                            lambda _id: next(reads, board.item), lambda _id: WHOLE,
                            fences_children=True, close=board.close)
    counts = checker.sweep(["w-1"])
    assert counts["closed"] == 0 and counts["unverified"] == 1
    assert board.close_attempts == [("w-1", 3)]
    assert board.comments == board.closes == []


def test_close_conflict_is_unverified_and_not_retried_blind(tmp_path):
    board = Board(cv.ItemRead("w-1", 3, "open", open_children=0, closed_children=()))
    real_close = board.close

    def close(item_id, reason, if_revision, children):
        board.close_attempts.append((item_id, if_revision))
        raise RuntimeError("CONFLICT")
    board.close = close
    checker = _checker(tmp_path, board)
    assert checker.sweep(["w-1"])["unverified"] == 1
    assert board.item.status == "open" and len(board.close_attempts) == 1
    board.close = real_close
    second = _checker(tmp_path, board).sweep(["w-1"])
    assert second["closed"] == 0 and board.closes == []
    assert board.comments == []


# ---------------------------------------------------------------- (c) off by default

def test_velocity_is_off_in_the_default_configuration(tmp_path):
    cfg = config.load(tmp_path)
    assert cfg.velocity_census == "" and cfg.velocity_writer == ""
    assert cfg.velocity_close_stale is False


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
    calls = _tend(tmp_path, monkeypatch, f'[velocity]\ncensus = "{census}"\nrepos = ["github.com/o/r"]\n')
    assert len(calls) == 1


def test_census_without_closure_opt_in_writes_nothing_to_the_board(tmp_path, monkeypatch):
    tracker = Tracker(lambda ids: Answer.complete_read(dict.fromkeys(ids, 0), how="fixture"))
    census, ledger = _binding(tmp_path, monkeypatch, tracker)
    assert census["complete"] is True and census["merged_on_main"] == 1
    assert tracker.writes == []
    assert ledger["w-1"]["state"] == "observed"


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


def test_velocity_binding_issues_a_bounded_labelled_quipu_read(tmp_path, monkeypatch):
    from shantytown import seeds_plate
    seen = _recorded_reads(monkeypatch)
    proof = SimpleNamespace(graph="https://seeds.local/project/test",
                            quipu_url="https://example.invalid")
    monkeypatch.setattr(seeds_plate, "_query", seeds_plate._query_wire)
    tracker = Tracker(lambda ids: Answer.complete_read(
        seeds_plate.open_children(proof, ids), how="fixture"))
    _binding(tmp_path, monkeypatch, tracker)
    assert len(seen) == 1
    assert unbounded_or_unlabelled(seen) == []


def test_velocity_sources_declare_operation_and_limit_on_any_quipu_query():
    """Static: SPARQL in the velocity path is bounded; HTTP reads are labelled."""
    sources = [Path(cv.__file__).read_text()]
    import inspect
    sources.append(inspect.getsource(cli._crew_velocity_census))
    sources.append(Path(vf.__file__).read_text())
    for text in sources:
        for select in re.findall(r"SELECT\b[^\"']*", text):
            assert _LIMIT.search(select), select
        if "urlopen" in text or "open_read" in text:
            assert "X-Quipu-Operation" in text or "declared_read_operation" in text
