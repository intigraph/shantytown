"""Recruitment defaults, explicit overrides and refusal at the launch boundary."""
import json
from pathlib import Path

import pytest

from shantytown import config, ephemeral as eph, job_profiles as jp, pr_events as pe

FIXTURE = Path(__file__).parent / 'fixtures/job-definitions/agent-types.ttl'


@pytest.fixture(autouse=True)
def fixture_namespace(monkeypatch):
    # The published fixture uses this namespace; production has no instance default.
    monkeypatch.setenv("SHANTY_ONTO_NS", "http://aegis.gastown.local/ontology/")


def plan(tmp_path, kind='task', policy=None):
    req = eph.Request(kind, 'test-1', repo='owner/repo', pr=1, head='a'*40)
    return eph.plan(req, root=tmp_path, policy=policy or config.Ephemeral(max_agents=10),
                    actor='boss', administrator='boss', host=None, now=1000,
                    role_of=lambda _: 'administrator', name='eph-'+kind+'-123abc')


@pytest.mark.parametrize('kind', ['review', 'task', 'merge', 'triage'])
def test_local_bootstrap_golden(tmp_path, monkeypatch, kind):
    monkeypatch.setattr(jp, 'from_quipu', lambda: pytest.fail('unexpected registry read'))
    rec = plan(tmp_path, kind)
    assert rec['harness'] == 'codex'
    hours = dict(review=1, merge=1, triage=2, task=6)
    assert rec['max_turns'] == 40 and rec['deadline'] == 1000 + hours[kind] * 3600
    assert 'agent_type' not in rec
    assert eph.job_verdicts(rec) == eph.VERDICTS
    # Every accepted reason still emits precisely the legacy kind argv.
    for reason in pe.JOB_REASONS[kind]:
        event = dict(repo='owner/repo', pr=1, head='a'*40, job=kind,
                     reason=reason, item='test-1')
        identity = event['repo']
        if reason == 'ci-green':
            event['forge'] = 'forgejo'  # parse() admits ci-green for Forgejo only
            identity = f'forgejo:{identity}'
        event['event_id'] = pe.event_id(identity, event['pr'], event['head'], kind)
        assert pe.parse(json.dumps(event))['job'] == kind
        if kind == 'merge':
            with pytest.raises(ValueError, match='never spawned'):
                pe.argv(pe.parse(json.dumps(event)))
        else:
            assert pe.argv(pe.parse(json.dumps(event))) == [
                '--ephemeral', '--job', kind, '--item', 'test-1', '--repo', 'owner/repo',
                '--pr', '1', '--head', 'a'*40, '--track', 'roadmap']


def rdf_reader(text=None):
    from rdflib import Dataset
    from shantytown.agent_types import JOBS_GRAPH
    graph = Dataset()
    graph.graph(JOBS_GRAPH).parse(data=text or FIXTURE.read_text(), format='turtle')
    def read(query):
        return [{str(k):str(v) for k,v in row.asdict().items()} for row in graph.query(query)]
    return read


@pytest.fixture
def pack(monkeypatch):
    monkeypatch.setenv('SHANTY_JOB_DEFINITIONS', 'quipu')
    original = jp.from_quipu
    monkeypatch.setattr(jp, 'from_quipu', lambda: original(rdf_reader()))


@pytest.mark.parametrize('kind,turns,seconds', [('task',40,5400), ('review',40,3600),
                                              ('merge',2,2400), ('triage',40,3600)])
def test_pack_changes_launch_defaults(tmp_path, pack, kind, turns, seconds):
    rec = plan(tmp_path, kind)
    assert (rec['harness'], rec['max_turns'], rec['deadline']) == ('codex', turns, 1000+seconds)
    assert rec['agent_type']['capability'].endswith(('capabilities', 'review-kit'))
    assert eph.job_verdicts(rec)[0] == 'approve'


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
    monkeypatch.setattr(jp, 'from_quipu', lambda: pytest.fail('fresh registry read'))
    assert eph.job_verdicts(rec, {'verdicts':['blocked']}) == ('blocked',)
    assert 'approve' not in eph.job_verdicts(rec, {'verdicts':['blocked']})


@pytest.mark.parametrize('change', [
    ('aegis:harness "codex"', 'aegis:harness "invented"'),
    ('aegis:turnBudget "40"', 'aegis:turnBudget "0"'),
    ('aegis:lifetimeSeconds "5400"', 'aegis:lifetimeSeconds "-1"'),
    ('aegis:harness "codex"', 'aegis:harness "codex", "claude"'),
    ('st:task a aegis:AgentType', 'st:task a aegis:Missing'),
    ('"blocked"', '"diagnosed"'),
])
def test_invalid_pack_refuses_before_launch(tmp_path, pack, monkeypatch, change):
    bad = tmp_path/'bad.ttl'
    bad.write_text(FIXTURE.read_text().replace(*change))
    monkeypatch.setattr(jp, 'from_quipu', lambda: from_remote(bad.read_text()))
    with pytest.raises(eph.Refused, match='AgentType|unknown job kind'):
        plan(tmp_path)


