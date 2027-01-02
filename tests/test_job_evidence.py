"""Terminal reports preserve full evidence without growing the parent discussion."""
from types import SimpleNamespace
import json

import pytest

from shantytown import cli, ephemeral as eph
from shantytown.events import FilesEvents
from test_ephemeral import NOW, _rec


@pytest.mark.parametrize('job', ['task', 'review'])
def test_ending_posts_one_bounded_pointer_and_preserves_full_result(tmp_path, job):
    rec = _rec(tmp_path, job=job, repo='example/project', pr=7)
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
    assert 'Publication: ' + json.dumps(rec['publication'], sort_keys=True) in created[0][1]
    assert 'Exit observation: exited' in created[0][1]
    assert comments[0][0] == rec['item']
    assert len(comments[0][1]) <= 600
    assert 'DONE' in comments[0][1] and 'example/project#7' in comments[0][1]
    assert 'a' * 40 in comments[0][1] and 'Evidence: run-1' in comments[0][1]
    pending = events.pending('boss')
    if job == 'task':
        [event] = pending
        assert 'Evidence: run-1' in event.detail
    else:
        assert pending == []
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
        persist_event=lambda **kw: None, comment=cli._spawn_item_comment(None),
        create_evidence=cli._spawn_result_evidence(SimpleNamespace(root=tmp_path)),
        schedule_teardown=lambda name: None, now=NOW)
    assert any('evidence UNKNOWN' in problem for problem in problems)
    assert eph.read(tmp_path, rec['name'])['report_evidence']['state'] == 'unknown'


def test_finish_links_closed_child_without_adding_open_work(tmp_path, monkeypatch):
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
        tmp_path, rec['name'], 'done', 'private full result' * 2000, 'report',
        persist_event=lambda **kw: events.append(kw),
        comment=cli._spawn_item_comment(None),
        create_evidence=cli._spawn_result_evidence(SimpleNamespace(root=tmp_path)),
        schedule_teardown=lambda name: None, now=NOW)
    assert problems == []
    [row] = _comments(tracker, parent.id)
    assert row['body'] == events[0]['detail']
    assert len(row['body']) <= 600
    child_id = row['body'].split('Evidence: ')[1].removesuffix('.')
    child = tracker.get(child_id)
    assert child.description == eph.report_text(saved)
    assert child.status == 'closed' and child.close_reason
    from shantytown import event_cleanup
    monkeypatch.setattr(event_cleanup, 'cleanup', lambda *a, **kw: [dict(bytes=1, path='tree')])
    with pytest.raises(eph.Refused, match='job state changed'):
        eph._reap(tmp_path, saved, 'sweep', git=None, busy=None, now=NOW)
    done = eph.teardown(tmp_path, saved['name'], kill_session=lambda _: None, now=NOW)
    assert done['state'] == eph.DONE
    receipt = eph._reap(tmp_path, done, 'sweep', git=None, busy=None, now=NOW)
    assert receipt['item'] == child_id
    assert json.loads(tracker._path(child_id).read_text())['parent'] == parent.id
    assert [p.stem for p in tracker.root.glob('*.json')
            if tracker.get(p.stem).status == 'open'] == [parent.id]
    assert 'private full result' not in events[0]['detail']
    assert saved['report_evidence']['state'] == 'posted'


