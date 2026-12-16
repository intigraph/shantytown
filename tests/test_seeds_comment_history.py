"""Comment witnesses must survive the SDK's default last-five window."""
import json
import subprocess

import pytest

from shantytown import cost
from shantytown.sd import SdTracker


class WindowedSeeds(SdTracker):
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def _bd(self, *args):
        self.calls.append(args)
        row = dict(self.rows)
        if '--all-comments' not in args:
            row['comments'] = row['comments'][-5:]
        return subprocess.CompletedProcess(args, 0, json.dumps([row]), '')

    def _bd_for(self, item, *args):
        return self._bd(*args)


def history(body):
    return [{'text': body}] + [{'text': f'later {i}'} for i in range(8)]


def test_stranded_read_keeps_old_release_witness():
    tracker = WindowedSeeds(dict(id='p-a', revision=3, comments=history('released')))
    assert tracker.stranded_read('p-a')['comments'][0]['text'] == 'released'


def test_dispatch_receipt_outside_default_window_still_proves_assignment(tmp_path):
    from shantytown.dispatch_receipts import ReceiptStore, assignment_comment, ReceiptConflict
    store = ReceiptStore(tmp_path / 'receipts')
    scope = dict(item='p-a', revision=1, worker='worker', pane='%5', session=123,
                 task_sha256='task', scope_sha256='scope')
    receipt, _ = store.prepare(scope, 'scope control')
    tracker = WindowedSeeds(dict(id='p-a', revision=2, assignee='worker',
                                status='in_progress', comments=history(assignment_comment(receipt))))
    assert tracker.dispatch_assignment_read(receipt)['revision'] == 2
    tracker.rows['comments'] = history('different receipt')
    with pytest.raises(ReceiptConflict, match='UNKNOWN'):
        tracker.dispatch_assignment_read(receipt)


def test_old_cost_digest_does_not_trigger_duplicate_write(tmp_path):
    result = {'scope': 'test', 'groups': [{'bead': 'p-a', 'agent': 'worker', 'harness': 'codex',
                         'model': None, 'counts': dict.fromkeys(
                             ('input_uncached', 'output', 'cache_read_input', 'cache_write_input')),
                         'sessions': [], 'coverage': 'UNKNOWN'}]}
    digest, _ = cost.receipt(result, 'p-a')
    tracker = WindowedSeeds(dict(id='p-a', status='closed', comments=history(digest)))
    assert cost.comment_closed({'_tracker': tracker}, result, {'p-a': {'status': 'closed'}},
                               tmp_path / 'pending.json') == []
    assert all(call[0] == 'show' for call in tracker.calls)