def test_unavailable_quipu_never_falls_back(tmp_path, pack, monkeypatch):
    def unavailable():
        raise jp.ProfileUnavailable('AgentType resolution UNKNOWN')
    monkeypatch.setattr(jp, 'from_quipu', unavailable)
    with pytest.raises(eph.Refused, match='UNKNOWN'):
        plan(tmp_path)


@pytest.mark.parametrize('kind', ['invented', None, 'auto-merge'])
def test_unknown_kind_refuses(kind):
    with pytest.raises(jp.ProfileUnavailable, match='unknown job kind'):
        jp.resolve(kind)


def test_unknown_source_refuses(monkeypatch):
    monkeypatch.setenv('SHANTY_JOB_DEFINITIONS', 'invented')
    with pytest.raises(jp.ProfileUnavailable, match='unknown job definition source'):
        jp.resolve('task')


def from_remote(text):
    return ORIGINAL_FROM_QUIPU(rdf_reader(text))


ORIGINAL_FROM_QUIPU = jp.from_quipu


def test_quipu_uses_the_same_contract():
    calls = []
    reader = rdf_reader()
    def read(query):
        calls.append(query)
        return reader(query)
    profiles = jp.from_quipu(read)
    assert set(profiles) == set(jp.KINDS)
    assert len(calls) == 4 and all('LIMIT 257' in q for q in calls)
    assert all('GRAPH <urn:camayoc:jobs-source>' in q for q in calls)


def test_quipu_reads_only_jobs_source_graph():
    from rdflib import Dataset
    from shantytown.agent_types import JOBS_GRAPH
    dataset = Dataset(default_union=True)
    text = FIXTURE.read_text()
    dataset.graph(JOBS_GRAPH).parse(data=text, format='turtle')
    decoy = text.replace('aegis:turnBudget "40"', 'aegis:turnBudget "99"')
    dataset.graph('urn:other:jobs').parse(data=decoy, format='turtle')
    dataset.default_context.parse(data=decoy, format='turtle')

    def read(query):
        return [{str(k): str(v) for k, v in row.asdict().items()}
                for row in dataset.query(query)]

    assert jp.from_quipu(read)['task']['turns'] == 40
    # The same valid records elsewhere cannot substitute for a missing pack.
    dataset.graph(JOBS_GRAPH).remove((None, None, None))
    with pytest.raises(jp.ProfileUnavailable, match='AgentType'):
        jp.from_quipu(read)


@pytest.mark.parametrize('fault', ['empty','ambiguous','missing','oversize','error'])
def test_quipu_refuses_unknown_or_ambiguous_contract(fault):
    reader = rdf_reader()
    def read(query):
        rows = reader(query)
        if fault == 'empty': rows=[]
        if fault == 'ambiguous': rows.append(dict(rows[0], turns='3'))
        if fault == 'missing':
            for row in rows: row.pop('profile')
        if fault == 'oversize': rows *= 50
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
                 result=dict(kind='report',verdict='done',summary='root cause found'))
    assert eph.apply_mailbox(tmp_path,rec['name'],state,1001)[0] == state['result']
    state['result']['verdict']='invented'
    with pytest.raises(eph.Refused,match='bound AgentType'):
        eph.apply_mailbox(tmp_path,rec['name'],state,1001)


def test_custom_verdict_shape_changes_report_contract(tmp_path, pack, monkeypatch):
    path = tmp_path/'changed.ttl'
    path.write_text(FIXTURE.read_text().replace(
        'aegis:verdictShape jobs:verdict', 'aegis:verdictShape jobs:task-verdict', 1)
        + '\njobs:task-verdict a sh:NodeShape ; sh:in ("blocked" "repaired") .\n')
    monkeypatch.setattr(jp, 'from_quipu', lambda: from_remote(path.read_text()))
    rec = plan(tmp_path)
    assert 'repaired' in eph.job_verdicts(rec)
    assert 'approve' not in eph.job_verdicts(rec)


def test_triage_does_not_invent_diagnosed(tmp_path, pack):
    rec = plan(tmp_path, 'triage')
    assert 'diagnosed' not in eph.job_verdicts(rec)


def test_ledger_records_shape_declared_diagnosed(tmp_path, pack, monkeypatch):
    text = FIXTURE.read_text()
    text = text.rsplit('aegis:verdictShape jobs:verdict', 1)
    text = 'aegis:verdictShape jobs:triage-verdict'.join(text)
    text += '\njobs:triage-verdict sh:in ("blocked" "diagnosed") .\n'
    monkeypatch.setattr(jp, 'from_quipu', lambda: from_remote(text))
    rec = plan(tmp_path, 'triage')
    eph.write(tmp_path, rec)
    assert 'diagnosed' in eph.job_verdicts(rec)
    # record_result writes the reported word, rather than inferring it from kind.
    ended = eph.record_result(tmp_path, rec['name'], 'diagnosed', 'cause found', 'report', 1001)
    assert ended['result']['verdict'] == 'diagnosed'
    assert 'DIAGNOSED' in eph.report_head(ended)
