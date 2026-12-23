"""Tools inherit the launched card's task, never the controller's task."""
import json
import os
import shlex
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from shantytown.harness import get
from shantytown.protocols import Agent
from shantytown.task_attribution import environment


@pytest.mark.parametrize('program', ['claude', 'codex', 'opencode', 'agy'])
@pytest.mark.parametrize('job', [None, 'task', 'triage', 'review', 'merge', 'apply'])
@pytest.mark.parametrize('item', ['sample-1', None])
def test_launch_task_environment(tmp_path, program, job, item):
    root = tmp_path / 'root'
    root.mkdir()
    name = 'eph-task-abcdef' if job else 'writer'
    if job:
        name = f'eph-{job}-abcdef'
        (root / 'ephemeral').mkdir()
        record = {'name': name, 'job': job}
        if item:
            record['item'] = item
        (root / 'ephemeral' / f'{name}.json').write_text(json.dumps(record))
    card = Agent(name, role='worker', harness=program, workspace=str(tmp_path))
    launch = get(program).launch(card, str(tmp_path / 'settings.json'), root=root)
    assignments = dict(token.split('=', 1) for token in shlex.split(launch)
                       if '=' in token and not token.startswith('-'))
    assert '-u QUIPU_AGENT_CLASS' in launch
    assert assignments.get('QUIPU_AGENT_CLASS') == (
        f'eph-{job}' if job and job != 'apply' else None)
    assert assignments['SHANTY_AGENT'] == name
    task = f'eph-{job}' + (f'-{item}' if item else '') if job else 'worker'
    assert {key: assignments[key] for key in ('SHANTY_TASK', 'QUIPU_TASK', 'QUIPU_AGENT')} == {
        'SHANTY_TASK': task, 'QUIPU_TASK': task, 'QUIPU_AGENT': name}


def test_sd_request_carries_job_task(tmp_path):
    sd = os.environ.get('SEEDS_TEST_BINARY')
    if not sd:
        pytest.skip('set SEEDS_TEST_BINARY to a Seeds CLI admitted for fake transport tests')
    root = tmp_path / 'root'
    (root / 'ephemeral').mkdir(parents=True)
    name = 'eph-task-abcdef'
    (root / 'ephemeral' / f'{name}.json').write_text(json.dumps({
        'name': name, 'job': 'task', 'item': 'sample-1'}))
    headers = []

    class Transport(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')

        def do_POST(self):
            headers.append({key.lower(): value for key, value in self.headers.items()})
            self.rfile.read(int(self.headers.get('Content-Length', 0)))
            self.send_response(400)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Transport)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env = {**os.environ, 'HOME': str(tmp_path),
               **environment(Agent(name), root)}
        subprocess.run([sd, '--quipu', f'http://127.0.0.1:{server.server_port}',
                        '--graph', 'https://example.org/project/sample', 'show', 'sample-1', '--json'],
                       env=env, cwd=tmp_path, capture_output=True, timeout=20)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert headers
    assert all(h.get('x-quipu-client') == 'seeds/show' for h in headers)
    assert all(h.get('x-quipu-task') == 'eph-task-sample-1' for h in headers)
    assert all(h.get('x-quipu-agent') == name for h in headers)


@pytest.mark.parametrize("program", ["claude", "codex", "opencode", "agy"])
def test_launch_exports_capture_policy(tmp_path, program):
    from tests.test_capture_router import configure, item
    configure(tmp_path)
    item(tmp_path, "quiet")
    card = Agent("demo", role="worker", harness=program, workspace=str(tmp_path))
    launch = get(program).launch(card, str(tmp_path / "settings.json"), root=tmp_path)
    assert "SHANTY_CAPTURE_LEVEL=quiet" in shlex.split(launch)
    assert "SHANTY_CAPTURE_DESTINATION=spool" in shlex.split(launch)
