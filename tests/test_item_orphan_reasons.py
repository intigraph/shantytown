"""Every incomplete item census names its first cause in orphans.json."""
import json

import pytest

from shantytown import item_orphan_metrics
from shantytown.item_orphan_metrics import failed, invalidate, metrics, record

NOW = 10_000


def row(ident='work-1', assignee='crew/worker', priority=2, labels=()):
    return dict(id=ident, assignee=assignee, status='open', title='ordinary work',
                priority=priority, labels=list(labels))


def down(generation='g1'):
    return lambda name, card: dict(state='down', generation=generation, resume_at=None)


def finding(**overrides):
    entry = dict(checked_at=NOW, owner='worker', generation='g1', evidence='down',
                 active=True, down_since=NOW - 60)
    entry.update(overrides)
    return entry


def report(root):
    return json.loads((root / 'stranded-work/orphans.json').read_text())


def census(root, rows, findings, observe=down()):
    (root / 'stranded-work').mkdir(exist_ok=True)
    record(root, rows, findings, [], observe=observe, cards={}, now=NOW)
    return report(root)


def test_complete_census_carries_no_reason_and_reports_one(tmp_path):
    result = census(tmp_path, [row()], {'work-1': finding()})
    assert result['complete'] is True and 'incomplete' not in result
    assert 'shantytown_item_census_complete 1' in metrics(tmp_path, now=NOW)


def test_malformed_row_names_the_item(tmp_path):
    result = census(tmp_path, [row(), row('work-2', priority=9)], {'work-1': finding()})
    assert result['complete'] is False
    assert result['incomplete'] == dict(kind='malformed-row', item='work-2')


def test_unknown_owner_names_owner_and_observe_reason(tmp_path):
    unknown = lambda name, card: dict(state='unknown', generation='card changed', resume_at=None)
    result = census(tmp_path, [row()], {}, observe=unknown)
    assert result['complete'] is False
    assert result['incomplete'] == dict(kind='owner-unknown', item='work-1', owner='worker',
                                        state='unknown', detail='card changed')
    assert 'shantytown_item_census_complete 0' in metrics(tmp_path, now=NOW)


@pytest.mark.parametrize('field, overrides', [
    ('checked_at', dict(checked_at=NOW - 1)),
    ('owner', dict(owner='other')),
    ('generation', dict(generation='g0')),
    ('evidence', dict(evidence='missing')),
    ('active', dict(active=False)),
    ('release', dict(release='unknown')),
    ('down_since', dict(down_since=float('nan'))),
])
def test_finding_mismatch_names_the_first_field(tmp_path, field, overrides):
    result = census(tmp_path, [row()], {'work-1': finding(**overrides)})
    assert result['complete'] is False
    assert result['incomplete'] == dict(kind='finding-mismatch', item='work-1',
                                        owner='worker', field=field)


def test_first_reason_wins_over_later_ones(tmp_path):
    rows = [row(), row('work-2', assignee='crew/other')]
    result = census(tmp_path, rows, {})
    assert result['incomplete']['item'] == 'work-1'


def test_swallowed_exception_is_named_by_class_only(tmp_path):
    def broken(name, card):
        raise RuntimeError('gateway http://secret.invalid refused')
    result = census(tmp_path, [row()], {}, observe=broken)
    assert result['complete'] is False
    assert result['incomplete'] == dict(kind='exception', item='work-1', owner='worker',
                                        error='RuntimeError')
    assert 'secret' not in json.dumps(result)


def test_invalidate_placeholder_says_record_was_not_reached(tmp_path):
    invalidate(tmp_path, NOW)
    assert report(tmp_path)['incomplete'] == dict(kind='not-recorded')
    assert 'shantytown_item_census_complete 0' in metrics(tmp_path, now=NOW)


def test_failure_before_record_upgrades_only_the_placeholder(tmp_path):
    invalidate(tmp_path, NOW)
    failed(tmp_path, ValueError('seeds watermark moved during read'))
    assert report(tmp_path)['incomplete'] == dict(kind='sweep-failed', error='ValueError')
    # A census record() already took is never relabelled by a later failure.
    census(tmp_path, [row()], {'work-1': finding()})
    failed(tmp_path, ValueError('publish failed'))
    assert report(tmp_path)['complete'] is True and 'incomplete' not in report(tmp_path)


def test_failed_tolerates_missing_or_unwritable_report(tmp_path, monkeypatch):
    failed(tmp_path, ValueError('no file'))
    assert not (tmp_path / 'stranded-work/orphans.json').exists()
    invalidate(tmp_path, NOW)
    def refuse(*_args, **_kwargs):
        raise OSError('read-only')
    monkeypatch.setattr(item_orphan_metrics, 'write_json_atomic', refuse)
    failed(tmp_path, ValueError('x'))
    assert report(tmp_path)['incomplete'] == dict(kind='not-recorded')