@pytest.mark.parametrize('status,description', [
    ('closed', 'full result'), ('open', 'full result'), ('closed', 'truncated'),
])
def test_seeds_creates_closed_in_one_write_and_checks_readback(monkeypatch, status, description):
    from shantytown.sd import SdTracker
    tracker = SdTracker()
    monkeypatch.setattr(cli, '_tracker', lambda a: tracker)
    writes = []

    def submit(*args):
        writes.append(args)
        return SimpleNamespace(returncode=0, stdout='{"id":"work-1.1"}')

    monkeypatch.setattr(tracker, '_bd', submit)
    monkeypatch.setattr(tracker, 'get', lambda key: SimpleNamespace(
        id=key, status=status, description=description))
    create = cli._spawn_result_evidence(None)
    rec = {'item': 'work-1', 'name': 'example'}
    if status == 'closed' and description == 'full result':
        assert create(rec, 'full result') == 'work-1.1'
    else:
        with pytest.raises(RuntimeError, match='readback unproven'):
            create(rec, 'full result')
    [args] = writes
    assert args[0] == 'create'
    assert {'--parent=work-1', '--description=full result', '--status=closed'} <= set(args)
    assert '--reason=Completed run evidence' in args
    assert not any(arg.startswith('--close-reason') for arg in args)


def test_unsupported_tracker_refused_before_child_creation(monkeypatch):
    tracker = SimpleNamespace(create=lambda *args, **kwargs: pytest.fail('unexpected write'))
    monkeypatch.setattr(cli, '_tracker', lambda a: tracker)
    with pytest.raises(RuntimeError, match='cannot create closed evidence children'):
        cli._spawn_result_evidence(None)({'item': 'work-1', 'name': 'example'}, 'result')


@pytest.mark.parametrize('parent', ['work-1', 'work-2', None])
def test_alert_child_checks_stored_parent_on_seeds(monkeypatch, parent):
    from shantytown.sd import SdTracker
    from shantytown.work_item import evidence_parent_verified

    tracker = SdTracker()
    calls = []

    def read(*args):
        calls.append(args)
        row = {'id': 'work-1.1', 'parent': parent}
        return SimpleNamespace(returncode=0, stdout=json.dumps([row]))

    monkeypatch.setattr(tracker, '_bd', read)
    assert evidence_parent_verified(tracker, 'work-1.1', 'work-1') is (parent == 'work-1')
    assert calls == [('show', 'work-1.1', '--json')]


