"""st go, at the CLI level: an unverified send must be a clean exit 2, not a crash.

Dispatch (#2) correctly RAISES SendUnverified when the pane does not confirm the
send. But _cmd_go was catching only TriageRefused/LookupError, so SendUnverified
propagated as an UNCAUGHT TRACEBACK (exit 1) — found by the full-cycle
validation against a real pane that could not echo. The exception's own docstring
pins it to exit 2 (could-not-tell); this proves the CLI honors that.
"""
from __future__ import annotations
import json

import pytest
from pathlib import Path

import shantytown.cli as cli
from shantytown.cli import main, OK, REFUSED, CANNOT_TELL
from test_dispatch_binding import ReceivingPanes as NullPanes


@pytest.fixture(autouse=True)
def isolated_capacity_lock(tmp_path, monkeypatch):
    # Dispatch locks must not write to the operator's real home during tests.
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))


def _root(tmp_path: Path) -> Path:
    root = tmp_path / ".shanty"
    (root / "crew").mkdir(parents=True)
    (root / "crew" / "ellie.json").write_text(json.dumps({"role": "worker", "pane": "%5"}))
    (root / "items").mkdir()
    (root / "items" / "item-1.json").write_text(
        json.dumps({"title": "Restore the den", "status": "open"}))
    return root


def test_go_returns_2_on_a_dropped_send_not_a_traceback(tmp_path, monkeypatch, capsys):
    root = _root(tmp_path)
    # drops=True: send-keys "succeeds" but the pane never shows the work -> verify
    # fails -> SendUnverified. The CLI must render this as could-not-tell, not crash.
    monkeypatch.setattr(cli, "Tmux", lambda *a, **k: NullPanes(screen="", drops=True))
    rc = main(["--root", str(root), "go", "item-1", "ellie"])
    assert rc == CANNOT_TELL
    err = capsys.readouterr().err
    assert "could not tell" in err
    assert "check delivery and custody before retrying" in err
    assert "re-dispatch" not in err
    # and, per verify-then-record, the item was NOT marked in_progress
    assert json.loads((root / "items" / "item-1.json").read_text())["status"] == "open"


def test_go_returns_0_when_the_send_lands(tmp_path, monkeypatch):
    """Positive control: the same path returns 0 when the pane DOES confirm — so
    the exit-2 above is the drop, not a gate that always fires."""
    root = _root(tmp_path)
    monkeypatch.setattr(cli, "Tmux", lambda *a, **k: NullPanes(screen=""))   # echoes
    rc = main(["--root", str(root), "go", "item-1", "ellie"])
    assert rc == OK
    assert json.loads((root / "items" / "item-1.json").read_text())["status"] == "in_progress"


# --- #5: a RESTART verdict must name the remedy, now that one exists ---------

def test_restart_verdict_names_the_commands_that_fix_it(tmp_path, monkeypatch, capsys):
    """GitHub #5's complaint was that shantytown could DIAGNOSE a wedged session
    and then not act on it, because new/stop did not exist. They exist now, so a
    RESTART refusal points at them by name rather than dead-ending in a verdict.

    We deliberately do NOT relaunch inside `go`: killing an agent as a side
    effect of dispatching work is precisely the act that must stay explicit.
    """
    root = _root(tmp_path)
    # "[Process completed]" in the pane tail is the wedged marker -> RESTART.
    monkeypatch.setattr(cli, "Tmux",
                        lambda *a, **k: NullPanes(screen="[Process completed]"))
    rc = main(["--root", str(root), "go", "item-1", "ellie"])
    assert rc == REFUSED
    err = capsys.readouterr().err
    assert "RESTART" in err
    assert "st agent stop ellie" in err and "st agent new ellie" in err, (
        "a RESTART verdict that does not name the remedy is the #5 dead end"
    )
    assert "never handoff" in err
    # and, as with every refusal, nothing was written
    assert json.loads((root / "items" / "item-1.json").read_text())["status"] == "open"


def test_the_remedy_line_is_specific_to_RESTART(tmp_path, monkeypatch, capsys):
    """Positive control: an in-flight pane is ALSO a refusal, and stopping the
    agent is the wrong advice there — it is working. If the remedy printed on
    every refusal it would be noise, and worse, dangerous noise."""
    root = _root(tmp_path)
    monkeypatch.setattr(cli, "Tmux",
                        lambda *a, **k: NullPanes(screen="esc to interrupt"))
    rc = main(["--root", str(root), "go", "item-1", "ellie"])
    assert rc == REFUSED
    err = capsys.readouterr().err
    assert "REFUSE" in err
    assert "st agent stop" not in err, "told the operator to kill an agent that is mid-flight"


