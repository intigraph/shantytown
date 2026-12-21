"""Run with QUIPU_TEST_SERVER pointing to a jemalloc-enabled quipu-server."""
from contextlib import contextmanager
import json
import os
import shutil
import socket
import subprocess
import time

import pytest

from shantytown import workflow_recruitment as wr
from shantytown.gate_verdict import Quipu
from test_workflow_recruitment import HEAD, fixture

RUN = 'urn:shuttle:run:recruit'
WINDOW = 'urn:test:window'
GITHUB = 'https://example.org/operational/github'
DEFINITIONS = 'urn:shuttle:definitions'
ONTO = 'https://example.org/ontology/'


@pytest.fixture
def server(tmp_path, monkeypatch):
    binary = os.environ.get('QUIPU_TEST_SERVER')
    if not binary:
        pytest.skip('set QUIPU_TEST_SERVER for the local allocation test')
    monkeypatch.setenv('SHUTTLE_OPEN_DATASET', 'urn:shuttle:dataset:open')
    monkeypatch.setenv('SHUTTLE_DEFINITIONS_GRAPH', DEFINITIONS)
    monkeypatch.setenv('SHANTY_ONTO_NS', ONTO)
    monkeypatch.setenv('CAMAYOC_PLANE_NS', 'https://example.org/plane/')
    monkeypatch.setenv('NO_PROXY', '127.0.0.1')
    monkeypatch.setattr('shantytown.quipu.request_headers', lambda: {'Content-Type': 'application/json'})
    return lambda: running(binary, tmp_path)


@contextmanager
def running(binary, tmp_path):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        address = sock.getsockname()
    bind = f'127.0.0.1:{address[1]}'
    log = tmp_path / 'requests'
    with log.open('w') as output, subprocess.Popen(
        ['prlimit', '--cpu=120', '--as=2147483648', '--', shutil.which(binary),
         '--db', str(tmp_path / 'db'), '--bind', bind],
        cwd=tmp_path, env={'HOME': str(tmp_path), 'TOKIO_WORKER_THREADS': '2'},
        stdout=output, stderr=subprocess.STDOUT,
    ) as process:
        try:
            for _ in range(100):
                assert process.poll() is None, log.read_text()[-1000:]
                try:
                    with socket.create_connection(address, timeout=.1):
                        break
                except OSError:
                    time.sleep(.05)
            else:
                pytest.fail('local Quipu did not start')
            yield Quipu('http://' + bind, timeout=5), log, process.pid
        finally:
            process.terminate()
            try:
                process.wait(5)
            except subprocess.TimeoutExpired:
                process.kill()


def peaks(log, pid, clients):
    records = [json.loads(line) for line in log.read_text().splitlines() if line.startswith('{')]
    assert clients
    result = []
    for client in clients:
        start, end = [r for r in records if r.get('client') == client and
                      r.get('event') in ('request_start', 'request_complete')]
        assert start['event'] == 'request_start' and end['event'] == 'request_complete'
        assert start['server_process_id'] == end['server_process_id'] == pid
        assert type(start['request_id']) is int
        assert start['request_id'] == end['request_id']
        assert end['endpoint'] == '/query' and end['status'] == 200
        assert end['completion_outcome'] == 'response'
        peak = end['request_peak_alloc_bytes']
        # The cold first query includes server initialization (~730 KiB).
        # Other probes measured below 100 KiB, leaving >2x headroom.
        ceiling = 1024 * 1024 if not result else 256 * 1024
        assert type(peak) is int and 0 < peak <= ceiling, (client, peak)
        result.append(peak)
    return result


def test_recruitment_allocations(server):
    with server() as (db, log, pid):
        seed(db)
    # Restart for each measurement so a previous query cannot prime the store.
    with server() as (db, log, pid):
        measure(db, log, pid)
        grow(Quipu(db.server, timeout=30))
    with server() as (db, log, pid):
        measure(db, log, pid)
        add(Quipu(db.server, timeout=30), GITHUB, observation('conflict', 'urn:github:pr:1', 'b' * 40))
    with server() as (db, log, pid):
        measure(db, log, pid, 'head missing or ambiguous')
        add(Quipu(db.server, timeout=30), WINDOW, f'<urn:event:3> <{wr.CORE}inRun> <{RUN}> .')
    with server() as (db, log, pid):
        measure(db, log, pid, 'history incomplete')
        _, _, replies = fixture()
        event = {'run': 'recruit', 'from': 'spawned', 'step': 'fail', 'to': 'failed',
                 'definition_digest': json.loads(replies[0][0]['record'])['definition_digest']}
        add(Quipu(db.server, timeout=30), WINDOW,
            f'<urn:event:3> <{wr.RDF}value> {json.dumps(json.dumps(event))} .')
    with server() as (db, log, pid):
        measure(db, log, pid, 'run is terminal')


