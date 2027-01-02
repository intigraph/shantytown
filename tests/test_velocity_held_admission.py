"""The crew velocity census a held tend pass reads, apart from launch admission.

A pass refused by a busy launch admission used to publish no velocity at all,
so the consumer expired the census while the fleet was busiest. The held pass
now reads one census, and these tests pin what that census must never do:
change the pass's admission result, outlive its read budget, or write to the
tracker. Each control is also shown saying no.
"""
from __future__ import annotations

import json
import socket
import subprocess
import sys
import urllib.error
from types import SimpleNamespace

import pytest

from shantytown import cli, config, crew_velocity as cv, velocity_forge as vf
from shantytown import tend as tend_mod
from shantytown.answer import Answer
from tests.test_crew_velocity_controls import WHOLE, Tracker
from tests.test_tend import _Args, _Panes, _roster


def _velocity_toml(root, extra=""):
    (root / "shantytown.toml").write_text(
        '[velocity]\ncensus = "%s"\nrepos = ["github.com/o/r"]\n%s'
        % (root / "out" / "v.json", extra))


def _held_pass(tmp_path, monkeypatch, *, duties, velocity, configured=True):
    """One tend pass whose launch admission is busy; returns (rc, order)."""
    from shantytown import fleet_governor, stranded_adapter
    root = _roster(tmp_path, {"w": {"role": "worker", "pane": "p-w"}})
    if configured:
        _velocity_toml(root)
    monkeypatch.setattr(cli, "Tmux", lambda *a, **k: _Panes())
    monkeypatch.setenv("SHANTY_STRANDED_WORK", "release")
    monkeypatch.setattr(cli, "runs_fleet_sweeps", lambda *a, **k: True)
    monkeypatch.setattr(tend_mod.Tender, "pass_over", lambda *a, **k: pytest.fail("launch"))
    order = []

    def busy(*args, **kwargs):
        order.append("admission refused")
        raise fleet_governor.AdmissionUnavailable("account admission busy")

    def census(root, registry, tracker, panes, inbox, *, census_only):
        order.append("duty census")
        if duties == "failed":
            raise ValueError("inventory unavailable")
        return []

    def crew_velocity(*args, **kwargs):
        order.append(("velocity", kwargs.get("read_only"), type(kwargs.get("budget"))))
        return velocity(kwargs)

    monkeypatch.setattr(fleet_governor, "admission_lock", busy)
    monkeypatch.setattr(stranded_adapter, "sweep", census)
    monkeypatch.setattr(cli, "_crew_velocity", crew_velocity)
    return cli._tend_once(_Args(root, backend="files")), order


def _raises(kwargs):
    raise urllib.error.URLError(socket.timeout("timed out"))


def _partial(kwargs):
    kwargs["on_failure"](cv.failure("ready", cv.BudgetSpent("census read budget spent")))
    return "crew velocity: census PARTIAL (census read budget spent)"


def _complete(kwargs):
    return "crew velocity: census published"


@pytest.mark.parametrize("duties,rc", [("published", cli.CANNOT_TELL), ("failed", cli.REFUSED)])
@pytest.mark.parametrize("velocity", [_raises, _partial, _complete],
                         ids=["raises", "partial", "complete"])
def test_velocity_failure_never_changes_the_admission_decision(
        tmp_path, monkeypatch, capsys, duties, rc, velocity):
    got, order = _held_pass(tmp_path, monkeypatch, duties=duties, velocity=velocity)
    assert got == rc
    # The launch was refused before any velocity read, and the duty census
    # decided the result before the velocity census started.
    assert order == ["admission refused", "duty census", ("velocity", True, vf.Budget)]
    err = capsys.readouterr().err
    if velocity is _complete:
        assert "admission held, read-only velocity census published" in err
    else:
        expected = "stage=setup reason=timeout" if velocity is _raises else "stage=ready reason=timeout"
        assert f"admission held, velocity census PARTIAL ({expected})" in err
        assert "timed out" not in err.split("velocity census PARTIAL")[1].splitlines()[0]


