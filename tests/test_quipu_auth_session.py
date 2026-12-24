"""Real subprocess/session boundaries with fake servers and private homes."""
import os
import shutil
from pathlib import Path
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from shantytown import quipu_auth


def test_resolver_and_shadowed_files(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.delenv('QUIPU_AUTH_TOKEN', raising=False)
    monkeypatch.delenv('QUIPU_AUTH_TOKEN_FILE', raising=False)
    legacy = tmp_path / '.config/example-legacy/quipu_token'
    legacy.parent.mkdir(parents=True)
    legacy.write_text('legacy')
    assert quipu_auth.token() == ''
    canonical = tmp_path / '.config/quipu/token'
    canonical.parent.mkdir()
    canonical.write_text('canonical\n')
    assert quipu_auth.token() == 'canonical'
    monkeypatch.setenv('QUIPU_AUTH_TOKEN', '  inline \n')
    monkeypatch.setenv('QUIPU_AUTH_TOKEN_FILE', str(legacy))
    assert quipu_auth.token() == 'inline'
    monkeypatch.setenv('QUIPU_AUTH_TOKEN', ' \n')
    assert quipu_auth.token() == 'legacy'
    monkeypatch.setenv('QUIPU_AUTH_TOKEN_FILE', str(tmp_path / 'absent'))
    assert quipu_auth.token() == ''


def test_real_registry_401_once_across_subprocesses(tmp_path):
    seen = []
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            seen.append(self.path)
            self.send_response(200 if self.path == "/query" else 401)
            self.end_headers()
            self.wfile.write(b'{"rows": []}' if self.path == "/query" else b'fixture-response-secret')
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f'http://127.0.0.1:{server.server_port}'
    env = dict(os.environ, HOME=str(tmp_path), XDG_STATE_HOME=str(tmp_path / 'state'),
               QUIPU_AUTH_TOKEN='fixture-token', QUIPU_SESSION='fixture-one')
    code = '''
import sys
from shantytown.quipu import QuipuRegistry
try:
    QuipuRegistry(server=sys.argv[1], onto='http://fixture.example/ontology/')._knot('fixture')
except Exception as error:
    print(type(error).__name__)
'''
    def run(endpoint=url):
        return subprocess.run([sys.executable, '-c', code, endpoint], env=env,
                              capture_output=True, text=True, timeout=10)
    try:
        results = [run() for _ in range(3)]
        assert seen == ['/knot']
        assert sum('st: Quipu credential' in r.stderr for r in results) == 1
        assert all('fixture-response-secret' not in r.stderr + r.stdout for r in results)
        env['QUIPU_SESSION'] = 'fixture-two'
        assert run().returncode == 0
        assert len(seen) == 2
        assert run(url + '/other').returncode == 0
        assert len(seen) == 3
        env['QUIPU_SESSION'] = 'fixture-missing'
        env['QUIPU_AUTH_TOKEN'] = ''
        env['QUIPU_AUTH_TOKEN_FILE'] = str(tmp_path / 'absent')
        missing = [run() for _ in range(3)]
        assert len(seen) == 3
        assert sum('st: Quipu credential' in r.stderr for r in missing) == 1
        assert all('QuipuWriteRejected' in r.stdout for r in missing)
        read = subprocess.run([sys.executable, '-c',
            "from shantytown.quipu import QuipuRegistry; import sys; QuipuRegistry(server=sys.argv[1], onto='http://fixture.example/ontology/')._query('SELECT ?s WHERE {}')", url],
            env=env, capture_output=True, text=True, timeout=10)
        assert read.returncode == 0, read.stderr
        assert seen[-1] == '/query'
        markers = list((tmp_path / 'state/shantytown/quipu-auth').glob('*.disabled'))
        assert len(markers) == 4
        assert all(p.stat().st_mode & 0o777 == 0o600 for p in markers)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_redaction_covers_all_shadowed_sources(tmp_path, monkeypatch):
    from shantytown.stats import _known_quipu_bearers
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('QUIPU_AUTH_TOKEN', 'inline-secret-fixture-value')
    values = []
    for relative, value in [('.config/quipu/token', 'canonical-secret-fixture-value'),
                            ('explicit', 'explicit-secret-fixture-value'),
                            ('.config/example/quipu_token', 'legacy-secret-fixture-value')]:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
        values.append(value.encode())
    monkeypatch.setenv('QUIPU_AUTH_TOKEN_FILE', str(tmp_path / 'explicit'))
    monkeypatch.setenv('QUIPU_TOKEN_FILE', str(tmp_path / '.config/example/quipu_token'))
    assert set(_known_quipu_bearers()) >= set(values + [b'inline-secret-fixture-value'])


def test_redaction_names_no_deployment_token_path(tmp_path, monkeypatch):
    # A deployment-specific token file is masked only once configured: a fresh
    # install has no built-in path under another deployment's config directory.
    from shantytown.stats import _known_quipu_bearers
    monkeypatch.setenv('HOME', str(tmp_path))
    for name in ('QUIPU_AUTH_TOKEN', 'QUIPU_AUTH_TOKEN_FILE', 'QUIPU_TOKEN_FILE'):
        monkeypatch.delenv(name, raising=False)
    private = tmp_path / '.config/example/quipu_token'
    private.parent.mkdir(parents=True)
    private.write_text('deployment-secret-fixture-value')
    assert _known_quipu_bearers() == ()
    monkeypatch.setenv('QUIPU_AUTH_TOKEN_FILE', str(private))
    assert _known_quipu_bearers() == (b'deployment-secret-fixture-value',)


# The capture hook runs as its own process and never had the CLI fold [env]
# into its environment, so a token file named only there stayed in the
# transcript. These drive the real hook entry with fixture tokens only.
SHARED_FIXTURE = 'shared-fixture-token-0123456789abcdef'
AGENT_FIXTURE = 'agent-fixture-token-fedcba9876543210'


def _hook_env(home):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(('QUIPU_', 'SHANTY_', 'ST_'))}
    env['HOME'] = str(home)
    return env