@pytest.mark.parametrize('case', [
    'no-reservation', 'no-writer', 'moved', 'open', 'assigned', 'wrong-episode',
    'wrong-report', 'missing-child', 'unreadable', 'other-board', 'valid',
])
def test_alert_finish_replay(tmp_path, monkeypatch, case):
    from shantytown import investigate_alert, job_evidence
    from shantytown.files import FilesTracker
    from test_investigate_alert import EVENT, HINT, OWNER

    rec = _rec(tmp_path, job='triage', item=OWNER['item'], harness='codex',
               request_id=EVENT, requester='pool', alert_event=HINT, ticket='fixture',
               source=investigate_alert.SOURCE, alert_drainer='boss', spawned_by='boss',
               alert_graph='board',
               recruit=dict(requester='chaski', source=investigate_alert.SOURCE))
    board = tmp_path / 'board'
    board.mkdir()
    tracker = FilesTracker(board)
    tracker.prove_store = lambda: SimpleNamespace(graph='board')
    parent = tracker._path(rec['item'])
    parent.write_text('{}')
    selected = [tracker]
    monkeypatch.setattr(cli, '_tracker', lambda a: selected[0])
    args = SimpleNamespace(root=tmp_path)
    writer = cli._spawn_result_evidence(args)
    comment = cli._spawn_item_comment(args)
    name = rec['name']
    report = 'x' * 1800
    if case != 'no-reservation':
        (tmp_path / 'alert-intents').mkdir(mode=0o700)
        investigate_alert.check_job(tmp_path, rec, reserve=True)
    if case not in ('no-reservation', 'no-writer'):
        eph.record_result(tmp_path, name, 'done', report, 'report', NOW)

        def interrupt(*args):
            raise RuntimeError('restart before posting')

        with monkeypatch.context() as patch:
            patch.setattr(job_evidence, 'summary', interrupt)
            with pytest.raises(RuntimeError, match='restart before posting'):
                job_evidence.deliver(tmp_path, name, create=writer, comment=comment)
        receipt = eph.read(tmp_path, name)['report_evidence']
        assert receipt['state'] == 'created'
        child = tracker._path(receipt['item'])
        data = json.loads(child.read_text())
        assert data['parent'] == rec['item']
        if case == 'missing-child':
            child.unlink()
        elif case == 'other-board':
            # Same item ID on a second board: recovery must not post there.
            second = FilesTracker(tmp_path / 'second')
            (tmp_path / 'second').mkdir()
            second.prove_store = lambda: SimpleNamespace(graph='board-2')
            second._path(rec['item']).write_text('{}')
            second._path(receipt['item']).write_text(child.read_text())
            selected[0] = second
            before_second = {f: f.read_text() for f in (tmp_path / 'second').iterdir()}
        elif case == 'unreadable':
            get = tracker.get

            def unavailable(item):
                if item == receipt['item']:
                    raise TimeoutError
                return get(item)

            monkeypatch.setattr(tracker, 'get', unavailable)
        elif case != 'valid':
            change = {
                'moved': dict(parent='other'),
                'open': dict(status='open'),
                'assigned': dict(assignee='someone'),
                'wrong-episode': dict(description=data['description'].replace(EVENT, 'other')),
                'wrong-report': dict(description=data['description'] + 'changed'),
            }[case]
            child.write_text(json.dumps(data | change))

    before = set(board.glob('*.json'))
    events, errors, teardown = [], [], []
    for _ in range(2):
        saved, problems = eph.finish(
            tmp_path, name, 'done', report, 'report', now=NOW,
            persist_event=lambda **event: events.append(event['detail']),
            comment=comment, create_evidence=None if case == 'no-writer' else writer,
            schedule_teardown=teardown.append)
        errors.extend(problems)
    assert teardown == [name, name]
    assert set(board.glob('*.json')) == before
    if case == 'other-board':
        assert {f: f.read_text() for f in (tmp_path / 'second').iterdir()} == before_second
    comments = json.loads(parent.read_text()).get('comments', [])
    if case == 'valid':
        assert not errors
        assert saved['report_evidence']['state'] == 'posted'
        assert len(comments) == 1 and len(comments[0]['body']) <= 600
        assert receipt['item'] in comments[0]['body']
    else:
        assert [len(c['body']) for c in comments] == []
        assert len(errors) == 2 and all('evidence UNKNOWN' in e for e in errors)
        assert len(events) == 2 and all('evidence UNKNOWN' in e and len(e) <= 600 for e in events)


@pytest.mark.parametrize('repo_size, oversized', [(105, False), (200, False), (200, True)])
def test_fallback_event_preserves_pointer_or_reports_unknown_and_tears_down(tmp_path, repo_size, oversized):
    rec = _rec(tmp_path, spawned_by='worker', publication={
        'repo': 'org/' + 'r' * repo_size, 'pr': 42, 'head': 'a' * 40})
    child = 'run-' + 'x' * (600 if oversized else 365)
    events, comments, ended = [], [], []
    _, problems = eph.finish(
        tmp_path, rec['name'], 'done', 'complete', 'report',
        persist_event=lambda **kw: events.append(kw),
        comment=lambda item, body: comments.append(body),
        create_evidence=lambda record, body: child,
        schedule_teardown=ended.append, now=NOW)
    assert ended == [rec['name']]
    [event] = events
    assert event['rose'] and len(event['detail']) <= 600
    if oversized:
        assert problems and not comments
        assert 'UNKNOWN' in event['detail']
    else:
        assert not problems
        assert len(comments) == 1 and event['detail'].endswith(comments[0])
        assert '#42' in comments[0] and 'a' * 40 in comments[0]
        assert comments[0].endswith(f'Evidence: {child}.')


