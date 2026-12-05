"""Assignment intent survives full or unknown advisory capacity."""
from argparse import Namespace
import json
from types import SimpleNamespace

import pytest

from shantytown import cli, work_item
from shantytown.dispatch import Dispatcher
from shantytown.files import FilesRegistry, FilesTracker
from shantytown.plate_capacity import guard_producers, size
from shantytown.producer_capacity import run
from shantytown.tmux import NullPanes


def world(tmp_path):
    root = tmp_path / 'world'
    crew = root / 'crew'
    crew.mkdir(parents=True)
    (crew / 'worker.json').write_text(json.dumps({'pane': '%1'}))
    tracker = FilesTracker(root / 'items')
    for i in range(10):
        tracker.create(f'Work {i}', assignee='worker')
    return root, tracker


def test_go_to_full_plate_assigns_and_warns(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('HOME', str(tmp_path))
    root, tracker = world(tmp_path)
    item = tracker.create('More work')
    panes = NullPanes()
    Dispatcher(FilesRegistry(root / 'crew'), tracker, panes).go(item.id, 'worker')
    assert tracker.get(item.id).assignee == 'worker'
    assert panes.sent
    assert size(tracker, 'worker') == 11
    assert 'plate capacity warning:' in capsys.readouterr().err
    assert not (tmp_path / '.local/state/shantytown/plate-capacity').exists()


def test_task_keeps_requested_owner_at_capacity(tmp_path, capsys):
    root, tracker = world(tmp_path)
    assert cli.main(['--root', str(root), 'task', '-a', 'worker', 'More work']) == cli.OK
    assert size(tracker, 'worker') == 11
    assert 'plate capacity warning:' in capsys.readouterr().err


def test_claim_and_producer_keep_full_assignment(tmp_path, capsys):
    _, tracker = world(tmp_path)
    guard_producers(tracker, lambda *args: pytest.fail('no pool notice'))
    item = tracker.create('More work', assignee='worker')
    assert tracker.get(item.id).assignee == 'worker'
    unowned = tracker.create('Claim me')
    result = work_item.command(Namespace(item=unowned.id, item_action='update',
        dry_run=False, assignee='worker', status='in_progress'), tracker)
    assert result['result'] == 'verified'
    assert tracker.get(unowned.id).status == 'in_progress'
    assert size(tracker, 'worker') == 12
    assert 'plate capacity warning:' in capsys.readouterr().err


def test_sdk_preserves_arguments_and_executes_once_at_capacity(tmp_path, capsys):
    _, tracker = world(tmp_path)
    calls = []
    args = ['create', 'More work', '--assignee', 'worker', '--json']
    def execute(arguments):
        calls.append(arguments)
        return SimpleNamespace(returncode=0, stdout='{}')
    run(args, tracker, execute, lambda *args: pytest.fail('no pool notice'))
    assert calls == [args]
    assert 'plate capacity warning:' in capsys.readouterr().err


def test_unknown_capacity_warns_without_blocking_write(tmp_path, capsys):
    _, tracker = world(tmp_path)
    tracker.capacity_rows = lambda owner: (_ for _ in ()).throw(OSError('unavailable'))
    guard_producers(tracker, lambda *args: None)
    item = tracker.create('More work', assignee='worker')
    assert tracker.get(item.id).assignee == 'worker'
    assert 'UNKNOWN' in capsys.readouterr().err
