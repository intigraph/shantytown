import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from rdflib import Graph, Literal, RDF, URIRef
from rdflib.namespace import SH
from pyshacl import validate

from shantytown import agent_types as at, ephemeral as eph, workflow_recruitment as wr
from shantytown.config import Ephemeral
from shantytown import job_runs
from test_ephemeral import _rec, _st, codex_store, store  # noqa: F401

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
    activity = 'urn:activity:1'
    replies = [[{'record': json.dumps(start)}], [{'record': json.dumps(definition)}],
               [{'id': key} for key, _ in events]]
    if events:
        replies.append([{'id': key, 'value': record} for key, record in events if record])
    replies.extend([[{'performer': performer}], [{'repository': 'urn:repo', 'pr': '1'}],
                    [{'repo': 'intigraph/shantytown'}], [{'id': activity}],
                    [{'id': activity, 'value': 'pull_request.opened'}],
                    [{'id': activity, 'value': '2026-01-01T00:00:00Z'}],
                    [{'id': activity, 'value': HEAD}], [{'firing': 'urn:firing:1'}], []])

    class Quipu:
        def query(self, query, *, graph):
            assert graph and 'GRAPH ?' not in query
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
    assert binding.ledger() == dict(workflow_run='urn:shuttle:run:recruit', step='review', firing='urn:firing:1',
                                    wasInformedBy='urn:shuttle:run:recruit')


def test_unhosted_performer_refuses_before_github():
    quipu, _, _ = fixture('urn:other:agent')
    with pytest.raises(eph.Refused, match='not a hosted'):
        wr.resolve('urn:shuttle:run:recruit', quipu=quipu,
                   gh=lambda _: pytest.fail('must not read GitHub'))


def test_duplicate_observations_cannot_hide_ambiguous_head():
    quipu, info, _ = fixture()
    read = quipu.query
    observations = Graph()
    for index, head in enumerate((HEAD, HEAD, 'b' * 40)):
        activity = URIRef(f'urn:activity:{index}')
        for predicate, value in (
                ('aboutGitHubEntity', URIRef('urn:github:pr:1')),
                ('commitSha', Literal(head)),
                ('occurredAt', Literal('2026-01-01T00:00:00Z')),
                ('githubEventKind', Literal('pull_request.synchronize'))):
            observations.add((activity, URIRef(wr.ontology_base() + predicate), value))
    def query(text, *, graph):
        reply = read(text, graph=graph)
        if text.startswith('SELECT ?id'):
            return [{str(key): str(value) for key, value in row.asdict().items()}
                    for row in observations.query(text)]
        return reply
    quipu.query = query
    with pytest.raises(eph.Refused, match='head missing or ambiguous'):
        wr.resolve('urn:shuttle:run:recruit', quipu=quipu, gh=lambda _: info)


@pytest.mark.parametrize('rows', [[], [{'repository': 'urn:repo'}], [{'pr': '1'}],
    [{'repository': 'urn:repo', 'pr': '1'}, {'repository': 'urn:other', 'pr': '1'}],
    [{'repository': 'urn:repo', 'pr': '1'}, {'repository': 'urn:repo', 'pr': '2'}]])
def test_missing_or_ambiguous_focus_fields_refuse(rows):
    quipu, _, replies = fixture()
    replies[4] = rows
    with pytest.raises(eph.Refused, match='missing or ambiguous'):
        wr.resolve('urn:shuttle:run:recruit', quipu=quipu,
                   gh=lambda _: pytest.fail('invalid focus must refuse'))


@pytest.mark.parametrize('body', ['', 'Bead: it-1\nBead: it-2'])
def test_missing_or_ambiguous_item_refuses(body):
    quipu, info, _ = fixture()
    info['body'] = body
    with pytest.raises(eph.Refused, match='exactly one primary'):
        wr.resolve('urn:shuttle:run:recruit', quipu=quipu, gh=lambda _: info)


def test_moved_head_refuses():
    quipu, info, _ = fixture()
    info['head']['sha'] = 'b' * 40
    with pytest.raises(eph.Refused, match='head moved'):
        wr.resolve('urn:shuttle:run:recruit', quipu=quipu, gh=lambda _: info)