def _run_capture(root, home, transcript, env, event='PostToolUse'):
    import json
    payload = {'hook_event_name': event, 'session_id': 's1',
               'transcript_path': str(transcript)}
    if event == 'PostToolUse':
        payload.update(tool_name='Bash', tool_input={'command': 'echo'})
    return subprocess.run(
        [sys.executable, '-m', 'shantytown.stats', 'capture', '--root', str(root)],
        input=json.dumps(payload), capture_output=True, text=True, env=env,
        cwd=str(Path(__file__).resolve().parents[1]), timeout=60)


def _fixture(tmp_path, env_table):
    root, home = tmp_path / 'root', tmp_path / 'home'
    root.mkdir(parents=True)
    home.mkdir()
    shared = tmp_path / 'shared-token'
    shared.write_text(SHARED_FIXTURE + '\n')
    agent = tmp_path / 'agent-token'
    agent.write_text(AGENT_FIXTURE + '\n')
    lines = ['[env]'] + [f'{k} = "{v}"' for k, v in env_table(shared).items()]
    (root / 'shantytown.toml').write_text('\n'.join(lines) + '\n')
    transcript = tmp_path / 'session.jsonl'
    transcript.write_text('{"out": "shared=%s agent=%s"}\n' % (SHARED_FIXTURE, AGENT_FIXTURE))
    return root, home, agent, transcript


def test_capture_masks_token_file_named_only_in_config_env(tmp_path):
    for key in ('QUIPU_AUTH_TOKEN_FILE', 'QUIPU_TOKEN_FILE'):
        sub = tmp_path / key
        sub.mkdir()
        root, home, _agent, transcript = _fixture(sub, lambda shared: {key: str(shared)})
        result = _run_capture(root, home, transcript, _hook_env(home))
        assert result.returncode == 0
        assert SHARED_FIXTURE not in transcript.read_text(), key
        assert SHARED_FIXTURE not in result.stderr + result.stdout


def test_capture_masks_shared_file_when_agent_has_own_credential(tmp_path):
    root, home, agent, transcript = _fixture(
        tmp_path, lambda shared: {'QUIPU_AUTH_TOKEN_FILE': str(shared)})
    env = _hook_env(home)
    env['QUIPU_AUTH_TOKEN_FILE'] = str(agent)  # the per-agent override
    result = _run_capture(root, home, transcript, env)
    assert result.returncode == 0
    text = transcript.read_text()
    assert SHARED_FIXTURE not in text and AGENT_FIXTURE not in text


