"""Spawn observations use the same SDK reply; no mutable shared last-read state."""
import json
import subprocess

import pytest

from shantytown.sd import SdTracker
from shantytown.br import BrTracker

DIAGNOSTIC = 'sd: push read source tx 42, local tx 7, freshness bound <= 888 ms'


def read(tracker, stderr, monkeypatch):
    calls = []
    def reply(item, *args):
        calls.append((item, args))
        return subprocess.CompletedProcess([], 0, json.dumps(dict(id=item, revision=17)), stderr)
    monkeypatch.setattr(tracker, '_bd_for', reply)
    result = tracker.get('fixture-item')
    assert calls == [('fixture-item', ('show', 'fixture-item', '--json'))]
    assert result.revision == 17
    return result


def test_native_source_transaction_belongs_to_the_returned_row(tmp_path, monkeypatch):
    tracker = SdTracker(repo=str(tmp_path), prefix='fixture')
    first = read(tracker, DIAGNOSTIC, monkeypatch)
    second = read(tracker, DIAGNOSTIC.replace('tx 42,', 'tx 43,'), monkeypatch)
    assert first.tx == 42 and second.tx == 43
    # An ordinary/cached reply cannot borrow the preceding invocation's cut.
    assert read(tracker, '', monkeypatch).tx is None
    assert first.tx == 42


@pytest.mark.parametrize('stderr', [
    '', DIAGNOSTIC + '\n' + DIAGNOSTIC, DIAGNOSTIC.replace('tx 42,', 'tx -1,'),
    DIAGNOSTIC.replace('tx 42,', 'tx 18446744073709551616,'),
    'prefix ' + DIAGNOSTIC, DIAGNOSTIC.replace('<= 888 ms', 'UNKNOWN'),
    'x' * 8193,
])
def test_unknown_or_ambiguous_observation_stays_unknown(tmp_path, monkeypatch, stderr):
    assert read(SdTracker(repo=str(tmp_path), prefix='fixture'), stderr, monkeypatch).tx is None


def test_legacy_transport_never_interprets_an_sdk_diagnostic(tmp_path, monkeypatch):
    assert read(BrTracker(repo=str(tmp_path)), DIAGNOSTIC, monkeypatch).tx is None


def test_observation_does_not_change_item_identity_or_dispatch_receipt_scope():
    from dataclasses import replace, asdict
    from shantytown.protocols import WorkItem
    from shantytown.dispatch_binding import task_digest, digest
    original = WorkItem(id='fixture-item', title='original task', rank='22', revision=17)
    observed = replace(original, tx=42, assignee_missing=True)
    assert observed == original
    assert task_digest(observed) == task_digest(original)
    # Older receipts predate both observation fields.
    fields = asdict(original)
    fields.pop('tx')
    fields.pop('assignee_missing')
    old_scope = {k: v for k, v in fields.items()
                 if k not in {'revision', 'status', 'assignee', 'defer_until', 'updated_at', 'lane'}}
    assert task_digest(observed) == digest(old_scope)
    assert task_digest(replace(observed, title='different task')) != task_digest(observed)
    assert task_digest(replace(observed, rank='23')) != task_digest(observed)
