"""One unclear read of one pane voided the whole idle count, and nothing said
whose pane it was. An UNSURE pane is now read once more inside the same run.
Unknown stays unknown: a pane that is still unclear never becomes a zero, and
never a count that quietly leaves its worker out, in either kind of run."""
from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from shantytown import busy_wait, idle_work, triage
from shantytown.answer import Answer
from shantytown.notify import IdleFleetAlerter
from shantytown.protocols import Agent

IDLE = "❯ \n  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents"
BUSY = "✻ Envisioning… (12s · esc to interrupt)"
UNCLEAR = "private-pane-text"
NOW = 5000.0
OLD = 4000.0


class _Clock:
    """time, as idle_work sees it: sleeping only moves the clock."""

    def __init__(self):
        self.mono, self.slept = 0.0, []

    def time(self):
        return NOW

    def monotonic(self):
        return self.mono

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.mono += seconds


class _Reg:
    def __init__(self, cards):
        self._cards = {card.name: card for card in cards}

    def all(self):
        return Answer.complete_read(list(self._cards.values()), how="test registry")

    def get(self, name):
        return self._cards[name]


class _Panes:
    """Each pane answers its frames in order, then repeats the last one."""

    def __init__(self, clock, frames, cmdline):
        self.clock, self.frames, self._cmdline = clock, frames, cmdline
        self.reads, self.second_s, self.dark = [], 0, set()

    def exists(self, pane):
        return pane in self.frames

    def capture(self, pane, history=0, attrs=False, *, timeout=None, check=False):
        frame = self.frames[pane][min(self.reads.count(pane), len(self.frames[pane]) - 1)]
        self.reads.append(pane)
        if timeout is not None:                       # only a second look is bounded
            if self.second_s > timeout:
                self.clock.mono += timeout
                raise subprocess.TimeoutExpired("capture", timeout)
            self.clock.mono += self.second_s
        if isinstance(frame, Exception):
            raise frame
        return frame

    def cmdline(self, pane):
        return None if pane in self.dark else self._cmdline


class _Runtime:
    def shows_ready_ui(self, screen):
        return "shift+tab" in screen


@pytest.fixture(params=["held", "ordinary"])
def world(request, tmp_path, monkeypatch):
    """The same fleet under a held run and an ordinary one: every test in this
    file runs in both, so the two cannot disagree about what counts."""
    clock = _Clock()
    monkeypatch.setattr(idle_work, "time", clock)
    monkeypatch.setattr(busy_wait, "rows", lambda *a: [])
    monkeypatch.setattr("shantytown.feed_check.haul_governor_verdict", lambda *a: None)
    monkeypatch.setattr("shantytown.feed_check.admitted_haul", lambda rows, *a, **k: rows)
    settings = tmp_path / "worker.settings.json"
    settings.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
        {"type": "command", "command": "python -m shantytown.stop_event send"}]}]}}))
    root = tmp_path / "root"
    idle_work.observe(root, {}, None, None, push=None, log=None, now=OLD)

    def run(frames, *, dark=(), second_s=0, roles=None, ready_error=None):
        panes = _Panes(clock, {f"p-{n}": f for n, f in frames.items()},
                       f"claude --settings {settings}")
        panes.dark, panes.second_s = {f"p-{n}" for n in dark}, second_s
        reg = _Reg([Agent(name=n, role=(roles or {}).get(n, "worker"), pane=f"p-{n}")
                    for n in frames])
        ready = [dict(id=f"work-{n}", title="queued", assignee=n) for n in frames]
        log = []

        def bd_ready():
            if ready_error:
                raise ready_error
            return ready
        alerter = IdleFleetAlerter(root, reg, panes, _Runtime(), bd_ready=bd_ready,
                                   bd_in_progress=lambda cwd: [], log=log.append,
                                   push=lambda *a: None)
        # Delivery is not under test; the ordinary run stops at its audit fence.
        monkeypatch.setattr(alerter, "_prepare_delivery",
                            lambda: ("window", "files", {}, set(), lambda workers: None))
        monkeypatch.setattr("shantytown.feed_check.bd_claim", lambda *a, **k: None)
        monkeypatch.setattr("shantytown.notify.push_to_own_pane", lambda *a, **k: None)
        if request.param == "held":
            try:
                alerter.sweep([], census_only=True)
            except idle_work.CensusIncomplete as exc:
                log.append(str(exc))
                idle_work.record_failure(root, exc.stage, exc.reason, workers=exc.workers)
        else:
            alerter.sweep([])
        note = root / "notify/idle-work-failure.json"
        looks = root / "notify/idle-work-second-looks.jsonl"
        out = SimpleNamespace(
            census=json.loads((root / "notify/idle-work.json").read_text()),
            failure=json.loads(note.read_text()) if note.exists() else None,
            looks=[json.loads(line) for line in looks.read_text().splitlines()]
            if looks.is_file() else [],
            log="\n".join(log), panes=panes, clock=clock)
        for path in (root / "notify").iterdir():      # never pane contents
            assert path.is_dir() or UNCLEAR not in path.read_text()
        assert UNCLEAR not in out.log
        return out

    run.root = root
    return run