def post(db, path, **body):
    return db._post(path, body, {'Content-Type': 'application/json'})


def add(db, graph, turtle):
    assert post(db, '/knot', turtle=turtle, **({'graph': graph} if graph else {}))['conforms']


def seed(db):
    _, _, replies = fixture()
    start, definition = (r[0]['record'] for r in replies[:2])
    digest = json.loads(start)['definition_digest']

    for graph in (WINDOW, GITHUB, DEFINITIONS):
        post(db, '/graph/create', graph=graph)
    post(db, '/datasets', action='create', name='urn:shuttle:dataset:open', members=[WINDOW],
         actor='test', timestamp='2026-01-01T00:00:00Z')
    add(db, WINDOW, f'<{RUN}> <{wr.RDF}value> {json.dumps(start)} .')
    add(db, DEFINITIONS, f'<urn:shuttle:definition:sha256:{digest}> <{wr.RDF}value> {json.dumps(definition)} .')
    add(db, None, f'<st:review> a <{ONTO}AgentType> . <{RUN}> <{wr.Q}firedBy> <urn:firing:1> .')
    add(db, GITHUB, f'''<urn:github:pr:1> a <{ONTO}GitHubPullRequest> ;
        <{ONTO}inGitHubRepository> <urn:repo> ; <{ONTO}githubNumber> "1" .
        <urn:repo> <{ONTO}githubFullName> "intigraph/shantytown" .''')

    add(db, GITHUB, observation('a', 'urn:github:pr:1') + observation('b', 'urn:github:pr:1'))


def observation(i, focus, head=HEAD):
    return f'''<urn:activity:{i}> <{ONTO}aboutGitHubEntity> <{focus}> ;
        <{ONTO}commitSha> "{head}" ; <{ONTO}occurredAt> "2026-01-01T00:00:00Z" ;
        <{ONTO}githubEventKind> "pull_request.synchronize" .\n'''


def grow(db):
    # 8 additional graphs, 4,096 triples there and 6,144 in the target graphs.
    for n in range(8):
        graph = f'urn:noise:{n}'
        post(db, '/graph/create', graph=graph)
        if n == 0:
            add(db, graph, f'<{RUN}> <{wr.RDF}value> "decoy" ; <{wr.Q}firedBy> <urn:other> .')
        data = ''.join(observation(i, f'urn:other:{i}') for i in range(n * 128, (n + 1) * 128))
        add(db, graph, data)
        add(db, GITHUB, data)
        add(db, WINDOW, ''.join(f'<urn:e:{i}> <{wr.CORE}inRun> <urn:r:{i}> ; <{wr.RDF}value> "other" .\n'
                for i in range(n * 128, (n + 1) * 128)))


def measure(db, log, pid, refusal=None):
    _, info, _ = fixture()
    read = db.query
    clients = []

    def measured(*args, **kwargs):
        db.client = f'recruit-{len(clients)}'
        clients.append(db.client)
        return read(*args, **kwargs)

    db.query = measured
    if refusal:
        with pytest.raises(wr.eph.Refused, match=refusal):
            wr.resolve(RUN, quipu=db, gh=lambda _: info)
    else:
        binding = wr.resolve(RUN, quipu=db, gh=lambda _: info)
        assert binding.request.head == HEAD and binding.firing == 'urn:firing:1'
    print('request peaks in bytes', peaks(log, pid, clients))


@pytest.mark.parametrize('peak', [None, 0, '42', 1024 * 1024 + 1])
def test_unproved_or_excessive_allocation_fails(tmp_path, peak):
    log = tmp_path / 'requests'
    start = dict(event='request_start', client='test', server_process_id=1, request_id=2)
    end = dict(start, event='request_complete', endpoint='/query', status=200,
               completion_outcome='response', request_peak_alloc_bytes=peak)
    log.write_text(json.dumps(start) + '\n' + json.dumps(end))
    with pytest.raises(AssertionError):
        peaks(log, 1, ['test'])