def test_capture_without_config_env_still_masks_process_env_file(tmp_path):
    # Control: the masking under test can fail. With the key nowhere, the
    # fixture token survives, so the two tests above are not vacuous.
    root, home, agent, transcript = _fixture(tmp_path, lambda shared: {})
    result = _run_capture(root, home, transcript, _hook_env(home))
    assert SHARED_FIXTURE in transcript.read_text()
    env = _hook_env(home)
    env['QUIPU_AUTH_TOKEN_FILE'] = str(agent)
    assert _run_capture(root, home, transcript, env).returncode == 0
    assert AGENT_FIXTURE not in transcript.read_text()
    assert result.returncode == 0


def _hooks_check(root, home, json_output=True):
    import json
    env = _hook_env(home)
    env['PYTHONPATH'] = str(Path(__file__).resolve().parents[1])
    result = subprocess.run(
        [sys.executable, '-c', 'from shantytown.cli import main; raise SystemExit(main())',
         '--root', str(root), 'ops', 'hooks', 'check'] + ['--json'] * json_output,
        cwd='/', env=env, capture_output=True, text=True, timeout=60)
    return result, json.loads(result.stdout) if json_output else None


def test_capture_with_no_key_anywhere_refuses_and_hooks_check_names_it(tmp_path):
    # Decision: refuse, not guess. With no key the capture cannot know which
    # file holds a token, so every firing says so in one line; bearer-shaped
    # output is still masked by pattern, and the hooks check fails on it.
    root, home, _agent, transcript = _fixture(tmp_path, lambda shared: {})
    with transcript.open('a') as fh:
        fh.write('{"out": "Authorization: Bearer %s"}\n' % SHARED_FIXTURE)
    env = _hook_env(home)
    env['SHANTY_AGENT'] = 'fixture-agent'
    for event in ('PostToolUse', 'Stop'):
        result = _run_capture(root, home, transcript, env, event=event)
        assert result.returncode == 0
        refusals = [line for line in result.stderr.splitlines() if 'REFUSED token-file masking' in line]
        assert len(refusals) == 1, result.stderr
        assert SHARED_FIXTURE not in result.stderr + result.stdout
    assert 'Bearer ' + SHARED_FIXTURE not in transcript.read_text()
    check, doc = _hooks_check(root, home)
    assert check.returncode == 1
    assert doc['capture_refusals'] == ['fixture-agent']
    assert doc['capture_sources']['fixture-agent']['sources'] == {
        'QUIPU_AUTH_TOKEN_FILE': [], 'QUIPU_TOKEN_FILE': [], 'config': 'read',
        'files': [], 'agent_override': False}
    assert SHARED_FIXTURE not in check.stdout + check.stderr
    text, _doc = _hooks_check(root, home, json_output=False)
    assert 'TOKEN-FILE  fixture-agent: QUIPU_AUTH_TOKEN_FILE: unset; QUIPU_TOKEN_FILE: unset' in text.stdout


def test_hooks_check_reads_back_each_key_and_source_from_a_real_capture(tmp_path):
    root, home, agent, transcript = _fixture(
        tmp_path, lambda shared: {'QUIPU_AUTH_TOKEN_FILE': str(shared),
                                  'QUIPU_TOKEN_FILE': str(shared)})
    env = _hook_env(home)
    env.update(SHANTY_AGENT='fixture-agent', QUIPU_AUTH_TOKEN_FILE=str(agent))
    result = _run_capture(root, home, transcript, env)
    assert result.returncode == 0 and 'REFUSED' not in result.stderr
    check, doc = _hooks_check(root, home)
    assert doc['capture_refusals'] == []
    assert doc['capture_sources']['fixture-agent']['sources'] == {
        'QUIPU_AUTH_TOKEN_FILE': ['environment', 'config [env]'],
        'QUIPU_TOKEN_FILE': ['config [env]'], 'config': 'read',
        'files': [], 'agent_override': False}
    # Names and sources only: no path and no value reaches the report.
    assert str(agent) not in check.stdout and AGENT_FIXTURE not in check.stdout
    assert SHARED_FIXTURE not in check.stdout


def test_capture_with_unreadable_config_says_env_files_are_not_masked(tmp_path):
    root, home, _agent, transcript = _fixture(tmp_path, lambda shared: {})
    (root / 'shantytown.toml').write_text('[env\n')
    result = _run_capture(root, home, transcript, _hook_env(home), event='Stop')
    assert result.returncode == 0
    assert 'shantytown.toml unreadable' in result.stderr