def test_completed_holder_keeps_idempotency(tmp_path):
    quipu, info, _ = fixture()
    binding = wr.resolve('urn:shuttle:run:recruit', quipu=quipu, gh=lambda _: info)
    eph.write(tmp_path, dict(name='eph-review-abcdef', state=eph.DONE, result={'verdict': 'approve', 'cause': 'report'}, **binding.ledger()))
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
    # Exact served workflow-recruitment bytes, verified 2026-12-03.
    served = (FIXTURES / 'shapes.ttl').read_bytes()
    assert hashlib.sha256(served).hexdigest() == (
        '726d261f43142ed9db709c62d7cd29f9837460c6b94782ab36fd106b451f8bca')
    shapes = Graph().parse(data=served, format='turtle')
    source_base = next(str(term)[:-len('AgentType')] for term in shapes.objects(None, SH.targetClass) if str(term).endswith('AgentType'))
    shapes = Graph().parse(data=served.decode().replace(source_base, at.ontology_base()), format='turtle')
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
            pytest.fail('provenance must not make a separate write')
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


def test_projection_adapter_receives_only_agent_type_data():
    policy = Ephemeral()
    def runner(argv, **kw):
        assert argv == ['governed-writer']
        assert kw['input'] == at.review_turtle(policy)
        graph = Graph().parse(data=kw['input'], format='turtle')
        assert set(graph.subjects()) == {URIRef('st:review')}
        assert not list(graph.triples((None, RDF.type, SH.NodeShape)))
        return SimpleNamespace(returncode=0)
    class Quipu:
        def query(self, query):
            return [dict(harness='codex', turns='40', seconds='3600',
                         profile='st:review-kit', verdict='st:review-verdict')]
    at.project(policy, command=['governed-writer'], quipu=Quipu(), runner=runner)


@pytest.mark.parametrize('state,verdict,cause', [
    (eph.LIVE, None, None), (eph.LAUNCHING, None, None),
    (eph.ENDING, 'blocked', 'report'), (eph.DONE, 'request-changes', 'report'),
])
def test_live_or_reported_verdict_holds(tmp_path, state, verdict, cause):
    binding = wr.Binding('urn:run:1', 'review', None, None)
    eph.write(tmp_path, dict(name='eph-review-aaaaaa', state=state,
        result={'verdict': verdict, 'cause': cause}, **binding.ledger()))
    with eph.lock(tmp_path), pytest.raises(eph.Refused, match='aaaaaa'):
        wr.refuse_duplicate(tmp_path, binding)


@pytest.mark.parametrize('verdict,cause', [('blocked', 'report'), ('failed', 'report'),
                                          ('failed', 'timeout'), (None, 'timeout')])
def test_failed_holder_admits_one_replacement(tmp_path, verdict, cause):
    binding = wr.Binding('urn:run:1', 'review', None, None)
    eph.write(tmp_path, dict(name='eph-review-aaaaaa', state=eph.DONE,
        result={'verdict': verdict, 'cause': cause}, **binding.ledger()))
    with eph.lock(tmp_path):
        previous = wr.refuse_duplicate(tmp_path, binding)
        assert previous == 'eph-review-aaaaaa'
        eph.write(tmp_path, dict(name='eph-review-bbbbbb', state=eph.LAUNCHING,
            supersedes=previous, **binding.ledger()))
    with eph.lock(tmp_path), pytest.raises(eph.Refused, match='bbbbbb'):
        wr.refuse_duplicate(tmp_path, binding)


def test_provenance_retained_without_signer():
    entry = job_runs.begin(dict(name='eph-review-aaaaaa', workflow_run='urn:run:parent'), None)
    assert entry['wasInformedBy'] == 'urn:run:parent'


def test_hosted_set_controls_admission(monkeypatch):
    monkeypatch.setattr(wr, 'HOSTED', {'urn:other:agent'})
    quipu, info, _ = fixture('urn:other:agent')
    assert wr.resolve('urn:shuttle:run:recruit', quipu=quipu, gh=lambda _: info).step == 'review'


def test_missing_served_agent_type_refuses():
    quipu, info, replies = fixture()
    replies[3] = []
    with pytest.raises(eph.Refused, match='class read-back'):
        wr.resolve('urn:shuttle:run:recruit', quipu=quipu, gh=lambda _: info)


