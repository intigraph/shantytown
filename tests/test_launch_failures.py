"""A launch whose Codex submission was not verified stays countable, exactly once."""
import json
import os
import stat

import pytest

from shantytown import cli, codex_submission_trace as trace, ephemeral as eph
from shantytown import launch_failures as lf, tmux
from test_codex_submission import BODY, OWNED
from test_ephemeral import _st, store  # noqa: F401 -- the spawn fixture

ERROR = 'UNVERIFIED: typed Codex input not observed before initial submission'
SECRETS = ('hunter2', 'operator typed this', 'assigned prompt body')
SCREEN = 'Bearer hunter2\noperator typed this\n' + OWNED + '\n? for shortcuts'
SPAWN = ('--ephemeral', '--job', 'task', '--repo', 'o/n', '--item', 'it-1', '--priority', '1')
NAME = 'eph-task-abc123'


class Screen:
    def capture(self, *args, **kwargs):
        return SCREEN


def fail(root, name, message=ERROR, *, text='assigned prompt body'):
    trace.record_unverified(root, name, Screen(), 'st-' + name, text=text,
                            error=tmux.PaneSubmissionUnverified(message))


def job(root, name=NAME, spawned=100.5, **extra):
    eph.write(root, {'name': name, 'item': 'it-1', 'job': 'task', 'harness': 'codex',
                     'spawned_at': spawned, 'state': eph.LAUNCHING, **extra})


def write_trace(root, name=NAME, *stages, at=None):
    path = root / 'ephemeral' / f'{name}.submission-{"a" * 32}.jsonl'
    path.write_text(''.join(json.dumps({'stage': s, 'screen': SCREEN}) + '\n' for s in stages))
    path.chmod(0o600)
    if at is not None:
        os.utime(path, (at, at))
    return path


@pytest.fixture
def launches(store, monkeypatch):  # noqa: F811
    """The real spawn, requeue and teardown path; `unverified` launches fail."""
    root, panes, launched = store
    monkeypatch.setattr(eph, 'kick_drain', lambda r: None)
    monkeypatch.setattr(cli, '_spawn_item_state', lambda *a: 'open')

    def unverified(on):
        def during(a):
            fail(root, launched[-1].name)
            a._startup_unverified = True
        panes.behaviour.update(delivered=not on, during=during if on else None)
    return root, launched, unverified


def test_requeue_removes_the_ledger_and_keeps_one_receipt_without_terminal_text(launches):
    root, launched, unverified = launches
    unverified(True)
    assert _st(root, *SPAWN) == cli.OK
    first = launched[0].name
    ticket, = eph.tickets(root)
    assert eph.read(root, first) is None          # the only former holder of the diagnostic
    (row,), unreadable = lf.failures(root)
    assert unreadable == []
    assert (row['name'], row['item'], row['ticket'], row['attempt'], row['source']) == (
        first, 'it-1', ticket['id'], 1, 'receipt')
    assert (row['stage'], row['enter_sent'], row['readiness_marker_seen']) == (
        'before-enter', False, True)
    assert row['ms_since_spawn'] >= 0 and row['prompt_bytes'] == len('assigned prompt body')
    assert row['disposition'] == 'queued'
    path, = lf.directory(root).iterdir()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    raw = path.read_text()
    assert not any(secret in raw for secret in SECRETS)
    assert set(json.loads(raw)) == {
        'schema', 'name', 'job', 'item', 'harness', 'attempt', 'ticket', 'requeued', 'spawned_at',
        'observed_at', 'ms_since_spawn', 'stage', 'enter_sent', 'readiness_marker_seen',
        'prompt_bytes', 'capture_error', 'trace'}


def test_successful_retry_leaves_one_failure_that_names_the_job_that_took_over(launches):
    root, launched, unverified = launches
    unverified(True)
    assert _st(root, *SPAWN) == cli.OK
    unverified(False)
    assert _st(root, '--drain') == cli.OK
    assert eph.tickets(root) == [] and len(launched) == 2
    (row,), _ = lf.failures(root)
    assert row['name'] == launched[0].name
    assert (row['disposition'], row['final_job']) == ('live', launched[1].name)


