import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from rdflib import Graph
from pyshacl import validate

from shantytown import agent_types as at, ephemeral as eph, workflow_recruitment as wr
from shantytown.config import Ephemeral
from shantytown import job_runs

FIXTURES = Path(__file__).parent / 'fixtures/recruitment'
HEAD = 'a' * 40


def fixture(performer='st:review', events=()):
    definition = json.loads((FIXTURES / 'review-v2.json').read_text())
    definition['transitions'][0]['performer'] = performer
    digest = hashlib.sha256(json.dumps(definition, sort_keys=True, separators=(',', ':'),
                                       ensure_ascii=True).encode()).hexdigest()
    start = dict(type='start', run='recruit', definition=definition['name'],
                 definition_version='2', definition_digest=digest, state='spawned',
                 parameters={'focus': 'urn:github:pr:1'})
    replies = [[{'record': json.dumps(start)}], [{'record': json.dumps(definition)}], list(events),
               [{'repo': 'intigraph/shantytown', 'pr': '1'}], [{'head': HEAD}],
               [{'firing': 'urn:firing:1'}]]
    class Quipu:
        def query(self, query):
            return replies.pop(0)
    info = dict(number=1, state='open', draft=False, body='Bead: aegis-za4f.22.3',
                head={'sha': HEAD, 'repo': {'full_name': 'intigraph/shantytown'}},
                base={'repo': {'full_name': 'intigraph/shantytown'}})
    return Quipu(), info, replies


def test_derives_focus_and_ledger():
    quipu, info, _ = fixture()
    binding = wr.resolve('urn:shuttle:run:recruit', quipu=quipu, gh=lambda _: info)
    assert binding.request == eph.Request(job='review', item='aegis-za4f.22.3',
        repo='intigraph/shantytown', pr=1, head=HEAD, harness='codex')
    assert binding.ledger() == dict(workflow_run='urn:shuttle:run:recruit', step='review', firing='urn:firing:1')


def test_unhosted_performer_refuses_before_github():
    quipu, _, _ = fixture('urn:other:agent')
    with pytest.raises(eph.Refused, match='not a hosted'):
        wr.resolve('urn:shuttle:run:recruit', quipu=quipu,
                   gh=lambda _: pytest.fail('must not read GitHub'))


def test_moved_head_refuses():
    quipu, info, _ = fixture()
    info['head']['sha'] = 'b' * 40
    with pytest.raises(eph.Refused, match='head moved'):
        wr.resolve('urn:shuttle:run:recruit', quipu=quipu, gh=lambda _: info)


def test_completed_holder_keeps_idempotency(tmp_path):
    quipu, info, _ = fixture()
    binding = wr.resolve('urn:shuttle:run:recruit', quipu=quipu, gh=lambda _: info)
    eph.write(tmp_path, dict(name='eph-review-abcdef', state=eph.DONE, **binding.ledger()))
    with eph.lock(tmp_path), pytest.raises(eph.Refused, match='eph-review-abcdef'):
        wr.refuse_duplicate(tmp_path, binding)
    other = wr.Binding(binding.workflow_run, 'other', None, binding.request)
    with eph.lock(tmp_path):
        wr.refuse_duplicate(tmp_path, other)


def test_projection_conforms_and_negative_control():
    policy = Ephemeral(limits={'review': {'max_turns': 12, 'lifetime_minutes': 7}})
    turtle = at.review_turtle(policy)
    assert '"12"^^xsd:positiveInteger' in turtle
    assert '"420"^^xsd:positiveInteger' in turtle
    shapes = Graph().parse(FIXTURES / 'shapes.ttl')
    assert validate(Graph().parse(data=turtle, format='turtle'), shacl_graph=shapes)[0]
    bad = turtle.replace('"12"^^xsd:positiveInteger', '"0"^^xsd:integer')
    assert not validate(Graph().parse(data=bad, format='turtle'), shacl_graph=shapes)[0]


def test_governed_projection_requires_exact_readback():
    policy = Ephemeral()
    runner = lambda *a, **kw: SimpleNamespace(returncode=0)
    quipu = SimpleNamespace(query=lambda _: [])
    with pytest.raises(eph.Refused, match='UNKNOWN'):
        at.project(policy, command=['governed-writer'], quipu=quipu, runner=runner)


def test_job_keeps_own_run_and_signer(monkeypatch):
    monkeypatch.setenv('SHANTY_JOB_DEFINITIONS', 'local')
    class Signer:
        identity = 'registered'
        def start(self, definition, run):
            assert run == 'eph-review-abcdef'
        def informed_by(self, run, parent):
            assert (run, parent) == ('eph-review-abcdef', 'urn:shuttle:run:recruit')
    entry = job_runs.begin(dict(name='eph-review-abcdef', job='review',
                               workflow_run='urn:shuttle:run:recruit'), Signer())
    assert entry['error'] is None
    assert entry['wasInformedBy'] == 'urn:shuttle:run:recruit'


def test_spawn_parser_accepts_derived_request_without_manual_fields():
    from shantytown import cli
    args = cli._parse_args(['agent', 'spawn', '--ephemeral', '--workflow-run',
                            'urn:shuttle:run:recruit'])
    assert args.workflow_run == 'urn:shuttle:run:recruit'
    assert args.job is None and args.item is None


def test_mutated_definition_refuses_before_focus():
    quipu, info, replies = fixture()
    raw = json.loads(replies[1][0]['record'])
    raw['transitions'][0]['performer'] = 'urn:attacker'
    replies[1][0]['record'] = json.dumps(raw)
    with pytest.raises(eph.Refused, match='pin mismatch'):
        wr.resolve('urn:shuttle:run:recruit', quipu=quipu, gh=lambda _: info)


def test_projection_adapter_receives_exact_dry_run_bytes():
    policy = Ephemeral()
    def runner(argv, **kw):
        assert argv == ['governed-writer']
        assert kw['input'] == at.review_turtle(policy)
        return SimpleNamespace(returncode=0)
    class Quipu:
        def query(self, query):
            return [dict(harness='codex', turns='40', seconds='3600',
                         profile='st:review-kit', verdict='st:review-verdict')]
    at.project(policy, command=['governed-writer'], quipu=Quipu(), runner=runner)