def test_held_pass_reads_no_velocity_when_it_is_unconfigured(tmp_path, monkeypatch):
    """The control: the read above happens because velocity is configured."""
    rc, order = _held_pass(tmp_path, monkeypatch, duties="published",
                           velocity=_complete, configured=False)
    assert rc == cli.CANNOT_TELL
    assert order == ["admission refused", "duty census"]


def test_normal_pass_reads_velocity_only_after_launch(tmp_path, monkeypatch):
    """On an admitted pass the velocity reads come after the launch decision."""
    root = _roster(tmp_path, {"w": {"role": "worker", "pane": "p-w"}})
    _velocity_toml(root)
    monkeypatch.setattr(cli, "Tmux", lambda *a, **k: _Panes())
    monkeypatch.setattr(cli, "runs_fleet_sweeps", lambda *a, **k: True)
    order = []
    real = tend_mod.Tender.pass_over

    def pass_over(self, *a, **k):
        order.append("launch")
        return real(self, *a, **k)

    def crew_velocity(*a, **k):
        order.append("velocity")
        raise TimeoutError("forge read timed out")

    monkeypatch.setattr(tend_mod.Tender, "pass_over", pass_over)
    monkeypatch.setattr(cli, "_crew_velocity", crew_velocity)
    cli._tend_once(_Args(root, backend="files"))
    assert order == ["launch", "velocity"]


# ---------------------------------------------------------------- read budget

def _binding(tmp_path, monkeypatch, tracker, toml="", **kwargs):
    from shantytown import ephemeral as eph
    _velocity_toml(tmp_path, toml)
    with (tmp_path / "shantytown.toml").open("a") as stream:
        stream.write(f'accepted_scope."w-1" = {{ revision = 3, proof = "{WHOLE.proof}", children = [] }}\n')
    cfg = config.load(tmp_path)
    (tmp_path / "dispatch-receipts").mkdir(exist_ok=True)
    record = {"item": "w-1", "repo": "o/r", "pr": 5, "name": "eph-x", "forge": "github"}
    monkeypatch.setattr(eph, "records", lambda root, include_archive=False, where=None:
                        [r for r in [record] if where is None or where(r)])
    monkeypatch.setattr(eph, "live", lambda root: [])
    monkeypatch.setattr(cli, "_tracker", lambda a, **k: tracker)
    snapshots = []

    def snapshot(a, **kw):
        snapshots.append(1)
        return [{"id": "w-1", "priority": 1, "assignee": "lead-a"}], []

    monkeypatch.setattr(cli, "_priority_snapshot", snapshot)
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
    a = SimpleNamespace(root=str(tmp_path))
    velocity = lambda **k: cli._crew_velocity(a, cfg, [lead], None, {"base": object()},
                                              {"base": verdict}, **k)
    cli._admission_held_velocity(velocity) if kwargs.get("held") else velocity(**kwargs)
    census = json.loads((tmp_path / "out" / "v.json").read_text())
    return census, snapshots


def test_held_census_states_its_read_budget(monkeypatch):
    seen = []

    class Recording(vf.Budget):
        def __init__(self, seconds=vf.CENSUS_BUDGET_S, **kw):
            seen.append(seconds)
            super().__init__(seconds, **kw)

    monkeypatch.setattr(vf, "Budget", Recording)
    cli._admission_held_velocity(lambda **k: k["budget"].timeout() and "ok")
    assert seen == [cli.HELD_VELOCITY_BUDGET_S] == [90]