def test_failed_retry_is_a_second_failure_and_each_attempt_counts_once(launches):
    root, launched, unverified = launches
    unverified(True)
    _st(root, *SPAWN)
    ticket, = eph.tickets(root)
    assert _st(root, '--drain') == cli.CANNOT_TELL
    rows, _ = lf.failures(root)
    assert [r['name'] for r in rows] == [c.name for c in launched]
    # The second kept its ledger, which also holds the diagnostic: still one row.
    assert 'submission_unverified' in eph.read(root, launched[1].name)
    assert [(r['ticket'], r['disposition'], r['final_job']) for r in rows] == [
        (ticket['id'], 'failed', launched[1].name)] * 2


@pytest.mark.parametrize('end, disposition', [
    (lambda root, tid: eph.drop(root, tid, 'launch refused: admission', 200), 'dropped'),
    (lambda root, tid: eph.cancel(root, tid, 'boss', 200), 'cancelled')])
def test_a_ticket_that_never_relaunches_is_the_final_disposition(launches, end, disposition):
    root, _, unverified = launches
    unverified(True)
    _st(root, *SPAWN)
    end(root, eph.tickets(root)[0]['id'])
    (row,), _ = lf.failures(root)
    assert (row['disposition'], row['final_job']) == (disposition, None)


def test_a_requeue_for_another_reason_is_not_a_startup_failure(store, monkeypatch):  # noqa: F811
    from shantytown.fleet_governor import CapacityWait
    root, panes, _ = store
    monkeypatch.setattr(eph, 'kick_drain', lambda r: None)
    panes.behaviour.update(rc=cli.REFUSED, delivered=False,
                           during=lambda a: setattr(a, '_capacity_wait', CapacityWait('full')))
    assert _st(root, *SPAWN) == cli.OK
    assert len(eph.tickets(root)) == 1 and lf.failures(root) == ([], [])


def test_duplicate_observation_keeps_the_first_receipt(tmp_path):
    job(tmp_path)
    fail(tmp_path, NAME)
    path, = lf.directory(tmp_path).iterdir()
    before = path.read_bytes()
    fail(tmp_path, NAME, f'UNVERIFIED: Codex submission in st-{NAME} not observed; body was not resent')
    assert path.read_bytes() == before
    assert len(lf.failures(tmp_path)[0]) == 1
    # The same name used again by a later launch is another failure.
    job(tmp_path, spawned=200.5)
    fail(tmp_path, NAME)
    assert [r['spawned_at'] for r in lf.failures(tmp_path)[0]] == [100.5, 200.5]


def test_missing_trace_is_recorded_as_missing_and_the_failure_still_counts(tmp_path):
    job(tmp_path)
    write_trace(tmp_path, NAME, 'paste-end', 'enter-sent', at=50)    # an earlier job of this name
    fail(tmp_path, NAME, 'UNVERIFIED: wording nobody has classified')
    (row,), _ = lf.failures(tmp_path)
    assert row['trace'] is None
    assert (row['stage'], row['enter_sent']) == ('unknown', None)
    line = lf.render([row], [])[0]
    assert 'Enter sent: unknown' in line


def test_trace_proves_the_key_over_the_wording_and_no_screen_is_copied(tmp_path):
    job(tmp_path)
    path = write_trace(tmp_path, NAME, 'paste-end', 'enter-sent', 'verify')
    fail(tmp_path, NAME, 'pane entered a tmux mode: nothing after and no Enter. NOT SUBMITTED')
    (row,), _ = lf.failures(tmp_path)
    assert (row['trace'], row['stage'], row['enter_sent']) == (path.name, 'after-enter', True)
    receipt, = lf.directory(tmp_path).iterdir()
    assert not any(secret in receipt.read_text() for secret in SECRETS)


@pytest.mark.parametrize('frames, expected', [
    ('blank', ('before-enter', False)), ('owned', ('after-enter', True)),
    ('foreign', ('before-typing', False))])
def test_stage_matches_what_the_real_sender_did(monkeypatch, frames, expected):
    """classify() reads tmux.py's wording: reworded there, this turns red."""
    from test_codex_submission import READY, transport
    screens, typed = {'blank': ([READY], READY), 'owned': ([READY, OWNED], OWNED),
                      'foreign': ([OWNED.replace(BODY, 'operator text')], None)}[frames]
    panes, calls = transport(monkeypatch, screens, typed_frame=typed)
    with pytest.raises(tmux.PaneSubmissionUnverified) as caught:
        panes.send('p', BODY)
    assert lf.classify(str(caught.value)) == expected
    assert any(c[-1] in ('Enter', 'Tab') for c in calls) is expected[1]