def _unknown(result, workers):
    """The last complete count is untouched, and the failure names who and why."""
    assert result.census["samples"] == [[OLD, 0]]
    assert result.census["checked_at"] == OLD
    assert result.failure == dict(stage="workers", reason="pane_unknown", at=NOW,
                                  workers=workers)
    for name, why in workers.items():
        assert f"{name}:{why}" in result.log


def test_unclear_once_then_clear_is_a_valid_count(world):
    got = world({"ada": [UNCLEAR, IDLE], "bob": [IDLE]})
    assert got.census["samples"][-1] == [NOW, 2]
    assert set(got.census["agents"]) == {"ada", "bob"}
    assert got.failure is None
    # Only the unclear pane was read again, once, after one wait.
    first_stage = got.panes.reads[:3]
    assert first_stage == ["p-ada", "p-bob", "p-ada"]
    assert got.clock.slept == [idle_work.SECOND_LOOK_AFTER_S]
    assert got.looks == [dict(at=NOW, worker="ada", result="clear")]


def test_unclear_then_busy_is_counted_as_busy(world):
    got = world({"ada": [UNCLEAR, BUSY], "bob": [IDLE]})
    assert got.census["samples"][-1] == [NOW, 1]
    assert set(got.census["agents"]) == {"bob"}


def test_unclear_twice_is_unknown_and_names_the_worker(world):
    got = world({"ada": [UNCLEAR], "bob": [IDLE]})
    _unknown(got, {"ada": "pane_unclear"})
    assert got.panes.reads[:3] == ["p-ada", "p-bob", "p-ada"]
    assert got.looks == [dict(at=NOW, worker="ada", result="still unclear")]


def test_two_unclear_panes_share_one_wait_and_are_both_named(world):
    got = world({"ada": [UNCLEAR], "bob": [UNCLEAR]})
    _unknown(got, {"ada": "pane_unclear", "bob": "pane_unclear"})
    assert got.clock.slept == [idle_work.SECOND_LOOK_AFTER_S]


def test_one_of_two_unclear_panes_clearing_is_still_unknown(world):
    got = world({"ada": [UNCLEAR, IDLE], "bob": [UNCLEAR]})
    _unknown(got, {"bob": "pane_unclear"})
    assert [(r["worker"], r["result"]) for r in got.looks] == [
        ("ada", "clear"), ("bob", "still unclear")]


def test_unreadable_wiring_is_unknown_without_a_second_look(world):
    got = world({"ada": [IDLE], "bob": [IDLE]}, dark=["ada"])
    _unknown(got, {"ada": "wiring_unreadable"})
    assert got.clock.slept == [] and got.looks == []


def test_time_limit_during_the_second_look_is_unknown(world):
    got = world({"ada": [UNCLEAR, IDLE], "bob": [UNCLEAR, IDLE]}, second_s=60)
    _unknown(got, {"ada": "second_look_timeout", "bob": "second_look_timeout"})
    assert got.clock.mono <= idle_work.SECOND_LOOKS_BUDGET_S
    assert [r["result"] for r in got.looks] == ["still unclear"] * 2


def test_a_failed_second_read_is_unknown(world):
    got = world({"ada": [UNCLEAR, OSError(UNCLEAR)], "bob": [IDLE]})
    _unknown(got, {"ada": "pane_unreadable"})