def test_projection_reads_served_class():
    def query(text):
        assert f'<{at.ontology_base()}AgentType>' in text
        assert 'https://w3id.org/intigraph/quechua/ns#' not in text
        return [dict(harness='codex', turns='40', seconds='3600',
                     profile='st:review-kit', verdict='st:review-verdict')]
    at.project(Ephemeral(), command=['governed-writer'], quipu=SimpleNamespace(query=query),
               runner=lambda *a, **kw: SimpleNamespace(returncode=0))


@pytest.mark.parametrize('brake', ['cap', 'governor'])
def test_capacity_refusal_preserves_recruiting_run(codex_store, monkeypatch, capsys, brake):
    from shantytown import cli
    from shantytown.fleet_governor import CapacityWait
    root = codex_store[0]
    quipu, info, replies = fixture()
    replies[5] = [{'repo': 'o/n'}]
    for side in ('head', 'base'):
        info[side]['repo']['full_name'] = 'o/n'
    exported = list(replies)
    original = json.dumps(exported, sort_keys=True)
    monkeypatch.setattr(cli, '_spawn_quipu', lambda a: quipu)
    monkeypatch.setattr(cli, '_gh_json', lambda path: info)
    if brake == 'cap':
        _rec(root, name='eph-task-000001', state=eph.LIVE)
    else:
        monkeypatch.setattr(cli, '_spawn_governor_refusal',
                            lambda *a: CapacityWait('fixture capacity refused'))
    before = eph.records(root)
    assert _st(root, '--ephemeral', '--workflow-run',
               'urn:shuttle:run:recruit') == cli.REFUSED
    assert ('over cap' if brake == 'cap' else 'fixture capacity refused') in capsys.readouterr().err
    assert eph.records(root) == before
    assert not eph.tickets(root)
    # The reader exposes no write method, and consumes only the exported facts.
    assert not replies
    assert json.dumps(exported, sort_keys=True) == original


def test_event_without_record_is_not_an_empty_history():
    quipu, info, _ = fixture(events=[('urn:event:7', None)])
    with pytest.raises(eph.Refused, match='history incomplete'):
        wr.resolve('urn:shuttle:run:recruit', quipu=quipu, gh=lambda _: info)


@pytest.mark.parametrize('index', [2, 6])
def test_history_overflow_refuses(index):
    quipu, info, replies = fixture()
    replies[index] = [{'id': f'urn:event:{i}'} for i in range(1025)]
    with pytest.raises(eph.Refused, match='overflow'):
        wr.resolve('urn:shuttle:run:recruit', quipu=quipu, gh=lambda _: info)


def test_conflicting_root_and_window_firing_refuses():
    quipu, info, replies = fixture()
    replies[-1] = [{'firing': 'urn:firing:2'}]
    with pytest.raises(eph.Refused, match='firing missing or ambiguous'):
        wr.resolve('urn:shuttle:run:recruit', quipu=quipu, gh=lambda _: info)


def test_selected_store_controls_scopes(tmp_path, monkeypatch):
    monkeypatch.setenv('SHUTTLE_OPEN_DATASET', 'urn:wrong')
    (tmp_path / 'shantytown.toml').write_text(
        '[env]\nSHUTTLE_OPEN_DATASET = "urn:windows"\n'
        'SHUTTLE_DEFINITIONS_GRAPH = "urn:definitions"\n'
        'CAMAYOC_PLANE_NS = "https://example.org/plane/"\n'
        'SHANTY_ONTO_NS = "urn:custom:"\n')
    quipu, info, _ = fixture()
    read = quipu.query
    scopes = []

    def scoped(text, *, graph):
        scopes.append(graph)
        if 'GitHubPullRequest' in text:
            assert '<urn:custom:GitHubPullRequest>' in text
        return read(text, graph=graph)

    quipu.query = scoped
    wr.resolve('urn:shuttle:run:recruit', quipu=quipu, gh=lambda _: info, root=tmp_path)
    assert set(scopes) == {'urn:windows', 'urn:definitions', wr.ROOT,
                           'https://example.org/operational/github'}
