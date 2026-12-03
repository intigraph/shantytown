"""Recruitment defaults, explicit overrides and refusal at the launch boundary."""
import json
from pathlib import Path

import pytest

from shantytown import config, ephemeral as eph, job_profiles as jp, pr_events as pe

FIXTURE = Path(__file__).parent / 'fixtures/job-definitions/agent-types.ttl'


def plan(tmp_path, kind='task', policy=None):
    req = eph.Request(kind, 'test-1', repo='owner/repo', pr=1, head='a'*40)
    return eph.plan(req, root=tmp_path, policy=policy or config.Ephemeral(max_agents=10),
                    actor='boss', administrator='boss', host=None, now=1000,
                    role_of=lambda _: 'administrator', name='eph-'+kind+'-123abc')


@pytest.mark.parametrize('kind,harness', [('review','codex'), ('task','claude'),
                                         ('merge','claude'), ('triage','claude')])
def test_local_bootstrap_golden(tmp_path, monkeypatch, kind, harness):
    monkeypatch.setattr(jp, 'from_quipu', lambda: pytest.fail('unexpected registry read'))
    monkeypatch.setattr(jp, 'from_file', lambda _: pytest.fail('unexpected file read'))
    rec = plan(tmp_path, kind)
    assert rec['harness'] == harness
    assert rec['max_turns'] == 40 and rec['deadline'] == 4600
    assert 'agent_type' not in rec
    assert eph.job_verdicts(rec) == eph.VERDICTS
    # Every accepted reason still emits precisely the legacy kind argv.
    for reason in pe.JOB_REASONS[kind]:
        event = dict(repo='owner/repo', pr=1, head='a'*40, job=kind,
                     reason=reason, item='test-1', event_id=pe.event_id('owner/repo',1,'a'*40,kind))
        assert pe.parse(json.dumps(event))['job'] == kind
        if kind == 'merge':
            with pytest.raises(ValueError, match='never spawned'):
                pe.argv(pe.parse(json.dumps(event)))
        else:
            assert pe.argv(pe.parse(json.dumps(event))) == [
                '--ephemeral', '--job', kind, '--item', 'test-1', '--repo', 'owner/repo',
                '--pr', '1', '--head', 'a'*40, '--track', 'roadmap']


@pytest.fixture
def pack(monkeypatch):
    monkeypatch.setenv('SHANTY_JOB_DEFINITIONS', 'quipu')
    monkeypatch.setenv('SHANTY_JOB_DEFINITIONS_FILE', str(FIXTURE))


@pytest.mark.parametrize('kind,turns,seconds', [('task',40,5400), ('review',40,3600),
                                              ('merge',2,2400), ('triage',40,3600)])
def test_pack_changes_launch_defaults(tmp_path, pack, kind, turns, seconds):
    rec = plan(tmp_path, kind)
    assert (rec['harness'], rec['max_turns'], rec['deadline']) == ('codex', turns, 1000+seconds)
    assert rec['agent_type']['capability'].endswith(('capabilities', 'review-kit'))
    assert eph.job_verdicts(rec)[0] == 'approve'
    if kind == 'triage':
        assert 'diagnosed' in eph.job_verdicts(rec)


def test_operator_overrides_win(tmp_path, pack):
    (tmp_path/'shantytown.toml').write_text('[ephemeral]\nlifetime_minutes=60\nmax_turns=40\n'
        '[ephemeral.harness_by_job]\nmerge="claude"\n'
        '[ephemeral.limits.merge]\nmax_turns=7\n'
        '[ephemeral.repo_limits."owner/repo".merge]\nlifetime_minutes=3\n')
    policy = config.load(tmp_path).ephemeral
    rec = plan(tmp_path, 'merge', policy)
    assert (rec['harness'],rec['max_turns'],rec['deadline']) == ('claude',7,1180)
    rec = plan(tmp_path, 'task', policy)
    assert rec['deadline'] == 4600


def test_verdicts_are_bound_and_operator_can_narrow(tmp_path, pack, monkeypatch):
    rec = plan(tmp_path, 'triage')
    monkeypatch.setenv('SHANTY_JOB_DEFINITIONS_FILE', '/missing')
    assert 'diagnosed' in eph.job_verdicts(rec, {'verdicts':['blocked']})
    assert 'approve' not in eph.job_verdicts(rec, {'verdicts':['blocked']})


@pytest.mark.parametrize('change', [
    ('aegis:harness "codex"', 'aegis:harness "invented"'),
    ('aegis:turnBudget "40"', 'aegis:turnBudget "0"'),
    ('aegis:lifetimeSeconds "5400"', 'aegis:lifetimeSeconds "-1"'),
    ('aegis:harness "codex"', 'aegis:harness "codex", "claude"'),
    ('st:task a aegis:AgentType', 'st:task a aegis:Missing'),
    ('"blocked"', '"diagnosed"'),
    ('"approve" "request-changes"', '"approve" "approve"'),
])
def test_invalid_pack_refuses_before_launch(tmp_path, pack, monkeypatch, change):
    bad = tmp_path/'bad.ttl'
    bad.write_text(FIXTURE.read_text().replace(*change))
    monkeypatch.setenv('SHANTY_JOB_DEFINITIONS_FILE', str(bad))
    with pytest.raises(eph.Refused, match='AgentType|unknown job kind'):
        plan(tmp_path)