def test_an_unclear_lead_voids_the_count_too(world):
    got = world({"ada": [UNCLEAR], "bob": [IDLE]}, roles={"ada": "lead"})
    assert got.census["samples"] == [[OLD, 0]]
    assert (got.failure["stage"], got.failure["workers"]) == ("leads", {"ada": "pane_unclear"})


def test_a_later_failure_in_the_same_run_keeps_the_name(world):
    got = world({"ada": [UNCLEAR], "bob": [IDLE]}, ready_error=TimeoutError("slow"))
    assert got.census["samples"] == [[OLD, 0]]
    assert got.failure["workers"] == {"ada": "pane_unclear"}


@pytest.mark.parametrize("frames,count", [
    ({"ada": [BUSY], "bob": [IDLE]}, 1), ({"ada": [BUSY], "bob": [BUSY]}, 0),
    ({"ada": [IDLE], "bob": [IDLE]}, 2)])
def test_clear_panes_count_as_before_with_no_second_look(world, frames, count):
    got = world(frames)
    assert got.census["samples"][-1] == [NOW, count]
    assert got.failure is None and got.looks == [] and got.clock.slept == []


def test_an_unwritable_look_record_does_not_change_the_count(world, capsys):
    (world.root / "notify/idle-work-second-looks.jsonl").mkdir()
    got = world({"ada": [UNCLEAR, IDLE], "bob": [IDLE]})
    assert got.census["samples"][-1] == [NOW, 2]
    assert got.failure is None
    assert "second look not recorded" in capsys.readouterr().err


def test_worker_names_never_become_metric_labels(world):
    world({"ada": [UNCLEAR]})
    published = idle_work.metrics(world.root, now=NOW)
    assert 'census_failure_timestamp_seconds{stage="workers",reason="pane_unknown"}' in published
    assert "ada" not in published


def _codex_world(monkeypatch):
    from shantytown import feed_check
    monkeypatch.setattr("shantytown.harness.name_for", lambda card, root=None: "codex")
    monkeypatch.setattr("shantytown.runtime.live_wiring",
                        lambda pane, read: SimpleNamespace(directions={"send", "haul"}))
    return feed_check


@pytest.mark.parametrize("frames,names,unknown", [
    ([UNCLEAR, IDLE], ["ada"], {}), ([UNCLEAR], [], {"ada": "pane_unclear"})])
def test_a_continuation_pane_gets_the_same_second_look(
        tmp_path, monkeypatch, frames, names, unknown):
    feed_check, clock = _codex_world(monkeypatch), _Clock()
    monkeypatch.setattr(idle_work, "time", clock)
    panes = _Panes(clock, {"p-ada": frames}, "codex")
    reg = _Reg([Agent(name="ada", role="worker", pane="p-ada")])
    active = [dict(id="work", title="active", assignee="ada")]
    looks = idle_work.PaneLooks(tmp_path)

    def read(**kw):
        return feed_check.idle_resumable_codex(reg, panes, _Runtime(), active,
                                               root=tmp_path, looks=looks, **kw)
    assert read() == names
    assert looks.unknown == unknown
    if unknown:
        with pytest.raises(feed_check.PaneUnknown) as raised:
            read(strict=True)
        assert raised.value.workers == unknown
        assert len(looks._looked) == 1 and clock.slept == [idle_work.SECOND_LOOK_AFTER_S]


def test_all_second_looks_of_one_run_share_one_limit(tmp_path, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(idle_work, "time", clock)
    looks = idle_work.PaneLooks(tmp_path)

    def slow(pane, *, timeout):
        clock.mono += min(timeout, 6)
        return triage.IDLE
    first, second = (Agent(name=n, role="worker", pane=n) for n in ("ada", "bob"))
    assert looks.settle([(first, triage.UNSURE)], slow) == [(first, triage.IDLE)]
    assert looks.settle([(second, triage.UNSURE)], slow) == [(second, triage.UNSURE)]
    assert looks.unknown == {"bob": "second_look_timeout"}
    assert clock.mono <= idle_work.SECOND_LOOKS_BUDGET_S