# Every configured token source is masked, and each one masking cannot cover is
# reported at capture and fails `st ops hooks check`. Fixture values only.
def _refusal_lines(result):
    return [line for line in result.stderr.splitlines() if 'REFUSED token-file masking' in line]


def test_capture_masks_both_sources_at_once(tmp_path):
    # The shared file named only in [env] under one key, the agent's own file in
    # the environment under the other: neither value survives one firing.
    root, home, agent, transcript = _fixture(
        tmp_path, lambda shared: {'QUIPU_TOKEN_FILE': str(shared)})
    env = _hook_env(home)
    env.update(SHANTY_AGENT='fixture-agent', QUIPU_AUTH_TOKEN_FILE=str(agent))
    result = _run_capture(root, home, transcript, env)
    assert result.returncode == 0 and not _refusal_lines(result), result.stderr
    text = transcript.read_text()
    assert SHARED_FIXTURE not in text and AGENT_FIXTURE not in text
    check, doc = _hooks_check(root, home)
    assert check.returncode == 0, check.stdout
    assert doc['capture_refusals'] == []


def test_named_file_missing_is_reported_and_fails_hooks_check(tmp_path):
    root, home, _agent, transcript = _fixture(
        tmp_path, lambda shared: {'QUIPU_AUTH_TOKEN_FILE': str(tmp_path / 'gone-token')})
    env = _hook_env(home)
    env['SHANTY_AGENT'] = 'fixture-agent'
    result = _run_capture(root, home, transcript, env)
    assert result.returncode == 0
    lines = _refusal_lines(result)
    assert lines == ['stats capture: REFUSED token-file masking: QUIPU_AUTH_TOKEN_FILE from '
                     'config [env] names a file that is missing; the token it should hold is '
                     'NOT masked'], result.stderr
    assert str(tmp_path) not in result.stderr
    check, doc = _hooks_check(root, home)
    assert check.returncode == 1
    assert doc['capture_refusals'] == ['fixture-agent']
    text, _doc = _hooks_check(root, home, json_output=False)
    assert 'fixture-agent: QUIPU_AUTH_TOKEN_FILE from config [env] names a file that is missing' in text.stdout


@pytest.mark.skipif(os.geteuid() == 0, reason='root reads a mode-000 file')
def test_named_file_unreadable_is_reported_and_fails_hooks_check(tmp_path):
    locked = tmp_path / 'locked-token'
    locked.write_text(SHARED_FIXTURE + '\n')
    locked.chmod(0)
    try:
        root, home, _agent, transcript = _fixture(tmp_path, lambda shared: {})
        env = _hook_env(home)
        env.update(SHANTY_AGENT='fixture-agent', QUIPU_TOKEN_FILE=str(locked))
        result = _run_capture(root, home, transcript, env)
        assert result.returncode == 0
        assert [line for line in _refusal_lines(result)
                if 'QUIPU_TOKEN_FILE from environment names a file that is unreadable' in line]
        assert SHARED_FIXTURE not in result.stderr + result.stdout
        check, doc = _hooks_check(root, home)
        assert check.returncode == 1 and doc['capture_refusals'] == ['fixture-agent']
    finally:
        locked.chmod(0o600)


def _managed_path(agent):
    # The per-agent credential path the launcher sets; it need not exist here.
    return f'/run/user/{os.getuid()}/shantytown-credentials/{agent}/quipu-cli'


def test_agent_credential_without_shared_key_is_reported_and_fails_hooks_check(tmp_path):
    root, home, _agent, transcript = _fixture(tmp_path, lambda shared: {})
    env = _hook_env(home)
    env.update(SHANTY_AGENT='fixture-agent', QUIPU_AUTH_TOKEN_FILE=_managed_path('fixture-agent'))
    result = _run_capture(root, home, transcript, env)
    assert result.returncode == 0
    assert any('is this agent\'s own credential and [env] names no shared token file' in line
               for line in _refusal_lines(result)), result.stderr
    check, doc = _hooks_check(root, home)
    assert check.returncode == 1
    assert doc['capture_refusals'] == ['fixture-agent']
    assert doc['capture_sources']['fixture-agent']['sources']['agent_override'] is True
    # Control: the same credential with the shared key in [env] is not that refusal.
    (root / 'shantytown.toml').write_text(f'[env]\nQUIPU_AUTH_TOKEN_FILE = "{tmp_path / "shared-token"}"\n')
    result = _run_capture(root, home, transcript, env)
    assert not any('own credential' in line for line in _refusal_lines(result)), result.stderr
    assert SHARED_FIXTURE not in transcript.read_text()


