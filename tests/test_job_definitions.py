"""Digest-resolved job definitions have no local-file fallback."""
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
import pytest
from shantytown import job_definitions as jd, job_runs as jr


def fixture(kind='task'):
    raw=json.loads((Path(__file__).parent/'fixtures/job-definitions'/(jd.NAMES[kind]+'.json')).read_text())
    digest=hashlib.sha256(json.dumps(raw,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode()).hexdigest()
    return {'definition':raw,'digest':digest}


def runner(payload, *, rc=0, calls=None):
    def run(argv, *, stdout, stderr, timeout):
        if calls is not None: calls.append(argv)
        assert timeout == 10
        stdout.write(json.dumps(payload).encode())
        return SimpleNamespace(returncode=rc)
    return run


@pytest.fixture(autouse=True)
def binary(monkeypatch):
    monkeypatch.setattr(jd.shutil,'which',lambda _: '/test/bin/shuttle')
    monkeypatch.setenv('SHANTY_JOB_DEFINITIONS','quipu')


@pytest.mark.parametrize('kind',['task','review','code-change'])
def test_all_job_definitions_resolve_from_quipu(kind):
    reply=fixture(kind);calls=[]
    raw,digest=jd.resolve(kind,expected=reply['digest'],runner=runner(reply,calls=calls))
    assert raw==reply['definition'] and digest==reply['digest']
    assert calls[0]==['/test/bin/shuttle','definition',jd.NAMES[kind],'--version','1','--digest',digest]


def test_tampered_content_and_pin_are_refused():
    reply=fixture();reply['definition']['initial']='tampered'
    with pytest.raises(jd.DefinitionUnavailable,match='digest mismatch'):
        jd.resolve('task',runner=runner(reply))
    with pytest.raises(jd.DefinitionUnavailable,match='digest mismatch'):
        jd.resolve('task',expected='0'*64,runner=runner(fixture()))


@pytest.mark.parametrize('reply',[{}, {'definition':{}}, {'digest':'x','definition':{}}, []])
def test_malformed_or_missing_registry_reply_is_unknown(reply):
    with pytest.raises(jd.DefinitionUnavailable): jd.resolve('task',runner=runner(reply))


def test_failure_does_not_fall_back_to_local_definition():
    with pytest.raises(jd.DefinitionUnavailable,match='refused or unavailable'):
        jd.resolve('task',runner=runner(fixture(),rc=2))


def test_unpinned_old_ledger_refuses_instead_of_inventing_a_digest():
    with pytest.raises(jr.RunRefused,match='cannot infer a digest'):
        jr._definition({'definition':jd.NAMES['task']})


def test_changed_registry_refuses_before_signer_or_ledger_advance(monkeypatch):
    reply=fixture();raw,digest=reply['definition'],reply['digest']
    monkeypatch.setattr(jd,'resolve',lambda kind,expected=None: (raw,digest))
    calls=[]
    class Signer:
        identity='test'
        def start(self,*args): calls.append('start')
        def advance(self,*args): calls.append('advance')
    rec={'name':'eph-task-test','job':'task'};signer=Signer()
    rec['shuttle_run']=jr.begin(rec,signer)
    assert rec['shuttle_run']['definition_digest']==digest
    def changed(*args,**kwargs): raise jd.DefinitionUnavailable('pinned digest mismatch')
    monkeypatch.setattr(jd,'resolve',changed)
    with pytest.raises(jr.RunRefused,match='pinned digest mismatch'): jr.step(rec,'claim',signer)
    assert calls==['start'];assert rec['shuttle_run']['state']=='spawned'


def test_default_preserves_pre_cutover_mode_without_network(monkeypatch):
    monkeypatch.delenv('SHANTY_JOB_DEFINITIONS',raising=False)
    def unexpected(*args,**kwargs): raise AssertionError('unapproved production cutover')
    monkeypatch.setattr(jd,'resolve',unexpected)
    assert jr.definition_for('task') is jr.TASK
    assert jr.definition_for('review') is jr.REVIEW


def test_resolver_process_output_and_deadline_are_bounded():
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        with pytest.raises(jd.DefinitionUnavailable,match='exceeds bound'):
            jd._bounded_run([sys.executable,'-c','import os; os.write(1,b"x"*1000000)'],
                            stdout=output,stderr=errors,timeout=2)
        assert output.tell() <= jd.MAX_REPLY
        with pytest.raises(subprocess.TimeoutExpired):
            jd._bounded_run([sys.executable,'-c','import time; time.sleep(10)'],
                            stdout=output,stderr=errors,timeout=.1)


@pytest.mark.parametrize('transition', [
    None, [], 'claim', {},
    {'from': 'spawned', 'to': 'claimed'},
    {'step': 'claim', 'to': 'claimed'},
    {'step': 'claim', 'from': 'spawned'},
    *[{'step': 'claim', 'from': 'spawned', 'to': 'claimed', field: value}
      for field in ('step', 'from', 'to') for value in (None, 1, [], '')],
])
def test_malformed_transition_refuses_before_signer_and_records_error(monkeypatch, transition):
    reply = fixture()
    reply['definition']['transitions'] = [transition]
    reply['digest'] = hashlib.sha256(json.dumps(
        reply['definition'], sort_keys=True, separators=(',', ':'),
        ensure_ascii=True).encode()).hexdigest()
    monkeypatch.setattr(jd, '_bounded_run', runner(reply))
    calls = []
    class Signer:
        identity = 'test'
        def start(self, *args): calls.append('start')
    entry = jr.begin({'name': 'eph-task-test', 'job': 'task'}, Signer())
    assert calls == []
    assert entry['state'] is None
    assert entry['error'] == 'start refused: Quipu definition state machine malformed'


def test_apply_resolves_existing_task_lifecycle():
    reply = fixture()
    calls = []
    assert jd.resolve("apply", runner=runner(reply, calls=calls))[0] == reply["definition"]
    assert calls[0][2] == jd.NAMES["task"]
