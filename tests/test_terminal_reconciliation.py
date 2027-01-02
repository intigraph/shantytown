"""Terminal reconciliation must preserve uncertainty and independent ownership."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import pytest

from shantytown import ephemeral as eph
from shantytown import terminal_reconciliation as tr
from shantytown.sd import SdTracker


def job(root, **extra):
    rec = dict(name='eph-task-abcdef', job='task', item='task-1', state=eph.LIVE,
               repo='example/project', pr=3, head='a' * 40,
               item_ownership=dict(item='task-1', owner='worker', revision=1), result=None)
    rec.update(extra)
    eph.write(root, rec)
    return rec


def ended(root, **extra):
    rec = job(root, **extra)
    (eph.ledger_dir(root) / 'reconciliation-enabled').write_text('v1\n')
    eph.record_result(root, rec['name'], 'done', 'source published', 'report', 10)
    rec = eph.read(root, rec['name'])
    rec['state'] = eph.DONE
    eph.write(root, rec)
    return rec


class Tracker:
    terminal_landed = SdTracker.terminal_landed

    def __init__(self, owner='eph-task-abcdef'):
        self.row = dict(id='task-1', assignee=owner, revision=2, status='in_progress',
                        title='Example task', notes='keep checkpoint', labels=['hold'],
                        issue_type='task', open_blockers=[], unreadable_deps=0,
                        unblocks='task-2', default='keep open', comments=[])
        self.calls = 0
        self.lost = False
        self.unleased = True

    def terminal_read(self, item):
        assert item == self.row['id']
        return deepcopy(self.row)

    def terminal_unleased(self, item):
        return self.unleased

    def terminal_restore(self, prepared):
        self.calls += 1
        assert self.row == prepared['before']
        self.row.update(assignee=prepared['owner'], revision=self.row['revision'] + 1)
        self.row['comments'].append(dict(text=prepared['comment']))
        if self.lost:
            raise TimeoutError('reply lost after commit')


@pytest.mark.parametrize('cause', ['report', 'timeout', 'launch failed', 'stopped'])
def test_terminal_paths_record_one_outbox(tmp_path, cause):
    rec = job(tmp_path)
    (eph.ledger_dir(tmp_path) / 'reconciliation-enabled').write_text('v1\n')
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda c: eph.record_result(tmp_path, rec['name'], 'failed', c, c, 10),
                      [cause, 'reap']))
    saved = eph.read(tmp_path, rec['name'])
    assert saved['terminal_reconciliation'] == tr.request(saved)
    assert saved['result']['cause'] in (cause, 'reap')


@pytest.mark.parametrize('item', [None, '', ['task-1']])
def test_result_without_an_item_is_recorded_without_an_outbox(tmp_path, item):
    rec = job(tmp_path)
    rec.pop('item') if item is None else rec.update(item=item)
    eph.write(tmp_path, rec)
    eph.record_result(tmp_path, rec['name'], 'done', 'reviewed', 'report', 10)
    saved = eph.read(tmp_path, rec['name'])
    assert saved['result']['verdict'] == 'done'
    assert 'terminal_reconciliation' not in saved


def test_capture_does_not_guess_permanent_owner():
    assert tr.capture(None) is None
    assert tr.capture(dict(id='task-1', assignee=['worker', 'other'], revision=1)) is None
    assert tr.capture(dict(id='task-1', assignee='eph-task-abcdef', revision=1)) is None
    assert tr.capture(dict(id='task-1', assignee='worker', revision=1))['owner'] == 'worker'


@pytest.mark.parametrize('lost', [False, True])
def test_restore_preserves_metadata_and_reads_lost_reply(tmp_path, lost):
    rec = ended(tmp_path)
    tracker = Tracker()
    tracker.lost = lost
    before = deepcopy(tracker.row)
    assert tr.consume(tmp_path, rec['name'], tracker) == 'confirmed'
    assert tr.consume(tmp_path, rec['name'], tracker) == 'confirmed'
    assert tracker.calls == 1
    assert tracker.row['assignee'] == 'worker'
    for field in ('notes', 'labels', 'unblocks', 'default', 'status'):
        assert tracker.row[field] == before[field]


def test_crash_after_submission_recovery_never_resubmits(tmp_path):
    rec = ended(tmp_path)
    tracker = Tracker()
    prepared = dict(before=deepcopy(tracker.row), owner='worker', comment='exact witness')
    rec['terminal_reconciliation']['prepared'] = prepared
    eph.write(tmp_path, rec)
    assert tr.consume(tmp_path, rec['name'], tracker) == 'unknown'
    assert tracker.calls == 0
    tracker.terminal_restore(prepared)
    assert tr.consume(tmp_path, rec['name'], tracker) == 'confirmed'
    assert tracker.calls == 1


@pytest.mark.parametrize('condition, expected', [
    ('new-owner', 'superseded'), ('multi-owner', 'unknown'),
    ('missing-owner-proof', 'recommendation'), ('active', 'pending'),
    ('lease-unknown', 'pending'), ('still-ending', 'termination-pending'),
    ('closed', 'confirmed'), ('disabled', 'disabled')])
def test_fences_do_not_mutate(tmp_path, condition, expected):
    rec = ended(tmp_path)
    tracker = Tracker()
    if condition == 'new-owner':
        tracker.row['assignee'] = 'other'
    elif condition == 'multi-owner':
        tracker.row['assignee'] = ['worker', rec['name']]
    elif condition == 'missing-owner-proof':
        rec['terminal_reconciliation']['binding'] = None
    elif condition == 'active':
        job(tmp_path, name='eph-task-fedcba')
    elif condition == 'lease-unknown':
        tracker.unleased = False
    elif condition == 'still-ending':
        rec['state'] = eph.ENDING
    elif condition == 'closed':
        tracker.row['status'] = 'closed'
    elif condition == 'disabled':
        (eph.ledger_dir(tmp_path) / 'reconciliation-enabled').unlink()
    eph.write(tmp_path, rec)
    assert tr.consume(tmp_path, rec['name'], tracker) == expected
    assert tracker.calls == 0


def test_native_lease_proof_is_unavailable():
    assert SdTracker.terminal_unleased(object(), 'task-1') is False


def test_native_restore_uses_revision_cas_and_atomic_witness():
    calls = []
    class Native:
        def update(self, *args, **kwargs):
            calls.append((args, kwargs))
    prepared = dict(before=Tracker().row, owner='worker', comment='exact witness')
    SdTracker.terminal_restore(Native(), prepared)
    assert calls == [(('task-1',), dict(assignee='worker', if_revision=2,
                                      transition_comment='exact witness'))]
    prepared['before']['assignee'] = ['eph-task-abcdef', 'other']
    with pytest.raises(ValueError):
        SdTracker.terminal_restore(Native(), prepared)
    assert len(calls) == 1


def test_recovery_is_bounded_and_uncertain_proof_never_counts_as_zero(tmp_path):
    rec = ended(tmp_path)
    tracker = Tracker()
    tracker.unleased = False
    assert tr.recover(tmp_path, tracker, limit=0) == []
    assert tr.recover(tmp_path, tracker, limit=1) == [(rec['name'], 'pending')]
    assert eph.read(tmp_path, rec['name'])['terminal_reconciliation']['reason'] == 'lease-coverage-unknown'


def test_changed_revision_after_preparation_does_not_overwrite_newer_owner(tmp_path):
    rec = ended(tmp_path)
    tracker = Tracker()
    rec['terminal_reconciliation']['prepared'] = dict(
        before=deepcopy(tracker.row), owner='worker', comment='exact witness')
    eph.write(tmp_path, rec)
    tracker.row.update(assignee='other', revision=3)
    assert tr.consume(tmp_path, rec['name'], tracker) == 'unknown'
    assert tracker.row['assignee'] == 'other'
    assert tracker.calls == 0


def test_missing_ledger_and_rollback_preserve_evidence(tmp_path):
    rec = ended(tmp_path)
    tracker = Tracker()
    assert tr.consume(tmp_path, 'eph-task-fedcba', tracker) == 'missing-ledger-proof'
    before = eph.read(tmp_path, rec['name'])
    (eph.ledger_dir(tmp_path) / 'reconciliation-enabled').unlink()
    assert tr.recover(tmp_path, tracker) == []
    assert eph.read(tmp_path, rec['name']) == before


def merge_info():
    return dict(number=3, state='closed', merged=True, merge_commit_sha='b' * 40,
                head=dict(sha='a' * 40),
                base=dict(ref='main', repo=dict(full_name='example/project', default_branch='main')))


def test_merge_events_are_bound_idempotent_and_retained_late(tmp_path):
    rec = ended(tmp_path)
    event = {k: rec[k] for k in ('item', 'repo', 'pr', 'head')}
    info = merge_info()
    assert tr.offer_merge(tmp_path, event, info) == [rec['name']]
    assert tr.offer_merge(tmp_path, event, info) == []
    assert tr.offer_merge(tmp_path, dict(event, item='task-other'), info) == []
    assert tr.offer_merge(tmp_path, event, dict(info, merged=False)) == []
    assert tr.offer_merge(tmp_path, dict(event, repo='other/project'), info) == []
    assert tr.offer_merge(tmp_path, dict(event, head='c' * 40), info) == []
    assert eph.read(tmp_path, rec['name'])['terminal_reconciliation']['merge']['verified']


@pytest.mark.parametrize('change, expected', [
    ({}, 'source-close-recommended-native-cas-required'),
    ({'issue_type': 'epic'}, 'acceptance-held'),
    ({'open_blockers': ['task-2']}, 'acceptance-held'),
    ({'issue_type': 'ask'}, 'acceptance-held'),
    ({'agent_context': None}, 'legacy-acceptance-unknown')])
def test_source_acceptance_and_residual_gates(tmp_path, change, expected):
    rec = ended(tmp_path)
    proof = dict(tr.verified_merge(rec, rec, merge_info()), ci='success')
    row = Tracker('worker').row
    contract = dict(version=1, scope='source-only', revision=2, item='task-1',
                    verification=['test receipt'], criteria_satisfied=True,
                    **{k: proof[k] for k in ('repo', 'pr', 'head', 'base', 'merge_commit')})
    row.update(title='Example task', unblocks=None, default=None, labels=[],
               agent_context=dict(terminal_acceptance=contract))
    row.update(change)
    assert tr.acceptance(row, rec, proof) == expected
    if not change:
        contract['scope'] = 'installed-and-observed'
        assert tr.acceptance(row, rec, proof) == 'acceptance-incomplete'
        contract['scope'] = 'source-only'
        assert tr.acceptance(row, rec, None) == 'merge-proof-unknown'


@pytest.fixture
def archived_job(tmp_path, monkeypatch):
    from shantytown import ephemeral_archive as archive

    # archive_pass now holds an unsettled outbox hot; move() stands in for a
    # record that reached the archive anyway, which recover() still reads.
    rec = ended(tmp_path)
    monkeypatch.setattr(archive, 'result_event_delivered', lambda root, name: True)
    assert archive.keep_reason(tmp_path, eph.read(tmp_path, rec['name']),
                               10 + archive.ARCHIVE_AFTER_S + 1) == 'terminal reconciliation pending'
    with eph.lock(tmp_path):
        archive.move(tmp_path, eph.read(tmp_path, rec['name']))
    assert not eph.records(tmp_path)
    return rec


def test_archived_job_receives_late_merge_while_disabled(tmp_path, archived_job):
    marker = eph.ledger_dir(tmp_path) / 'reconciliation-enabled'
    marker.unlink()
    event = {k: archived_job[k] for k in ('item', 'repo', 'pr', 'head')}
    name = archived_job['name']
    assert tr.offer_merge(tmp_path, event, merge_info()) == [name]
    assert tr.offer_merge(tmp_path, event, merge_info()) == []
    assert not eph.records(tmp_path)
    out = eph.read(tmp_path, name)['terminal_reconciliation']
    assert out['merge']['verified']
    assert out['reason'] == 'merge-observed'


def test_recover_archived_outbox_once(tmp_path, archived_job):
    tracker = Tracker()
    assert tr.recover(tmp_path, tracker) == [(archived_job['name'], 'confirmed')]
    assert tr.recover(tmp_path, tracker) == []
    assert tracker.calls == 1
    assert not eph.records(tmp_path)


# --- archived ledger records (aegis-wye3.2) ------------------------------------------

def _archivable(root, rec, state):
    """Make `rec` old, delivered and settled to `state`, as the archive requires."""
    import hashlib
    import json
    rec = eph.read(root, rec['name'])
    rec['torn_down_at'] = 10
    rec['terminal_reconciliation'] = dict(rec['terminal_reconciliation'], state=state)
    rec['terminal_reconciliation'].pop('prepared', None)
    rec['item_status']['settle']['state'] = 'done'    # the other outboxes of an ending
    rec['report_evidence'] = {'state': 'posted', 'kind': 'child', 'item': 'it-1.1'}
    eph.write(root, rec)
    key = hashlib.sha256(f"ephemeral:{rec['name']}:result".encode()).hexdigest()
    (root / 'events').mkdir(exist_ok=True)
    (root / 'events' / f'ev-key-{key}.json').write_text(json.dumps({'delivered': True}))
    return rec


def test_an_unsettled_outbox_keeps_its_record_hot(tmp_path):
    from shantytown import ephemeral_archive as arc
    rec = _archivable(tmp_path, ended(tmp_path), 'pending')
    assert arc.keep_reason(tmp_path, rec, 10 + 3 * 86400) == 'terminal reconciliation pending'
    assert arc.archive_pass(tmp_path, 10 + 3 * 86400) == []


def test_a_late_merge_on_an_archived_job_is_recorded_and_returns_it_to_recover(tmp_path):
    from shantytown import ephemeral_archive as arc
    rec = _archivable(tmp_path, ended(tmp_path), 'confirmed')
    assert arc.archive_pass(tmp_path, 10 + 3 * 86400) == [
        'ledger archive: moved 1 finished records']
    assert eph.records(tmp_path) == []
    event = {k: rec[k] for k in ('item', 'repo', 'pr', 'head')}
    assert tr.offer_merge(tmp_path, event, merge_info()) == [rec['name']]
    got = eph.read(tmp_path, rec['name'])['terminal_reconciliation']
    assert got['merge']['verified'] and got['state'] == 'pending'
    # Back in the hot directory, where recover() looks, exactly once.
    assert [r['name'] for r in eph.records(tmp_path)] == [rec['name']]
    assert [r['name'] for r in eph.records(tmp_path, include_archive=True)] == [rec['name']]
    assert tr.offer_merge(tmp_path, event, merge_info()) == []


def test_recover_skips_settled_archive_files(tmp_path, monkeypatch):
    from shantytown import ephemeral_archive as arc
    rec = _archivable(tmp_path, ended(tmp_path), 'confirmed')
    assert arc.archive_pass(tmp_path, 10 + 3 * 86400)
    path = arc.archived_path(tmp_path, rec['name'])
    original = type(path).read_text

    def checked_read(self, *args, **kwargs):
        assert self != path
        return original(self, *args, **kwargs)

    monkeypatch.setattr(type(path), 'read_text', checked_read)
    assert tr.recover(tmp_path, Tracker()) == []


def test_disabled_result_only_queues_item_settlement(tmp_path):
    rec = job(tmp_path)
    saved = eph.record_result(tmp_path, rec['name'], 'done', 'finished', 'report', 10)
    assert 'terminal_reconciliation' not in saved
    assert saved['item_status']['settle']['state'] == 'pending'


@pytest.mark.parametrize('state', ['pending', 'unknown'])
def test_disabled_reconciliation_archives_without_losing_history(tmp_path, state):
    from shantytown import ephemeral_archive as arc
    rec = _archivable(tmp_path, ended(tmp_path, ticket='ticket-1'), state)
    now = 10 + 3 * 86400
    assert arc.archive_pass(tmp_path, now) == []
    (eph.ledger_dir(tmp_path) / 'reconciliation-enabled').unlink()
    assert arc.archive_pass(tmp_path, now) == ['ledger archive: moved 1 finished records']
    assert not eph.records(tmp_path)
    assert eph.read(tmp_path, rec['name']) == rec
    assert eph.records(tmp_path, include_archive=True) == [rec]
    assert eph.records(tmp_path, include_archive=True,
                       where=lambda row: row.get('ticket') == 'ticket-1') == [rec]


def test_new_archived_result_retains_late_merge_without_creating_request(tmp_path):
    from shantytown import ephemeral_archive as arc
    rec = job(tmp_path)
    saved = eph.record_result(tmp_path, rec['name'], 'done', 'finished', 'report', 10)
    saved.update(state=eph.DONE, torn_down_at=10)
    with eph.lock(tmp_path):
        eph.write(tmp_path, saved)
        arc.move(tmp_path, saved)
    event = {k: saved[k] for k in ('item', 'repo', 'pr', 'head')}
    assert tr.offer_merge(tmp_path, event, merge_info()) == [saved['name']]
    assert tr.offer_merge(tmp_path, event, merge_info()) == []
    assert not eph.records(tmp_path)
    got = eph.read(tmp_path, saved['name'])
    assert 'terminal_reconciliation' not in got
    assert got['terminal_merge']['verified']
