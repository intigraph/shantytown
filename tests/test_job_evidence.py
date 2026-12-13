"""Terminal reports preserve full evidence as verified item comments."""
from types import SimpleNamespace

import pytest

from shantytown import cli, ephemeral as eph, job_evidence
from shantytown.events import FilesEvents
from test_ephemeral import NOW, _rec


def test_ending_posts_one_bounded_pointer_and_preserves_full_result(tmp_path):
    rec = _rec(tmp_path, job='review', repo='example/project', pr=7)
    rec['publication'] = {'repo': 'example/project', 'pr': 7, 'head': 'a' * 40}
    rec['exit_diagnostics'] = {'state': 'exited', 'exit_code': 1, 'signal': None}
    eph.write(tmp_path, rec)
    created, comments = [], []
    events = FilesEvents(tmp_path / 'events')

    def create(record, body):
        created.append((record['item'], body))
        return 'run-1'

    for verdict in ('done', 'failed'):
        saved, problems = eph.finish(
            tmp_path, rec['name'], verdict, 'full report ' * 200, 'report',
            persist_event=events.persist, comment=lambda *args: comments.append(args),
            create_evidence=create, schedule_teardown=lambda name: None, now=NOW)
        assert problems == []
    assert len(created) == 1
    assert comments == []
    assert created[0][0] == rec['item']
    assert 'full report ' * 200 in created[0][1]
    assert 'Exit observation: exited' in created[0][1]
    assert 'Evidence: run-1' in events.pending('boss')[0].detail
    assert saved['report_evidence']['state'] == 'posted'


@pytest.mark.parametrize('leg', ['create'])
def test_uncertain_write_never_repeats_or_falls_back_to_full_parent(tmp_path, leg):
    rec = _rec(tmp_path)
    calls = []

    def create(record, body):
        calls.append('create')
        if leg == 'create':
            raise TimeoutError('acknowledgement lost')
        return 'run-2'

    def comment(item, body):
        calls.append('comment')
        raise TimeoutError('acknowledgement lost')

    for _ in range(2):
        _, problems = eph.finish(
            tmp_path, rec['name'], 'done', 'complete', 'report',
            persist_event=lambda **kw: None, comment=comment, create_evidence=create,
            schedule_teardown=lambda name: calls.append('teardown'), now=NOW)
        assert any('evidence UNKNOWN' in problem for problem in problems)
    assert calls.count('create') == 1
    assert calls.count('comment') == (1 if leg == 'comment' else 0)
    assert calls.count('teardown') == 2


@pytest.mark.parametrize('body', ['full result', '🌱' * 12000])
def test_cli_evidence_is_verified_comments(tmp_path, monkeypatch, body):
    from shantytown.files import FilesTracker
    from shantytown.work_item import _comments
    tracker = FilesTracker(tmp_path / 'items')
    parent = tracker.create('Work')
    monkeypatch.setattr(cli, '_tracker', lambda a: tracker)
    monkeypatch.setattr(tracker, 'create', lambda *a, **kw: pytest.fail('created child'))
    create = cli._spawn_result_evidence(SimpleNamespace(root=tmp_path))
    evidence = create({'item': parent.id, 'name': 'example'}, body)
    rows = _comments(tracker, parent.id)
    assert parent.id in evidence and 'comments 1' in evidence
    assert all(len(row['body'].encode()) <= job_evidence.COMMENT_BYTES for row in rows)
    if len(rows) == 1:
        assert rows[0]['body'] == body
    else:
        assert ''.join(row['body'].split('\n', 1)[1] for row in rows) == body
        assert rows[0]['body'].startswith(f'Result part 1/{len(rows)}\n')


def test_cli_unproven_comment_is_unknown(tmp_path, monkeypatch):
    from shantytown.files import FilesTracker
    from shantytown import work_item
    tracker = FilesTracker(tmp_path / 'items')
    parent = tracker.create('Work')
    rec = _rec(tmp_path)
    rec['item'] = parent.id
    eph.write(tmp_path, rec)
    monkeypatch.setattr(cli, '_tracker', lambda a: tracker)
    monkeypatch.setattr(work_item, 'comment_verified', lambda *a: False)
    _, problems = eph.finish(
        tmp_path, rec['name'], 'done', 'complete', 'report',
        persist_event=lambda **kw: None, comment=lambda *a: pytest.fail('extra comment'),
        create_evidence=cli._spawn_result_evidence(SimpleNamespace(root=tmp_path)),
        schedule_teardown=lambda name: None, now=NOW)
    assert any('evidence UNKNOWN' in problem for problem in problems)
    assert eph.read(tmp_path, rec['name'])['report_evidence']['state'] == 'unknown'


def test_finish_notification_points_to_verified_result_comment(tmp_path, monkeypatch):
    from shantytown.files import FilesTracker
    from shantytown.work_item import _comments
    tracker = FilesTracker(tmp_path / 'items')
    parent = tracker.create('Work')
    rec = _rec(tmp_path)
    rec['item'] = parent.id
    eph.write(tmp_path, rec)
    monkeypatch.setattr(cli, '_tracker', lambda a: tracker)
    events = []
    saved, problems = eph.finish(
        tmp_path, rec['name'], 'done', 'private full result', 'report',
        persist_event=lambda **kw: events.append(kw),
        comment=lambda *a: pytest.fail('extra summary comment'),
        create_evidence=cli._spawn_result_evidence(SimpleNamespace(root=tmp_path)),
        schedule_teardown=lambda name: None, now=NOW)
    assert problems == []
    assert len(_comments(tracker, parent.id)) == 1
    assert f'{parent.id} comments 1' in events[0]['detail']
    assert 'private full result' not in events[0]['detail']
    assert saved['report_evidence']['state'] == 'posted'
