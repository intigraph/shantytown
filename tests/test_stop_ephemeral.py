"""`st agent stop` on an ephemeral job ends the JOB, not just its pane.

The old stop killed the pane and left the ledger `live`: the job held a pool slot
with no process behind it, and queued work waited until a reaper noticed.
"""
import json

import pytest

from shantytown import cli, ephemeral as eph
from shantytown.events import FilesEvents

from test_ephemeral import _st, store  # noqa: F401


def _stop(root, *args):
    return cli.main(["--root", str(root), "agent", "stop", *args])


@pytest.fixture
def job(store, monkeypatch):
    root, panes, launched = store                    # config max_agents = 1
    monkeypatch.setattr(eph, "kick_drain", lambda r: None)
    assert _st(root, "--ephemeral", "--job", "task", "--repo", "o/n", "--item", "it-1") == cli.OK
    (rec,) = eph.live(root)
    assert eph.free_slots(root) == 0
    return root, panes, launched, rec["name"]


def _untouched(root, panes, name):
    return (eph.read(root, name)["state"] == eph.LIVE and panes.exists(f"st-{name}")
            and eph.free_slots(root) == 0)


def test_stop_ends_the_ledger_reports_and_frees_the_slot(job, capsys):
    root, panes, launched, name = job
    assert _stop(root, name, "--reason", "wrong branch") == cli.OK
    done = eph.read(root, name)
    assert done["state"] == eph.DONE
    assert done["result"]["cause"] == "stopped"
    assert done["result"]["summary"].startswith("stopped by boss: wrong branch")
    assert not panes.exists(f"st-{name}")
    assert not (root / "crew" / f"{name}.json").exists()
    assert [e.frm for e in FilesEvents(root / "events").pending("boss")] == [name]
    assert eph.live(root) == [] and eph.free_slots(root) == 1
    # The slot is usable, not merely uncounted: at cap 1 this would have queued.
    assert _st(root, "--ephemeral", "--job", "task", "--repo", "o/n", "--item", "it-2") == cli.OK
    assert len(launched) == 2 and eph.tickets(root) == []


def test_stop_starts_the_job_queued_behind_it(job, monkeypatch):
    root, _panes, launched, name = job
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")
    monkeypatch.setattr(eph, "kick_drain", lambda r: _st(r, "--drain"))
    assert _st(root, "--ephemeral", "--job", "task", "--repo", "o/n", "--item", "it-2") == cli.OK
    assert len(eph.tickets(root)) == 1 and len(launched) == 1
    assert _stop(root, name) == cli.OK
    (second,) = eph.live(root)
    assert second["item"] == "it-2" and eph.tickets(root) == []


def test_stop_ends_a_job_whose_pane_is_already_gone(job):
    """The state the old stop left behind; stopping again must now repair it."""
    root, panes, _launched, name = job
    panes.kill_session(f"st-{name}")
    assert _stop(root, name) == cli.OK
    assert eph.read(root, name)["state"] == eph.DONE and eph.free_slots(root) == 1


def test_a_repeated_stop_is_refused_and_reports_nothing_twice(job, capsys):
    root, _panes, _launched, name = job
    assert _stop(root, name) == cli.OK
    first = eph.read(root, name)
    capsys.readouterr()
    assert _stop(root, name, "--reason", "again") == cli.REFUSED
    assert "is not a live ephemeral job" in capsys.readouterr().err
    assert eph.read(root, name) == first
    assert len(FilesEvents(root / "events").pending("boss")) == 1
    assert eph.free_slots(root) == 1


def test_dry_run_changes_nothing(job, capsys):
    root, panes, _launched, name = job
    assert _stop(root, name, "--dry-run") == cli.OK
    assert f"would stop {name}" in capsys.readouterr().out
    assert _untouched(root, panes, name)


@pytest.mark.parametrize("flags", [("--after-turn",), ("--repool-work",),
                                   ("--resume-at", "2999-01-01T00:00:00Z")])
def test_crew_only_flags_are_refused_with_the_right_command(job, capsys, flags):
    root, panes, _launched, name = job
    assert _stop(root, name, *flags) == cli.REFUSED
    err = capsys.readouterr().err
    assert flags[0] in err and f"st agent spawn --stop {name}" in err
    assert _untouched(root, panes, name)


def test_a_worker_cannot_end_a_job_through_agent_stop(job, monkeypatch, capsys):
    root, panes, _launched, name = job
    (root / "crew" / "wkr.json").write_text(json.dumps({"role": "worker", "pane": "st-wkr"}))
    panes.verified_actor = "wkr"
    monkeypatch.setenv("SHANTY_AGENT", "wkr")
    assert _stop(root, name) == cli.REFUSED
    assert "not the administrator or a lead" in capsys.readouterr().err
    assert _untouched(root, panes, name)


def test_an_unreadable_job_record_stops_nothing(job, capsys):
    root, panes, _launched, name = job
    eph.record_path(root, name).write_text("{not json")
    assert _stop(root, name) == cli.CANNOT_TELL
    assert "nothing was stopped" in capsys.readouterr().err
    assert panes.exists(f"st-{name}")
