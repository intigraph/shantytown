"""Capacity counting and assignment observation controls."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from shantytown import cli
from shantytown.answer import Answer
from shantytown.dispatch import Dispatcher
from shantytown.files import FilesRegistry, FilesTracker
from shantytown.plate_capacity import CapacityUnknown, PlateFull, ensure_room, size
from shantytown.sd import SdTracker
from shantytown.tmux import NullPanes


def world(tmp_path, count=10):
    root = tmp_path / 'world'
    (root / 'crew').mkdir(parents=True)
    (root / 'crew' / 'worker.json').write_text(json.dumps({'pane': '%1'}))
    tracker = FilesTracker(root / 'items')
    for i in range(count):
        tracker.create(f'Work {i}', assignee='worker')
    return root, tracker


def test_seeds_capacity_uses_the_existing_complete_field_reader():
    tracker = SdTracker.__new__(SdTracker)
    observed = []
    sentinel = object()
    tracker.defer_read = lambda identifier: observed.append(identifier) or sentinel
    assert tracker.capacity_read('seed') is sentinel
    assert observed == ['seed']


def test_ninth_can_become_tenth_and_same_owner_resume_at_ten(tmp_path):
    root, tracker = world(tmp_path, 9)
    pool = tracker.create('Tenth item')
    dispatcher = Dispatcher(FilesRegistry(root / 'crew'), tracker, NullPanes())
    dispatcher.go(pool.id, 'worker')
    assert size(tracker, 'worker') == 10
    dispatcher.go(pool.id, 'worker', dry_run=True)
    assert size(tracker, 'worker') == 10


def test_messages_deferred_terminal_records_and_other_owner_do_not_use_slots(tmp_path):
    root, tracker = world(tmp_path, 0)
    for status in ('open', 'hooked', 'in_progress', 'blocked'):
        tracker.create(status, assignee='rig/worker', status=status)
        # create fixes open in its returned WorkItem; persisted status is the control.
    for status in ('deferred', 'closed', 'tombstone'):
        tracker.create(status, assignee='worker', status=status)
    tracker.create('inbox: note', assignee='worker')
    tracker.create('Permanent', assignee='worker', labels=['anchor'])
    tracker.create('Handoff', assignee='worker', labels=['handoff'])
    tracker.create('Later', assignee='worker', defer_until='2099-01-01T00:00:00Z')
    tracker.create('Past', assignee='worker', defer_until='2000-01-01T00:00:00Z')
    tracker.create('Another owner', assignee='other')
    assert size(tracker, 'worker') == 5


@pytest.mark.parametrize('classification', [
    {'labels': [label]} for label in
    ('needs-operator', 'blocked:human', 'desk', 'decision-needed', 'decision-operator')
] + [
    {'title': ' \tASK operator: choose'},
    {'blocker_kind': 'blocked:human'},
    {'labels': 'technical, needs-operator '},
    {'labels': [{'name': 'desk'}]},
])
def test_waiting_on_human_does_not_consume_capacity(classification):
    from shantytown.plate_capacity import real_work
    row = dict(id='fixture-ask', title='Choose an option', assignee='worker',
               status='open', priority=1) | classification
    before = json.dumps(row, sort_keys=True)
    assert not real_work(row)
    assert json.dumps(row, sort_keys=True) == before
    assert real_work(dict(row, title='Discuss ASK operator syntax',
                          labels=['desk-notes'], blocker_kind='blocked:external'))


def test_five_work_and_five_owned_asks_admit_priority_one_without_hiding_asks(tmp_path):
    root, tracker = world(tmp_path, 5)
    asks = [tracker.create('ASK operator: choose', assignee='worker', labels=[label])
            for label in ('needs-operator', 'blocked:human', 'desk',
                          'decision-needed', 'decision-operator')]
    before = {item.id: tracker._path(item.id).read_bytes() for item in asks}
    assert size(tracker, 'worker') == 5
    pool = tracker.create('New priority one request', priority=1)
    dispatcher = Dispatcher(FilesRegistry(root / 'crew'), tracker, NullPanes())
    dispatcher.go(pool.id, 'worker')
    assert tracker.get(pool.id).assignee == 'worker'
    assert size(tracker, 'worker') == 6
    assert {item.id: tracker._path(item.id).read_bytes() for item in asks} == before
    assert all(tracker.get(item.id).status == 'open' for item in asks)


@pytest.mark.parametrize('metadata', [
    {'labels': None}, {'labels': [None]}, {'labels': {'unreadable': 'desk'}},
    {'blocker_kind': 'unknown'}, {'blocker_kind': 'blocked:external'},
    {'title': 'Blocked waiting for a service'}, {'labels': ['blocked:external']},
])
def test_unknown_or_external_classification_is_still_work(metadata):
    from shantytown.plate_capacity import real_work
    assert real_work(dict(title='Ordinary work', labels=[]) | metadata)


def test_resolved_ask_then_reclassified_crew_work_does_not_keep_a_free_slot():
    class Snapshot:
        def __init__(self, row):
            self.row = row
        def capacity_rows(self, owner):
            return Answer.complete_read([self.row], how='fixture')

    row = dict(id='fixture-1', title='ASK operator: choose', labels=['desk'],
               assignee='worker', status='closed')
    tracker = Snapshot(row)
    assert size(tracker, 'worker') == 0
    # The canonical ASK markers are removed when next action becomes crew work.
    row.update(title='Implement the decision', labels=[], blocker_kind=None, status='open')
    assert size(tracker, 'worker') == 1


def test_crew_text_and_json_expose_count_and_unknown(tmp_path, monkeypatch, capsys):
    root, tracker = world(tmp_path, 9)
    monkeypatch.setattr(cli, 'Tmux', lambda *a, **k: NullPanes())
    assert cli.main(['--root', str(root), 'crew', '--local']) == cli.OK
    assert 'plate: 9/10' in capsys.readouterr().out
    assert cli.main(['--root', str(root), 'crew', '--local', '--json', '--no-priority-advice']) == cli.OK
    rows = json.loads(capsys.readouterr().out)['agents']
    assert rows[0]['plate_size'] == 9 and rows[0]['plate_cap'] == 10
    tracker._path('st-1').write_text('{invalid')
    assert cli.main(['--root', str(root), 'crew', '--local', '--json', '--no-priority-advice']) == cli.OK
    rows = json.loads(capsys.readouterr().out)['agents']
    assert rows[0]['plate_size'] is None


def test_mixed_seventeen_delivery_records_leave_two_real_slots(tmp_path):
    root, tracker = world(tmp_path, 2)
    for i in range(8):
        tracker.create(f'Recurring alarm: fixture{i}', assignee='worker', labels=['recurring-alarm'])
    for i in range(7):
        tracker.create(f'inbox: fixture{i}', assignee='worker')
    assert size(tracker, 'worker') == 2
    ensure_room(tracker, 'worker')


def test_explicit_delivery_labels_and_legacy_mail_not_real_work():
    from shantytown.plate_capacity import real_work
    for row in ({'title': 'notice', 'labels': ['inbox']},
                {'title': 'notice', 'labels': 'alerting'},
                {'title': 'notice', 'labels': [{'name': 'alarm'}]},
                {'title': 'mail: legacy'}, {'title': 'ALARM: fixture'}):
        assert not real_work(row)
    assert real_work({'title': 'Fix alarm producer', 'labels': ['bug']})


def test_producer_uncertain_commit_does_not_repeat_assignment(tmp_path):
    from shantytown.plate_capacity import guard_producers
    root, tracker = world(tmp_path, 9)
    original = tracker.create
    calls = []
    def lost(title, **fields):
        calls.append(original(title, **fields))
        raise TimeoutError('response lost after commit')
    tracker.create = lost
    guard_producers(tracker, lambda *a: None)
    with pytest.raises(TimeoutError):
        tracker.create('One uncertain write', assignee='worker')
    assert len(calls) == 1 and size(tracker, 'worker') == 10


def test_existing_slot_and_still_excluded_delivery_updates_need_no_new_slot(tmp_path):
    from shantytown.plate_capacity import guard_producers
    _, tracker = world(tmp_path)
    alarm = tracker.create('Detector', assignee='worker', labels=['alarm'])
    guard_producers(tracker, lambda *a: pytest.fail('no pooling'))
    tracker.capacity_rows = lambda owner: pytest.fail('no new capacity read for existing slot or delivery')
    tracker.update('st-1', title='Renamed work', labels=['bug'])
    tracker.update(alarm.id, title='Renamed detector')
    assert tracker.get('st-1').title == 'Renamed work'
    assert tracker.get(alarm.id).labels == ('alarm',)


@pytest.mark.parametrize('mode', ['tracker', 'sdk'])
def test_conversion_unknown_commit_is_never_repeated(tmp_path, mode):
    from shantytown.plate_capacity import guard_producers
    from shantytown.producer_capacity import run
    _,tracker=world(tmp_path,9)
    item=tracker.create('Detector',assignee='worker',labels=['alarm'])
    raw_update=tracker.update
    calls=[]
    def lost(item_id,**fields):
        calls.append(item_id)
        raw_update(item_id,**fields)
        raise TimeoutError('response lost after conversion commit')
    tracker.update=lost
    with pytest.raises(TimeoutError):
        if mode=='tracker':
            guard_producers(tracker,lambda *a:None)
            tracker.update(item.id,title='Implementation',labels=[])
        else:
            run(['update',item.id,'--title','Implementation','--labels',''],tracker,
                lambda args:lost(item.id,title='Implementation',labels=[]),lambda *a:None)
    assert calls==[item.id] and size(tracker,'worker')==10


MALFORMED_DECISION_LABELS = [
    {'desk': False}, {'desk': True}, {'needs-operator': False}, {'name': 'desk'},
    {'alarm': False}, 42, True, [42], [None], [{'desk': False}],
    ['technical', {}], ['technical', []], [{'name': ['desk']}],
]


def test_review_waits_retain_ownership_without_taking_active_slots(tmp_path):
    from shantytown.plate_capacity import capacity_partition

    _, tracker = world(tmp_path, 1)
    for status in ('in_review', 'awaiting_acceptance'):
        tracker.create('Pending change', assignee='worker', status=status)
    counted, waiting = capacity_partition(tracker, 'worker')
    assert [row['status'] for row in counted] == ['open']
    assert {row['status'] for row in waiting} == {'in_review', 'awaiting_acceptance'}
    from shantytown.files import plate
    assert plate(tracker, 'worker').status == 'open'
