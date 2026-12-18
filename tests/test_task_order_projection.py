"""A sandbox JSON observation cannot silently become fresh gate evidence."""
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

from shantytown import stats, task_order, task_order_projection as p
from shantytown.owned_work import OwnedWork

AGENT = 'eph-task-abcdef'


@pytest.fixture
def job(tmp_path, monkeypatch):
    from shantytown.ephemeral import write
    monkeypatch.setenv('SHANTY_AGENT', AGENT)
    monkeypatch.setenv('CODEX_THREAD_ID', 's1')
    monkeypatch.setattr(stats, '_maybe_export', lambda *a: None)
    monkeypatch.setattr(stats, '_safe_scrub_transcript', lambda *a, **kw: None)
    monkeypatch.setattr('shantytown.owned_work_graph.publish', lambda *a, **kw: None)
    write(tmp_path, dict(name=AGENT, item='test-1', job='task'))
    OwnedWork(tmp_path).launch(AGENT, now=time.time()-1)
    p.initialize(tmp_path, AGENT)
    return tmp_path


def emit(root, tool, event, call, session='s1', **inputs):
    stats.capture(root, dict(session_id=session, tool_name=tool, hook_event_name=event,
        tool_use_id=call, tool_input=inputs, tool_response={'exit_code': 0, 'stdout': task_order.marker('test-1')}))


def pair(root, tool, call, session='s1', **inputs):
    for event in ('PreToolUse', 'PostToolUse'):
        emit(root, tool, event, call, session, **inputs)


def evidence(root, reverse=False):
    pair(root, 'Bash', 'boundary', command='st agent stats --begin-task test-1')
    if reverse:
        pair(root, 'Edit', 'edit', file_path='/private/secret')
    pair(root, 'mcp__homelab__quipu_search', 'read', task='test-1', query='private-query')
    if not reverse:
        pair(root, 'Edit', 'edit', file_path='/private/secret')


def envelope(root):
    return json.loads((root/'task-order-projections'/f'{AGENT}.json').read_text())


@pytest.mark.parametrize('reverse,verdict', [(False, 'PASS'), (True, 'FAIL')])
def test_actual_hook_commits_publish_scoped_verdict(job, reverse, verdict):
    evidence(job, reverse)
    value = envelope(job)
    result = p.read(job, AGENT, 's1', expected_cut=value['cut'])
    assert result['status'] == 'OBSERVED'
    assert result['contexts'][0]['verdict'] == verdict
    assert result['use_for_gates'] is False
    assert len((job/'task-order-projections'/f'{AGENT}.json').read_bytes()) < p.MAX_BYTES
    assert 'private-query' not in json.dumps(value)
    assert '/private/secret' not in json.dumps(value)
    informational = p.for_job(job, None)
    assert informational['status'] == informational['freshness'] == 'UNKNOWN'
    assert informational['contexts'][0]['verdict'] == verdict


@pytest.mark.parametrize('case', ['missing', 'stale', 'future', 'session', 'generation', 'cut', 'digest', 'oversize', 'symlink', 'malformed'])
def test_invalid_evidence_is_unknown(job, case):
    evidence(job)
    value=envelope(job); path=job/'task-order-projections'/f'{AGENT}.json'
    options=dict(now=value['captured_at'], expected_cut=value['cut'])
    session='s1'
    if case=='missing': path.unlink()
    elif case=='stale': options['now'] += 5.01
    elif case=='future': options['now'] -= 1.01
    elif case=='session': session='foreign'
    elif case=='generation': OwnedWork(job).launch(AGENT)
    elif case=='cut': options['expected_cut']=dict(value['cut'],event_id=999)
    elif case=='digest':
        value['report']['contexts'][0]['verdict']='FORGED';path.write_text(json.dumps(value))
    elif case=='oversize': path.write_text(' '* (p.MAX_BYTES+1))
    elif case=='symlink':
        target=job/'elsewhere';path.rename(target);path.symlink_to(target)
    elif case=='malformed': path.write_text('[]')
    result=p.read(job, AGENT, session, **options)
    assert result['status']=='UNKNOWN'
    assert result['contexts']==[]


def test_duplicate_does_not_renew_freshness(job):
    evidence(job)
    original=envelope(job)
    with sqlite3.connect(job/'stats.sqlite') as conn:
        p.publish(job,conn,{'session_id':'s1'},AGENT,now=original['captured_at']+100)
    assert envelope(job)==original
    assert p.read(job,AGENT,'s1',now=original['captured_at']+6)['contexts']==[]


def test_failed_capture_invalidates_old_pass(job):
    evidence(job)
    with sqlite3.connect(job/'stats.sqlite') as conn:
        p.publish(job,conn,{'session_id':'s1'},AGENT,capture_ok=False)
    assert p.read(job,AGENT,'s1')['status']=='UNKNOWN'
    assert p.read(job,AGENT,'s1')['contexts']==[]


def test_bounded_source_never_partial_pass(job, monkeypatch):
    evidence(job)
    with sqlite3.connect(job/'stats.sqlite') as conn:
        context=conn.execute('SELECT id FROM task_contexts').fetchone()[0]
        conn.executemany('INSERT INTO task_order_events(ts,agent,session,context_id,task,kind,tool,call_id) VALUES(?,?,?,?,?,?,?,?)',
            [(time.time(),AGENT,'s1',context,'test-1','material_start','Edit',str(i)) for i in range(p.MAX_ROWS)])
        conn.commit()
        # Runner contention can exhaust the independent time bound before the
        # row limit is observed; exercise that deadline separately below.
        with monkeypatch.context() as clock:
            clock.setattr(p, 'time', SimpleNamespace(time=time.time, monotonic=lambda: 0))
            p.publish(job,conn,{'session_id':'s1'},AGENT)
    assert p.read(job,AGENT,'s1')['contexts']==[]