def test_held_census_stops_reading_once_its_budget_is_spent(tmp_path, monkeypatch, capsys):
    tracker = Tracker(lambda ids: Answer.complete_read(dict.fromkeys(ids, 0), how="fixture"))
    monkeypatch.setattr(cli, "HELD_VELOCITY_BUDGET_S", 0)
    census, snapshots = _binding(tmp_path, monkeypatch, tracker, held=True)
    assert census["complete"] is False
    assert snapshots == []           # no tracker read was started past the budget
    assert "velocity census PARTIAL (stage=ready reason=timeout)" in capsys.readouterr().err
    # The control: with budget left, the same binding reads and completes.
    monkeypatch.setattr(cli, "HELD_VELOCITY_BUDGET_S", 90)
    census, snapshots = _binding(tmp_path, monkeypatch, tracker, held=True)
    assert census["complete"] is True and snapshots == [1]


# ---------------------------------------------------------------- no writes

def test_held_census_writes_nothing_to_the_tracker_even_with_close_stale(tmp_path, monkeypatch):
    tracker = Tracker(lambda ids: Answer.complete_read(dict.fromkeys(ids, 0), how="fixture"))
    census, _ = _binding(tmp_path, monkeypatch, tracker, "close_stale = true\n", held=True)
    assert census["complete"] is True
    assert tracker.writes == []


def test_the_same_census_with_closure_enabled_would_write(tmp_path, monkeypatch):
    """The control: the binding above closes when it is not read-only."""
    tracker = Tracker(lambda ids: Answer.complete_read(dict.fromkeys(ids, 0), how="fixture"))
    _binding(tmp_path, monkeypatch, tracker, "close_stale = true\n", read_only=False)
    assert [name for name, *_ in tracker.writes] == ["fenced_close"]


# ---------------------------------------------------------------- bounded codes

@pytest.mark.parametrize("exc,reason", [
    (urllib.error.URLError(socket.timeout("timed out")), "timeout"),
    (urllib.error.URLError(TimeoutError()), "timeout"),
    (urllib.error.URLError("timed out"), "timeout"),
    (TimeoutError(), "timeout"),
    (subprocess.TimeoutExpired("x", 1), "timeout"),
    (cv.BudgetSpent("census read budget spent"), "timeout"),
    (urllib.error.URLError(ConnectionRefusedError()), "unreadable"),
    (OSError("reset"), "unreadable"),
    (cv.Unknown("truncated page"), "partial"),
    (json.JSONDecodeError("x", "", 0), "malformed"),
    (ValueError("bad"), "invalid"),
    (RuntimeError("boom"), "error"),
], ids=lambda v: v if isinstance(v, str) else type(v).__name__)
def test_failure_reasons_come_from_the_fixed_set(exc, reason):
    assert cv.reason_code(exc) == reason
    assert reason in cv.REASONS


def test_failure_outside_the_fixed_sets_is_refused():
    assert str(cv.Failure("ready", "timeout")) == "stage=ready reason=timeout"
    with pytest.raises(ValueError):
        cv.Failure("ready", "connection reset by peer")
    with pytest.raises(ValueError):
        cv.Failure("somewhere", "timeout")


def test_failure_validation_survives_python_optimisation():
    """An assert would be stripped by -O; the refusal must not be."""
    code = ("from shantytown import crew_velocity as cv\n"
            "try:\n    cv.Failure('somewhere', 'timeout')\n"
            "except ValueError:\n    raise SystemExit(0)\nraise SystemExit(1)\n")
    assert subprocess.run([sys.executable, "-B", "-O", "-c", code]).returncode == 0


def test_partial_census_reports_its_bounded_stage(tmp_path):
    seen = []

    def lanes():
        raise urllib.error.URLError(socket.timeout("timed out"))

    sources = cv.Sources(lanes=lanes, ready_rows=list, leads=dict, repo_events=None,
                         repos=dict, stale=None)
    msg = cv.tend_callback(tmp_path, tmp_path / "v.json", sources, now=1000,
                           on_failure=seen.append)
    assert "census PARTIAL" in msg
    assert seen == [cv.Failure("lanes", "timeout")]