def test_evidence_write_outlives_the_generic_read_bound(monkeypatch):
    """Two review publications failed when one loaded sd create outran the
    tracker's generic 30 s bound; the evidence write runs under its own."""
    from shantytown.job_evidence import EVIDENCE_WRITE_TIMEOUT_S
    from shantytown.sd import SdTracker
    tracker = SdTracker(timeout=30)
    monkeypatch.setattr(cli, '_tracker', lambda a: tracker)
    bounds = []

    def submit(*args):
        bounds.append(tracker.timeout)
        return SimpleNamespace(returncode=0, stdout='{"id":"work-1.1"}')

    monkeypatch.setattr(tracker, '_bd', submit)
    monkeypatch.setattr(tracker, 'get', lambda key: (bounds.append(tracker.timeout), SimpleNamespace(
        id=key, status='closed', description='full result'))[1])
    assert cli._spawn_result_evidence(None)({'item': 'work-1', 'name': 'x'}, 'full result') == 'work-1.1'
    # read, create, read: only the write is widened, and it stays under the
    # 120 s harness tool-call limit the whole report command runs inside.
    assert bounds == [30, EVIDENCE_WRITE_TIMEOUT_S, 30]
    assert 34 < EVIDENCE_WRITE_TIMEOUT_S <= 60


def test_timed_out_evidence_write_names_its_cause_without_the_command(tmp_path):
    import subprocess
    rec = _rec(tmp_path)
    calls = []

    def create(record, body):
        calls.append(body)
        raise subprocess.TimeoutExpired(['sd', 'create', '--description=' + body], 60)

    for _ in range(2):
        saved, problems = eph.finish(
            tmp_path, rec['name'], 'done', 'secret-ish full body', 'report',
            persist_event=lambda **kw: None, comment=lambda *a: pytest.fail('no comment'),
            create_evidence=create, schedule_teardown=lambda name: None, now=NOW)
        assert any('report evidence UNKNOWN (TimeoutExpired after 60 s)' in p for p in problems)
    assert len(calls) == 1
    receipt = eph.read(tmp_path, rec['name'])['report_evidence']
    assert receipt.pop('at') > 0 and receipt.pop('up') > 0
    receipt.pop('boot')
    assert receipt == {'kind': 'child', 'state': 'unknown', 'error': 'TimeoutExpired after 60 s'}
    assert 'secret-ish' not in json.dumps(receipt) and not any('secret-ish' in p for p in problems)


@pytest.mark.parametrize('cause, never_ran', [
    ('launch refused', True), ('launch failed', True), ('report', False),
])
def test_summary_says_plainly_when_the_job_never_ran(tmp_path, cause, never_ran):
    rec = _rec(tmp_path)
    comments = []
    _, problems = eph.finish(
        tmp_path, rec['name'], 'failed', 'account admission busy', cause,
        persist_event=lambda **kw: None,
        comment=lambda item, body: comments.append(body),
        create_evidence=lambda record, body: 'run-9',
        schedule_teardown=lambda name: None, now=NOW)
    assert problems == []
    [body] = comments
    assert body.startswith('Ephemeral ') and body.endswith('Evidence: run-9.')
    assert ('the job never ran; result recorded by the st controller' in body) is never_ran
    if never_ran:
        assert f'{cause.capitalize()} before start' in body


def _sd_writes(monkeypatch):
    """An SdTracker whose store calls record the actor each write declared."""
    from shantytown.sd import SdTracker
    from shantytown import work_item
    tracker = SdTracker()
    monkeypatch.setattr(cli, '_tracker', lambda a: tracker)
    monkeypatch.setattr(work_item, 'comment_verified', lambda *a: True)
    monkeypatch.setattr(tracker, 'get', lambda key: SimpleNamespace(
        id=key, status='closed', description='full result'))
    seen = []

    def store(*args, **kwargs):
        seen.append((args[0], getattr(tracker, 'declared_actor', None)))
        return SimpleNamespace(returncode=0, stdout='{"id":"work-1.1"}', stderr='')

    # `_bd` is the store seam (see BeadsTracker._bd_for); _bd_in reads the
    # declaration, so recording it at the seam is what the store would get.
    monkeypatch.setattr(tracker, '_bd', store)
    return tracker, seen