def test_a_successful_dispatch_publishes_the_agents_plate(tmp_path, monkeypatch):
    """THE GAP aegis-qdjof LEFT OPEN. `plate_publish.publish` had exactly one
    caller — `st anchor` — so a freshly dispatched agent's plate still named its
    PREVIOUS item until it happened to anchor, and an agent that never anchored
    never updated at all.

    That is not a cosmetic lag. Every yupana surface keyed on the plate — the
    guard's scope check, the `item` on every spool record, the work-item
    briefing, the out-of-ground notice — would attribute the agent's actions to
    the wrong piece of work, plausibly, which is the dangerous kind of wrong.
    The module's own docstring claimed the publisher "rewrites the plate at
    every point it resolves one"; assignment is the point where it resolves one
    most authoritatively, and it was not writing there.
    """
    from shantytown import plate_publish
    root = _root(tmp_path)
    monkeypatch.setattr(cli, "Tmux", lambda *a, **k: NullPanes(screen=""))
    assert main(["--root", str(root), "go", "item-1", "ellie"]) == OK
    assert plate_publish.read(root, "ellie") == "item-1"


def test_a_REFUSED_dispatch_publishes_nothing(tmp_path, monkeypatch):
    """The control, and the invariant that matters more than the one above. A
    dispatch that wrote nothing and sent nothing must not put an item on a plate
    the agent was never given — that would manufacture exactly the false
    attribution the publish exists to prevent.

    An unverified send is the sharpest case: the tracker was deliberately left
    untouched, so a plate written here would be the ONLY record claiming the
    agent holds this work.
    """
    from shantytown import plate_publish
    root = _root(tmp_path)
    monkeypatch.setattr(cli, "Tmux", lambda *a, **k: NullPanes(screen="", drops=True))
    assert main(["--root", str(root), "go", "item-1", "ellie"]) == CANNOT_TELL
    assert plate_publish.read(root, "ellie") is None


def test_hint_unknown_preserves_one_verified_dispatch(tmp_path, monkeypatch, capsys):
    from shantytown import entity_suggest
    root = _root(tmp_path)
    panes = NullPanes(screen='')
    monkeypatch.setattr(cli, 'Tmux', lambda *a, **k: panes)
    seen = []
    def suggest(root, item, *, tracker):
        seen.append(tracker.get(item))
        return entity_suggest.Suggestion(note='UNKNOWN: authoritative work-item read unavailable')
    monkeypatch.setattr(cli.entity_suggest, 'suggest', suggest)
    assert main(['--root', str(root), 'go', 'item-1', 'ellie']) == OK
    assert len(seen) == 1 and seen[0].id == 'item-1'
    assert json.loads((root / 'items' / 'item-1.json').read_text())['status'] == 'in_progress'
    output = capsys.readouterr().out
    assert output.count('sent to pane') == 1
    assert 'UNKNOWN' in output


@pytest.mark.parametrize('revision,tx', [(17, 42), (None, None)])
def test_dispatch_publishes_snapshot(tmp_path, monkeypatch, revision, tx):
    from shantytown.dispatch import Dispatcher
    from shantytown.protocols import WorkItem
    from shantytown import plate_publish
    root = _root(tmp_path)
    monkeypatch.setattr(cli, 'Tmux', lambda *a, **k: NullPanes(screen=''))
    go = Dispatcher.go
    def dispatched(self, *args, **kwargs):
        plan = go(self, *args, **kwargs)
        plan.binding_item = WorkItem(plan.item_id, revision=revision, tx=tx)
        return plan
    monkeypatch.setattr(Dispatcher, 'go', dispatched)
    assert main(['--root', str(root), 'go', 'item-1', 'ellie']) == OK
    data = json.loads(plate_publish.plate_path(root, 'ellie').read_text())
    assert (data['source'], data['revision'], data['tx']) == ('dispatch', revision, tx)
    assert data['session'] is None
    assert plate_publish.read(root, 'ellie') == 'item-1'


def test_dispatch_plate_write_failure_keeps_success(tmp_path, monkeypatch, capsys):
    root = _root(tmp_path)
    monkeypatch.setattr(cli, 'Tmux', lambda *a, **k: NullPanes(screen=''))
    monkeypatch.setattr(cli.plate_publish, 'publish_id', lambda *a, **k: False)
    assert main(['--root', str(root), 'go', 'item-1', 'ellie']) == OK
    assert 'item-1 -> ellie' in capsys.readouterr().out