def test_source_snapshot_deadline_interrupts_and_clears_handler(monkeypatch):
    ticks = iter((0, 1))
    monkeypatch.setattr(p, 'time', SimpleNamespace(monotonic=lambda: next(ticks)))
    with sqlite3.connect(':memory:') as conn:
        with pytest.raises(sqlite3.OperationalError, match='interrupted'):
            with p._source_snapshot(conn):
                conn.execute('WITH RECURSIVE rows(n) AS (VALUES(0) UNION ALL '
                    'SELECT n+1 FROM rows WHERE n<10000) SELECT sum(n) FROM rows').fetchone()
        # A leaked handler would interrupt subsequent use of the connection.
        assert conn.execute('WITH RECURSIVE rows(n) AS (VALUES(0) UNION ALL '
            'SELECT n+1 FROM rows WHERE n<10000) SELECT sum(n) FROM rows').fetchone() == (50005000,)


def test_new_launch_unbound_and_no_foreign_agent_read(job):
    evidence(job)
    OwnedWork(job).launch(AGENT)
    p.initialize(job,AGENT)
    assert p.read(job,AGENT,'s1')['contexts']==[]
    assert p.for_job(job,'other')['status']=='UNKNOWN'


def test_reader_never_opens_sqlite(job, monkeypatch):
    evidence(job)
    monkeypatch.setattr(sqlite3,'connect',lambda *a,**kw: pytest.fail('sandbox opened SQLite'))
    assert p.for_job(job,None)['contexts'][0]['verdict']=='PASS'


def test_publication_failure_cannot_rollback_capture(job, monkeypatch, capsys):
    evidence(job)
    monkeypatch.setattr(p,'publish',lambda *a,**kw: (_ for _ in ()).throw(OSError('private')))
    pair(job,'Edit','later')
    assert task_order.report(job,agent=AGENT)['contexts'][0]['verdict']=='PASS'
    assert p.for_job(job,None)['contexts']==[]
    assert 'private' not in capsys.readouterr().err


def test_unpaired_boundary_stays_unknown(job):
    emit(job,'Bash','PostToolUse','unpaired',command='st agent stats --begin-task test-1')
    pair(job,'mcp__homelab__quipu_search','read',task='test-1')
    pair(job,'Edit','edit')
    assert p.for_job(job,None)['contexts'][0]['verdict']=='UNKNOWN'


def test_different_task_is_not_projected_as_old_job_pass(job):
    evidence(job)
    for event in ('PreToolUse','PostToolUse'):
        stats.capture(job,dict(session_id='s1',tool_name='Bash',hook_event_name=event,
            tool_use_id='other',tool_input={'command':'st agent stats --begin-task other-1'},
            tool_response={'exit_code':0,'stdout':task_order.marker('other-1')}))
    pair(job,'Edit','after-other')
    assert p.for_job(job,None)['contexts']==[]


def test_two_sessions_never_share_a_passing_projection(job):
    evidence(job)
    pair(job,'Bash','boundary2',session='s2',command='st agent stats --begin-task test-1')
    pair(job,'Edit','session2edit',session='s2')
    assert p.read(job,AGENT,'s1')['contexts']==[]
    assert p.read(job,AGENT,'s2')['contexts']==[]
    pair(job,'Edit','session1late')
    assert p.read(job,AGENT,'s1')['contexts']==[]


@pytest.mark.parametrize('state', ['ending', 'done'])
def test_terminal_ledger_cannot_republish(job, state):
    evidence(job)
    from shantytown.ephemeral import read,write
    rec=read(job,AGENT);rec['state']=state;write(job,rec)
    p.retire(job,AGENT)
    assert not (job/'task-order-projections'/f'{AGENT}.json').exists()
    pair(job,'Edit','late')
    assert p.for_job(job,None)['contexts']==[]
    assert not (job/'task-order-projections'/f'{AGENT}.json').exists()


def test_publication_observes_a_real_committed_cut(job, monkeypatch):
    original=p.publish
    def check(root,conn,payload,agent,**kw):
        assert not conn.in_transaction
        with sqlite3.connect(root/'stats.sqlite') as other:
            assert other.execute('SELECT count(*) FROM task_order_events').fetchone()[0] > 0
        return original(root,conn,payload,agent,**kw)
    monkeypatch.setattr(p,'publish',check)
    evidence(job)
    assert p.for_job(job,None)['contexts'][0]['verdict']=='PASS'


def test_late_prelaunch_session_cannot_replace_new_generation(job):
    evidence(job)
    original=envelope(job)
    # A session with no context after this launch has no authority over its cut.
    pair(job,'Edit','oldlate',session='old-session')
    assert envelope(job)==original


def test_duplicate_fields_and_nested_malformed_json_are_unknown(job):
    path=job/'task-order-projections'/f'{AGENT}.json'
    for raw in ['{"schema":1,"schema":1}', '{"a":'+'['*1500+'0'+']'*1500+'}']:
        path.write_text(raw)
        assert p.read(job,AGENT,'s1')['contexts']==[]


@pytest.mark.parametrize('report', [[], {'status': 'OBSERVED', 'contexts': 'PASS'},
                                  {'status': 'OBSERVED', 'contexts': [None]}])
def test_malformed_report_is_unknown_even_with_matching_digest(job, report):
    evidence(job)
    value = envelope(job)
    value['report'] = report
    value.pop('payload_digest')
    value['payload_digest'] = p._digest(value)
    path = job / 'task-order-projections' / f'{AGENT}.json'
    path.write_text(json.dumps(value))
    result = p.read(job, AGENT, 's1')
    assert result['status'] == 'UNKNOWN'
    assert result['contexts'] == []