def test_receipt_trouble_never_costs_the_job_its_ticket(launches, monkeypatch, capsys):
    root, _, unverified = launches
    unverified(True)
    lf.directory(root).parent.mkdir(exist_ok=True)
    lf.directory(root).write_text('not a directory')
    assert _st(root, *SPAWN) == cli.OK
    assert len(eph.tickets(root)) == 1
    err = capsys.readouterr().err
    assert 'receipt not retained' in err and 'receipt not linked' in err
    lf.directory(root).unlink()
    # The ticket alone still accounts for the launch.
    (row,), _ = lf.failures(root)
    assert (row['source'], row['stage'], row['name']) == ('ticket', 'unknown', None)


def test_unlinked_receipt_and_its_ticket_are_one_failure(launches, monkeypatch):
    root, launched, unverified = launches
    unverified(True)
    monkeypatch.setattr(lf, 'requeued', lambda *a, **k: None)
    _st(root, *SPAWN)
    (row,), _ = lf.failures(root)
    assert (row['name'], row['ticket'], row['disposition']) == (
        launched[0].name, eph.tickets(root)[0]['id'], 'queued')


def test_failures_requeued_before_receipts_existed_count_from_their_dropped_tickets(tmp_path):
    dropped = tmp_path / 'ephemeral' / 'queue' / 'dropped'
    dropped.mkdir(parents=True)
    for n, retry in enumerate((True, True, False)):
        tid = f'q-{n:012x}'
        (dropped / f'{tid}.json').write_text(json.dumps({
            'id': tid, 'job': 'task', 'item': f'it-{n}', 'harness': 'codex', 'enqueued_at': n + 1,
            'submission_retry': retry, 'reason': 'launch refused',
            'last_reason': f'startup delivery failed (PaneSubmissionUnverified: {ERROR})'}))
    rows, _ = lf.failures(tmp_path)
    assert [(r['item'], r['stage'], r['enter_sent'], r['disposition'], r['source']) for r in rows] == [
        (f'it-{n}', 'before-enter', False, 'dropped', 'ticket') for n in (0, 1)]


def test_command_counts_failures_and_an_unreadable_receipt_is_not_a_clean_zero(store, capsys):  # noqa: F811
    root, _, _ = store
    assert _st(root, '--startup-failures') == cli.OK
    assert '0 unverified startup(s)' in capsys.readouterr().out
    job(root)
    fail(root, NAME)
    assert _st(root, '--startup-failures', '--json') == cli.OK
    assert [r['name'] for r in json.loads(capsys.readouterr().out)['failures']] == [NAME]
    next(lf.directory(root).iterdir()).write_text('{torn')
    eph.record_path(root, NAME).unlink()
    assert _st(root, '--startup-failures') == cli.CANNOT_TELL
    assert 'UNKNOWN: 1 receipt(s) did not read' in capsys.readouterr().out


def test_receipts_are_pruned_by_age_and_count_and_nothing_else_is_touched(tmp_path):
    day = 86400
    for n, days in enumerate((100, 3, 2, 1)):
        name = f'eph-task-{n:06x}'
        job(tmp_path, name, spawned=200 * day - days * day)
        fail(tmp_path, name)
    other = lf.directory(tmp_path) / 'notes.json'
    other.write_text('{}')
    names = sorted(p.name for p in lf.directory(tmp_path).glob('eph-*'))
    now = 200 * day
    assert lf.prune(tmp_path, now=now) == names[:1]                  # a dry run removes nothing
    assert len(list(lf.directory(tmp_path).glob('eph-*'))) == 4
    assert lf.prune(tmp_path, now=now, dry_run=False, max_count=2) == names[:2]
    assert sorted(p.name for p in lf.directory(tmp_path).iterdir()) == names[2:] + ['notes.json']


def test_the_reaper_prunes_receipts(tmp_path):
    job(tmp_path, spawned=1.0, state=eph.DONE)
    fail(tmp_path, NAME)
    lines = eph.reap(tmp_path, pane_alive=lambda _: False, now=lf.MAX_AGE + 2, dry_run=True,
                     end=lambda *a, **k: None)
    assert 'launch failure receipts: would prune 1' in lines
    assert len(list(lf.directory(tmp_path).iterdir())) == 1