def _corpus_sync(tmp_path, root, home):
    scrubbed = tmp_path / 'scrubbed'
    (scrubbed / 'fixture-agent').mkdir(parents=True)
    (scrubbed / 'fixture-agent' / 'session.jsonl').write_text(
        '{"type": "user", "message": {"content": "fixture dialogue"}}\n')
    dest = tmp_path / 'off-host'
    bins = tmp_path / 'bin'
    bins.mkdir(exist_ok=True)
    shim = bins / 'python3'
    shim.write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n')
    shim.chmod(0o755)
    env = _hook_env(home)
    env.update(PATH=f"{bins}:{os.environ.get('PATH', '')}", SHANTY_ROOT=str(root),
               ST_HISTORY_SCRUBBED_DIR=str(scrubbed), ST_HISTORY_CORPUS_DIR=str(tmp_path / 'corpus'),
               ST_HISTORY_CORPUS_SYNC_DEST=str(dest))
    script = Path(__file__).resolve().parents[1] / 'scripts' / 'st-history-corpus.sh'
    return subprocess.run(['bash', str(script)], env=env, capture_output=True, text=True,
                          timeout=120), dest


def test_refused_masking_never_transfers_a_copy_off_host(tmp_path):
    root, home, _agent, transcript = _fixture(tmp_path, lambda shared: {})
    env = _hook_env(home)
    env['SHANTY_AGENT'] = 'fixture-agent'
    assert _refusal_lines(_run_capture(root, home, transcript, env))
    result, dest = _corpus_sync(tmp_path, root, home)
    assert result.returncode != 0
    assert 'SKIPPED' in result.stderr and 'masking REFUSED for fixture-agent' in result.stderr
    assert not dest.exists()


@pytest.mark.skipif(shutil.which('rsync') is None, reason='the control needs rsync')
def test_masked_capture_lets_the_transfer_run(tmp_path):
    # Control for the test above: the gate opens when the capture masked.
    root, home, _agent, transcript = _fixture(
        tmp_path, lambda shared: {'QUIPU_AUTH_TOKEN_FILE': str(shared)})
    env = _hook_env(home)
    env['SHANTY_AGENT'] = 'fixture-agent'
    assert not _refusal_lines(_run_capture(root, home, transcript, env))
    result, dest = _corpus_sync(tmp_path, root, home)
    assert result.returncode == 0, result.stderr
    assert dest.is_dir()


# The gate a transfer off the host asks: it passes only on proof, it remembers
# a refusal per transcript, and only that transcript's own re-scrub (or an
# explicit, named resolution) closes it. Fixture values only.
def _gate(root, home, *extra, cmd='masking-refusals'):
    env = _hook_env(home)
    return subprocess.run(
        [sys.executable, '-m', 'shantytown.stats', cmd, '--root', str(root), *extra],
        capture_output=True, text=True, env=env,
        cwd=str(Path(__file__).resolve().parents[1]), timeout=60)


def test_gate_is_unknown_on_the_empty_table_a_plain_st_stats_leaves(tmp_path):
    root, home, _agent, _transcript = _fixture(tmp_path, lambda shared: {})
    env = _hook_env(home)
    env['PYTHONPATH'] = str(Path(__file__).resolve().parents[1])
    # A store from before the masking record: `st agent stats` opens it and its
    # schema creates both masking tables, empty. Nothing has proven masking.
    import sqlite3
    sqlite3.connect(root / 'stats.sqlite').execute(
        'CREATE TABLE events(ts REAL, agent TEXT, kind TEXT)').connection.close()
    stats_run = subprocess.run(
        [sys.executable, '-c', 'from shantytown.cli import main; raise SystemExit(main())',
         '--root', str(root), 'agent', 'stats'], cwd='/', env=env, capture_output=True, text=True,
        timeout=60)
    import sqlite3
    conn = sqlite3.connect(root / 'stats.sqlite')
    assert conn.execute('SELECT COUNT(*) FROM token_sources').fetchone() == (0,), stats_run.stderr
    conn.close()
    gate = _gate(root, home)
    assert gate.returncode == 2, gate.stdout
    assert 'masking UNKNOWN' in gate.stdout