def test_controller_recorded_result_writes_carry_the_job_actor(monkeypatch):
    tracker, seen = _sd_writes(monkeypatch)
    rec = {'item': 'work-1', 'name': 'eph-task-example'}
    assert cli._spawn_result_evidence(None)(rec, 'full result') == 'work-1.1'
    cli._spawn_item_comment(None, actor=rec['name'])('work-1', 'Ephemeral task: FAILED.')
    assert [verb for verb, actor in seen] == ['create', 'comments']
    assert all(actor == 'eph-task-example' for verb, actor in seen)
    # The declaration is scoped to the job's own writes; nothing leaks after.
    assert getattr(tracker, 'declared_actor', None) is None


def test_an_item_comment_without_a_job_keeps_the_process_actor(monkeypatch):
    tracker, seen = _sd_writes(monkeypatch)
    cli._spawn_item_comment(None)('work-1', 'queue ticket expired')
    assert seen == [('comments', None)]


@pytest.mark.parametrize('cause', ['report', 'died', 'launch refused'])
def test_every_ending_writes_the_result_under_the_job_not_the_controller(
        tmp_path, monkeypatch, cause):
    # A summary was once authored by the lead whose process ended the job:
    # every ending, whoever's process runs it, must name the job on its writes.
    tracker, seen = _sd_writes(monkeypatch)
    monkeypatch.setenv('SHANTY_AGENT', 'lead-process')
    rec = _rec(tmp_path)
    legs = {}

    def finish(root, name, verdict, summary, cause, **kw):
        legs.update(kw)
        return eph.read(root, name), []

    monkeypatch.setattr(eph, 'finish', finish)
    monkeypatch.setattr(cli, '_panes', lambda a: None)
    monkeypatch.setattr(cli, '_spawn_result_route', lambda *a: (None, None, None))
    monkeypatch.setattr(cli, '_spawn_lane_release', lambda *a: '')
    monkeypatch.setattr(cli, '_spawn_release_assignee', lambda *a: '')
    cli._spawn_end(SimpleNamespace(root=tmp_path), rec['name'], 'done', 'result', cause,
                   detached=True, drain=False)
    legs['create_evidence'](rec, 'full result')
    legs['comment'](rec['item'], 'Ephemeral task: DONE.')
    assert [verb for verb, _ in seen] == ['create', 'comments']
    assert all(actor == rec['name'] for _, actor in seen)
    assert getattr(tracker, 'declared_actor', None) is None

@pytest.mark.parametrize('suffix', ['', '\nINJECTED', 'INJECTED' * 100, '\x1bINJECTED'])
def test_missing_evidence_still_warns_of_authorship_failure(tmp_path, suffix):
    rec = _rec(tmp_path, job='task', repo='example/project', pr=7)
    rec['publication'] = {'repo': rec['repo'], 'pr': 7, 'head': 'a' * 40,
                          'authorship': 'NOT recorded: missing node_id' + suffix}
    eph.write(tmp_path, rec)
    events = []

    def unavailable(*args):
        raise TimeoutError('no acknowledgement')

    saved, _ = eph.finish(tmp_path, rec['name'], 'done', 'complete', 'report',
                          persist_event=lambda **event: events.append(event),
                          comment=unavailable, create_evidence=unavailable,
                          schedule_teardown=lambda name: None, now=NOW)
    reason = 'invalid receipt diagnostic' if suffix else 'missing node_id'
    assert f'authorship NOT recorded: {reason}; auto-merge will refuse' in saved['result']['summary']
    assert 'INJECTED' not in saved['result']['summary']
    assert 'INJECTED' not in events[0]['detail']
    assert 'auto-merge will refuse' in events[0]['detail']
    assert 'evidence UNKNOWN' in events[0]['detail']