def test_missing_pack_never_falls_back(tmp_path, pack, monkeypatch):
    monkeypatch.setenv('SHANTY_JOB_DEFINITIONS_FILE', str(tmp_path/'missing'))
    with pytest.raises(eph.Refused, match='pack unreadable'):
        plan(tmp_path)


@pytest.mark.parametrize('kind', ['invented', None, 'auto-merge'])
def test_unknown_kind_refuses(kind):
    with pytest.raises(jp.ProfileUnavailable, match='unknown job kind'):
        jp.resolve(kind)


def test_unknown_source_refuses(monkeypatch):
    monkeypatch.setenv('SHANTY_JOB_DEFINITIONS', 'invented')
    with pytest.raises(jp.ProfileUnavailable, match='unknown job definition source'):
        jp.resolve('task')


def remote_rows():
    profiles = jp.from_file(FIXTURE)
    return [{**{k:v for k,v in profile.items() if k != 'verdicts'}, 'word':word}
            for profile in profiles.values() for word in jp.VERDICTS]


def test_quipu_uses_the_same_contract():
    calls=[]
    def read(query):
        calls.append(query)
        return remote_rows()
    assert jp.from_quipu(read) == jp.from_file(FIXTURE)
    assert 'LIMIT 257' in calls[0]


@pytest.mark.parametrize('fault', ['empty','ambiguous','missing','oversize','error'])
def test_quipu_refuses_unknown_or_ambiguous_contract(fault):
    rows = remote_rows()
    if fault == 'empty': rows=[]
    if fault == 'ambiguous': rows.append(dict(rows[0], turns='3'))
    if fault == 'missing':
        for row in rows: row.pop('capability')
    if fault == 'oversize': rows *= 20
    def read(_):
        if fault == 'error': raise OSError('offline')
        return rows
    with pytest.raises(jp.ProfileUnavailable): jp.from_quipu(read)


def test_auto_merge_reason_remains_an_action():
    event = dict(repo='owner/repo', pr=1, head='a'*40, job='auto-merge',
                 reason='review-satisfied', item='test-1',
                 event_id=pe.event_id('owner/repo',1,'a'*40,'auto-merge'))
    with pytest.raises(ValueError, match='never spawned'):
        pe.argv(pe.parse(json.dumps(event)))


def test_unknown_reason_refuses():
    event = dict(repo='owner/repo', pr=1, head='a'*40, job='task', reason='invented',
                 item='test-1', event_id=pe.event_id('owner/repo',1,'a'*40,'task'))
    with pytest.raises(ValueError, match='reason'):
        pe.parse(json.dumps(event))


def test_profile_verdict_is_checked_by_mailbox_controller(tmp_path, pack):
    rec = plan(tmp_path, 'triage')
    rec['uid_binding'] = {'uid':51001, 'sha256':'a'*64}
    eph.write(tmp_path,rec)
    state = dict(version=1,uid=51001,sha256='a'*64,turns={},
                 result=dict(kind='report',verdict='diagnosed',summary='root cause found'))
    assert eph.apply_mailbox(tmp_path,rec['name'],state,1001)[0] == state['result']
    state['result']['verdict']='invented'
    with pytest.raises(eph.Refused,match='bound AgentType'):
        eph.apply_mailbox(tmp_path,rec['name'],state,1001)


def test_quipu_query_runs_against_producer_rdf():
    from rdflib import Graph
    graph = Graph().parse(FIXTURE, format='turtle')
    def read(query):
        return [{str(k):str(v) for k,v in row.asdict().items()} for row in graph.query(query)]
    assert jp.from_quipu(read) == jp.from_file(FIXTURE)


def test_custom_verdict_shape_changes_report_contract(tmp_path, pack, monkeypatch):
    path = tmp_path/'changed.ttl'
    path.write_text(FIXTURE.read_text().replace(
        'aegis:verdictShape jobs:verdict', 'aegis:verdictShape jobs:task-verdict', 1)
        + '\njobs:task-verdict a sh:NodeShape ; sh:in ("blocked" "repaired") .\n')
    monkeypatch.setenv('SHANTY_JOB_DEFINITIONS_FILE', str(path))
    rec = plan(tmp_path)
    assert 'repaired' in eph.job_verdicts(rec)
    assert 'approve' not in eph.job_verdicts(rec)


def test_oversized_file_refuses(tmp_path):
    path=tmp_path/'huge.ttl'
    path.write_bytes(b' '*(jp.MAX_BYTES+1))
    with pytest.raises(jp.ProfileUnavailable, match='exceeds bound'):
        jp.from_file(path)