def test_gate_is_unknown_after_a_capture_whose_source_lookup_raises(tmp_path, monkeypatch):
    from shantytown import stats
    root, home, _agent, transcript = _fixture(
        tmp_path, lambda shared: {'QUIPU_AUTH_TOKEN_FILE': str(shared)})
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('SHANTY_AGENT', 'fixture-agent')

    def boom(_root=None):
        raise RuntimeError('fixture lookup failure')
    monkeypatch.setattr(stats, 'token_file_sources', boom)
    stats.capture(root, {'hook_event_name': 'Stop', 'session_id': 's1',
                         'transcript_path': str(transcript)})
    gate = _gate(root, home)
    assert gate.returncode == 2, gate.stdout
    assert 'masking UNKNOWN for fixture-agent' in gate.stdout


def test_a_refusal_is_kept_per_transcript_until_that_transcript_is_rescrubbed(tmp_path):
    root, home, _agent, first = _fixture(tmp_path, lambda shared: {})
    env = _hook_env(home)
    env['SHANTY_AGENT'] = 'fixture-agent'
    assert _refusal_lines(_run_capture(root, home, first, env))
    assert SHARED_FIXTURE in first.read_text()
    # The key is set; a second session captures cleanly.
    (root / 'shantytown.toml').write_text(
        f'[env]\nQUIPU_AUTH_TOKEN_FILE = "{tmp_path / "shared-token"}"\n')
    second = tmp_path / 'session-two.jsonl'
    second.write_text('{"out": "clean"}\n')
    for event in ('PostToolUse', 'Stop'):
        assert not _refusal_lines(_run_capture(root, home, second, env, event=event))
    gate = _gate(root, home)
    assert gate.returncode == 1, gate.stdout
    assert 'masking REFUSED for fixture-agent' in gate.stdout
    check, doc = _hooks_check(root, home)
    assert check.returncode == 1 and doc['capture_refusals'] == ['fixture-agent']
    # A tail scrub of session one is not proof of the whole file either.
    _run_capture(root, home, first, env)
    assert _gate(root, home).returncode == 1
    # Session one's own full scrub, masking covered, closes it.
    assert _run_capture(root, home, first, env, event='Stop').returncode == 0
    assert SHARED_FIXTURE not in first.read_text()
    gate = _gate(root, home)
    assert gate.returncode == 0, gate.stdout
    check, doc = _hooks_check(root, home)
    assert doc['capture_refusals'] == []


def test_masking_resolve_closes_only_the_named_transcript(tmp_path):
    root, home, _agent, first = _fixture(tmp_path, lambda shared: {})
    env = _hook_env(home)
    env['SHANTY_AGENT'] = 'departed-agent'
    gone = tmp_path / 'gone.jsonl'
    gone.write_text('{"out": "x"}\n')
    for transcript in (first, gone):
        assert _refusal_lines(_run_capture(root, home, transcript, env))
    gone.unlink()
    listing = _gate(root, home, '--list', cmd='masking-resolve')
    assert listing.returncode == 0 and str(first) in listing.stdout and str(gone) in listing.stdout
    # Still on disk and masking still not covered here: refused, stays open.
    still = _gate(root, home, '--transcript', str(first), cmd='masking-resolve')
    assert still.returncode == 1 and 'NOT resolved' in still.stdout
    # Gone from disk: recorded as gone; the other transcript stays open.
    done = _gate(root, home, '--transcript', str(gone), cmd='masking-resolve')
    assert done.returncode == 0 and 'gone' in done.stdout
    assert _gate(root, home).returncode == 1
    # With the key set, the named transcript is scrubbed again and closed.
    (root / 'shantytown.toml').write_text(
        f'[env]\nQUIPU_AUTH_TOKEN_FILE = "{tmp_path / "shared-token"}"\n')
    done = _gate(root, home, '--transcript', str(first), cmd='masking-resolve')
    assert done.returncode == 0 and 'rescrubbed' in done.stdout, done.stdout
    assert SHARED_FIXTURE not in first.read_text()
    assert _gate(root, home).returncode == 0
    check, doc = _hooks_check(root, home)
    assert check.returncode == 0 and doc['capture_refusals'] == []
    # Nothing open: naming it again changes nothing and says so.
    again = _gate(root, home, '--transcript', str(first), cmd='masking-resolve')
    assert again.returncode == 1 and 'no open refusal' in again.stdout
