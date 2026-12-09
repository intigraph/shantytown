"""Terminal reports preserve full evidence without growing the parent discussion."""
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
    assert len(created) == len(comments) == 1
    assert created[0][0] == rec['item']
    assert 'full report ' * 200 in created[0][1]
    assert 'Exit observation: exited' in created[0][1]
    assert comments[0][0] == rec['item']
    assert len(comments[0][1]) <= 600
    assert 'DONE' in comments[0][1] and 'example/project#7' in comments[0][1]
    assert 'a' * 40 in comments[0][1] and 'Evidence: run-1' in comments[0][1]
    assert 'Evidence: run-1' in events.pending('boss')[0].detail
    assert saved['report_evidence']['state'] == 'posted'


@pytest.mark.parametrize('leg', ['create', 'comment'])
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


def test_cli_evidence_is_a_readable_child(tmp_path, monkeypatch):
    from shantytown.files import FilesTracker
    tracker = FilesTracker(tmp_path / 'items')
    parent = tracker.create('Work')
    monkeypatch.setattr(cli, '_tracker', lambda a: tracker)
    create = cli._spawn_result_evidence(SimpleNamespace(root=tmp_path))
    evidence = create({'item': parent.id, 'name': 'eph-task-example'}, 'full result')
    assert tracker.get(evidence).description == 'full result'
    import json
    assert json.loads((tmp_path / 'items' / f'{evidence}.json').read_text())['parent'] == parent.id
