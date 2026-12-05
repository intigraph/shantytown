"""SDK argument and write-outcome controls."""
from argparse import Namespace
import json
from subprocess import CompletedProcess

import pytest

from shantytown.answer import Answer
from shantytown.dispatch import Dispatcher
from shantytown.files import FilesRegistry, FilesTracker
from shantytown.plate_capacity import CapacityUnknown, PlateFull, ensure_room, guard_producers, size
from shantytown.producer_capacity import run
from shantytown.sd import SdTracker
from shantytown.tmux import NullPanes
from shantytown.work_item import command


def world(tmp_path, monkeypatch, count=10):
    monkeypatch.setenv('HOME', str(tmp_path))
    tracker = FilesTracker(tmp_path / 'items')
    for i in range(count):
        tracker.create(f'Work {i}', assignee='worker', priority=2)
    return tracker


def assign(tracker, item):
    return command(Namespace(item=item.id, item_action='update', dry_run=False,
                             assignee='worker', status='in_progress', priority=None), tracker)


def test_sdk_allowed_unknown_commit_is_not_retried(tmp_path, monkeypatch):
    tracker = world(tmp_path, monkeypatch, count=9)
    urgent = tracker.create('Incident', priority=0)
    calls = []
    def execute(argv):
        calls.append(argv)
        tracker.update(urgent.id, assignee='worker')
        raise TimeoutError('response lost after commit')
    with pytest.raises(TimeoutError):
        run(['update', urgent.id, '--assignee', 'worker'], tracker, execute, lambda *a: None)
    assert len(calls) == 1 and size(tracker, 'worker') == 10


@pytest.mark.parametrize('priority', ['P2', 'p2', '0002', ' +02 ', '\t p4 \n'])
def test_sdk_valid_priority_preserves_original_argv_below_cap(tmp_path, monkeypatch, priority):
    tracker = world(tmp_path, monkeypatch, count=9)
    arguments = ['create', 'Work', '--assignee', 'worker', '--priority', priority]
    calls = []
    run(arguments, tracker,
        lambda argv: calls.append(argv) or CompletedProcess(argv, 0, '{}', ''),
        lambda *a: pytest.fail('below cap'))
    assert calls == [arguments]


@pytest.mark.parametrize('priority', ['', 'P', 'Pp0', '5', 'P5', '-0', 'P-1', '++0', '１', '1.0'])
def test_sdk_invalid_priority_refuses_before_transport(tmp_path, monkeypatch, priority):
    tracker = world(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match='unsupported producer priority'):
        run(['create', 'Incident', '--assignee', 'worker', '--priority', priority], tracker,
            lambda argv: pytest.fail('invalid priority must not reach SDK'), lambda *a: None)
