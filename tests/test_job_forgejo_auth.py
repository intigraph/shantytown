"""Job credentials must not cross launch, forge or persistence boundaries."""
from forge_fixtures import GITHUB
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from shantytown import account_auth, config, forgejo_auth, job_forgejo_auth as auth
from shantytown.pr_preflight import ForgejoAPI, Refused
from shantytown.protocols import Agent

LINUX_ONLY = pytest.mark.linux_only('setpriv UID isolation')

SENTINEL = 'synthetic-job-token-never-persist'


def setup(root, ref='secret:EXAMPLE_TOKEN'):
    root.joinpath('shantytown.toml').write_text(
        '[env]\nSHANTY_SECRET_COMMAND = \"example-secret read {reference}\"\n[ephemeral]\n' + (f'forge_token_ref = "{ref}"\n' if ref else ''))
    return dict(name='eph-task-123abc', repo='example/project', workspace=str(root))


def resolver(host='forge.example', fail=False):
    def run(argv, **kwargs):
        if argv[0] == 'git':
            return SimpleNamespace(returncode=0, stdout=f'git@{host}:example/project.git')
        assert argv == ['example-secret', 'read', 'EXAMPLE_TOKEN']
        return SimpleNamespace(returncode=1 if fail else 0, stdout=SENTINEL + '\n', stderr=SENTINEL)
    return run


@pytest.mark.parametrize('ref', ['literal-token', '', 'secret:', 'env:bad name', 'file:relative', 'env:X\n'])
def test_configuration_rejects_values(tmp_path, ref):
    with pytest.raises(config.ConfigError, match='reference, never a value'):
        config._ephemeral(tmp_path, {'forge_token_ref': ref})


@pytest.mark.parametrize('ref', ['secret:EXAMPLE_TOKEN', 'env:EXAMPLE_TOKEN', 'file:/example/token'])
def test_configuration_accepts_references(tmp_path, ref):
    assert config._ephemeral(tmp_path, {'forge_token_ref': ref}).forge_token_ref == ref


def test_no_job_reference_requires_delivered_host_file(tmp_path, monkeypatch):
    rec = setup(tmp_path, None)
    env = auth.environment(tmp_path, rec, environ={}, run=lambda *a, **k: pytest.fail('resolver called'))
    monkeypatch.setenv('HOME', str(tmp_path))
    with pytest.raises(forgejo_auth.CredentialError, match='SHANTY_FORGE_TOKEN'):
        forgejo_auth.token(env)


def test_concurrent_jobs_and_capture_boundaries(tmp_path, monkeypatch):
    rec = setup(tmp_path)
    monkeypatch.setenv('SHANTY_FORGE_URL', 'https://forge.example')
    captured = []
    original = dict(os.environ)
    def launch(host):
        env = auth.environment(tmp_path, rec, environ=original, run=resolver(host))
        card = Agent(name=rec['name'], workspace=rec['workspace'])
        command = auth.wrap(card, '/usr/bin/example-harness', tmp_path)
        # Persistence/capture surfaces see only the card, record and launch line.
        captured.extend([json.dumps(rec), json.dumps(card.__dict__), command])
        return env
    with ThreadPoolExecutor() as pool:
        first, second = list(pool.map(launch, ['forge.example', 'github.com']))
    assert first['SHANTY_FORGE_TOKEN'] == SENTINEL
    assert 'SHANTY_FORGE_TOKEN' not in second
    assert dict(os.environ) == original
    assert all(SENTINEL not in text for text in captured)
    assert all(SENTINEL not in p.read_text() for p in tmp_path.rglob('*') if p.is_file())
    assert auth.wrap(Agent(name='worker'), 'launch', tmp_path) == 'launch'


def test_resolution_failure_only_refuses_api(tmp_path, monkeypatch):
    rec = setup(tmp_path)
    monkeypatch.setenv('SHANTY_FORGE_URL', 'https://forge.example')
    env = auth.environment(tmp_path, rec, environ={}, run=resolver(fail=True))
    assert env == {'SHANTY_FORGE_AUTH_ERROR': '1'}
    monkeypatch.setenv('SHANTY_FORGE_AUTH_ERROR', '1')
    with pytest.raises(Refused, match='forge_token_ref resolution failed') as error:
        ForgejoAPI('forge.example')('repos/example/project')
    assert SENTINEL not in str(error.value)


def test_get_and_post_use_resolved_token(tmp_path, monkeypatch):
    rec = setup(tmp_path)
    monkeypatch.setenv('SHANTY_FORGE_URL', 'https://forge.example')
    env = auth.environment(tmp_path, rec, environ={}, run=resolver())
    monkeypatch.setenv('SHANTY_FORGE_TOKEN', env['SHANTY_FORGE_TOKEN'])
    requests = []
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self): return b'{}'
    def open_request(request, **kwargs):
        requests.append(request)
        return Response()
    monkeypatch.setattr('urllib.request.build_opener', lambda *a: SimpleNamespace(open=open_request))
    api = ForgejoAPI('forge.example')
    api('repos/example/project')
    api('repos/example/project/pulls', {'title': 'Example'})
    assert [r.method for r in requests] == ['GET', 'POST']
    assert all(r.get_header('Authorization') == 'token ' + SENTINEL for r in requests)


def test_file_fallback_and_precedence(tmp_path):
    path = tmp_path / 'token'
    path.write_text(SENTINEL + '\n')
    path.chmod(0o600)
    assert forgejo_auth.token({'SHANTY_FORGE_TOKEN_FILE': str(path)}) == SENTINEL
    path.unlink()
    assert forgejo_auth.token({'SHANTY_FORGE_TOKEN': 'value', 'SHANTY_FORGE_TOKEN_FILE': str(path)}) == 'value'
    with pytest.raises(forgejo_auth.CredentialError, match='SHANTY_FORGE_TOKEN_FILE') as error:
        forgejo_auth.token({'SHANTY_FORGE_TOKEN_FILE': str(path)})
    assert SENTINEL not in str(error.value)


def test_file_requires_private_regular_file(tmp_path):
    path = tmp_path / 'token'
    path.write_text(SENTINEL)
    path.chmod(0o644)
    with pytest.raises(forgejo_auth.CredentialError):
        forgejo_auth.token({'SHANTY_FORGE_TOKEN_FILE': str(path)})


def test_reference_resolver_keeps_diagnostics_private():
    with pytest.raises(ValueError) as error:
        account_auth.resolve_reference('secret:EXAMPLE_TOKEN', run=resolver(fail=True), environ={'SHANTY_SECRET_COMMAND': 'example-secret read {reference}'})
    assert SENTINEL not in str(error.value)


def test_wrapper_executes_with_environment_only(tmp_path, monkeypatch):
    from shantytown import ephemeral
    rec = setup(tmp_path)
    monkeypatch.setenv('SHANTY_FORGE_URL', 'https://forge.example')
    monkeypatch.setattr(ephemeral, 'read', lambda *a: rec)
    monkeypatch.setattr(auth, 'environment', lambda *a: {'SHANTY_FORGE_TOKEN': SENTINEL})
    executions = []
    monkeypatch.setattr(auth.os, 'execve', lambda *args: executions.append(args))
    auth.main(['--root', str(tmp_path), '--name', rec['name'], '--command', 'example-harness'])
    path, argv, env = executions[0]
    assert SENTINEL not in json.dumps(argv)
    assert env['SHANTY_FORGE_TOKEN'] == SENTINEL
    assert path == '/bin/sh'


def test_protected_resolution_uses_controller_identity(monkeypatch):
    import pwd
    monkeypatch.setattr(pwd, 'getpwuid', lambda uid: SimpleNamespace(pw_uid=uid, pw_gid=20001, pw_dir='/example/home'))
    def run(argv, **kw):
        assert kw['user'] == 20000 and kw['group'] == 20001 and kw['extra_groups'] == []
        assert SENTINEL not in json.dumps(argv)
        assert SENTINEL not in json.dumps(kw)
        return SimpleNamespace(returncode=0, stdout=json.dumps({'SHANTY_FORGE_TOKEN': SENTINEL}))
    monkeypatch.setattr(auth.subprocess, 'run', run)
    spec = dict(controller_uid=20000, controller_root='/example/store', workspace='/example/work', request={'repo': 'example/project'})
    assert auth.protected_environment(spec) == {'SHANTY_FORGE_TOKEN': SENTINEL}


def test_codex_jobs_disable_environment_snapshots(tmp_path):
    from shantytown.ephemeral import codex_daemon_sandbox_args
    args = codex_daemon_sandbox_args('eph-task-123abc', tmp_path)
    assert 'features.shell_snapshot=false' in args
    assert 'features.shell_snapshot_v2=false' in args
    assert codex_daemon_sandbox_args('worker', tmp_path) == []


@pytest.mark.parametrize('state', ['missing', 'unreadable', 'mismatch', 'malformed', 'config', 'github', 'no-reference', 'interpreter', 'import'])
def test_real_shell_wrapper_always_launches(tmp_path, monkeypatch, state):
    import shlex
    import subprocess
    import sys
    rec = setup(tmp_path, None if state == 'no-reference' else 'env:EXAMPLE_TOKEN')
    ledger = tmp_path / 'ephemeral'
    ledger.mkdir()
    record = ledger / (rec['name'] + '.json')
    if state != 'missing':
        stored = dict(rec, name='eph-task-ffffff') if state == 'mismatch' else rec
        record.write_text('[]' if state == 'malformed' else json.dumps(stored))
    if state == 'unreadable':
        # A directory deterministically fails read_text even when tests run as root.
        record.unlink()
        record.mkdir()
    if state == GITHUB:
        subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)
        subprocess.run(['git', '-C', str(tmp_path), 'remote', 'add', 'origin',
                        'https://github.com/example/project.git'], check=True)
    if state == 'interpreter':
        monkeypatch.setattr(sys, 'executable', str(tmp_path / 'missing-python'))
    if state == 'import':
        monkeypatch.setattr(sys, 'executable', '/bin/false')
    marker = tmp_path / 'marker.json'
    inner = shlex.join(['/usr/bin/env', 'python3', '-c',
        'import json, os, pathlib, sys; pathlib.Path(sys.argv[1]).write_text(json.dumps('
        '{k: v for k, v in os.environ.items() if k.startswith("SHANTY_FORGE")})); sys.exit(7)',
        str(marker)])
    card = Agent(name=rec['name'], workspace=rec['workspace'])
    # Match runtime composition, with no isolation policy for this fixture identity.
    from shantytown.isolated_launch import wrap as isolate
    from shantytown import actor_identity
    monkeypatch.setattr(actor_identity, '_policy', lambda *a, **k: None)
    command = isolate(card, auth.wrap(card, account_auth.wrap(card, inner, tmp_path), tmp_path))
    if state == 'config':
        (tmp_path / 'shantytown.toml').write_text('[ephemeral\n')
    env = dict(os.environ, SHANTY_FORGE_TOKEN=SENTINEL,
               SHANTY_FORGE_TOKEN_FILE='/example/inherited-token',
               SHANTY_FORGEJO_TOKEN=SENTINEL, SHANTY_FORGEJO_TOKEN_FILE='/example/legacy',
               SHANTY_FORGEJO_AUTH_ERROR='inherited')
    result = subprocess.run(['/bin/sh', '-c', command], env=env, capture_output=True, text=True)
    assert marker.exists(), result.stderr
    assert result.returncode == 7
    captured = json.loads(marker.read_text())
    assert 'SHANTY_FORGE_TOKEN' not in captured
    assert 'SHANTY_FORGE_TOKEN_FILE' not in captured
    assert not any(k.startswith('SHANTY_FORGEJO_') for k in captured)
    if state not in ('github', 'no-reference'):
        assert captured['SHANTY_FORGE_AUTH_ERROR'] == '1'
    else:
        assert 'SHANTY_FORGE_AUTH_ERROR' not in captured
    assert SENTINEL not in result.stdout + result.stderr + command


@pytest.mark.parametrize('repo,host,projected', [
    ('example/project', 'forge.example', True),
    ('example/other', 'forge.example', False),
    ('example/project', 'github.com', False),
])
def test_shell_wrapper_projects_only_matching_forge(tmp_path, repo, host, projected):
    import shlex
    import subprocess
    import sys

    rec = setup(tmp_path, 'env:EXAMPLE_TOKEN')
    rec['repo'] = repo
    ledger = tmp_path / 'ephemeral'
    ledger.mkdir()
    (ledger / (rec['name'] + '.json')).write_text(json.dumps(rec))
    subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)
    subprocess.run(['git', '-C', str(tmp_path), 'remote', 'add', 'origin',
                    f'https://{host}/example/project.git'], check=True)
    # Shell metacharacters must remain data, including through command substitution.
    token = "' $(exit 99); *"
    inner = shlex.join([sys.executable, '-c',
        'import os; assert os.environ.get("SHANTY_FORGE_TOKEN", "") == '
        '(os.environ["EXAMPLE_TOKEN"] if ' + repr(projected) + ' else ""); '
        'assert "SHANTY_FORGE_AUTH_ERROR" not in os.environ; '
        'assert "SHANTY_FORGE_TOKEN_FILE" not in os.environ'])
    command = auth.wrap(Agent(name=rec['name']), inner, tmp_path)
    result = subprocess.run(['/bin/sh', '-c', command], capture_output=True, text=True,
        env=dict(os.environ, EXAMPLE_TOKEN=token, SHANTY_FORGE_URL='https://forge.example',  # gitleaks:allow
                 SHANTY_FORGE_TOKEN='inherited', SHANTY_FORGE_TOKEN_FILE='/example/token'))
    assert result.returncode == 0, result.stderr
    assert token not in command + result.stdout + result.stderr


@pytest.mark.parametrize('account', [False, True])
@pytest.mark.parametrize('helper', ['missing', 'interpreter', 'import'])
def test_tmux_wrapper_foregrounds_agent(tmp_path, monkeypatch, account, helper):
    import shlex
    import shutil
    import subprocess
    import sys
    import tempfile
    import time

    if not shutil.which('tmux') or not shutil.which('bash'):
        pytest.skip('tmux and bash are required for foreground-process evidence')
    setup(tmp_path)
    if account:
        with (tmp_path / 'shantytown.toml').open('a') as stream:
            stream.write('''
[accounts.team]
harness = "codex"
model = "model-codex"
credential_ref = "env:TEST_ACCOUNT_AUTH"
default = true
[accounts.team.governor]
source = "stub"
stub_pct = 20
max_agents = 2
[[accounts.team.governor.tier]]
at = 95
action = "drain"
''')
    marker = tmp_path / 'ready'
    # The pane reports the executed file; a venv's `python` is a link to it.
    program = {Path(sys.executable).name, Path(os.path.realpath(sys.executable)).name}
    launch = shlex.join([sys.executable, '-c',
        'import pathlib, sys, time; pathlib.Path(sys.argv[1]).touch(); time.sleep(30)',
        str(marker)])
    card = Agent(name='eph-task-123abc', harness='codex')
    prepared = tmp_path / 'prepared'
    # Only native account preparation is doubled; exercise the real compound
    # wrapper without projecting credentials onto the test runner's filesystem.
    prepare = tmp_path / 'prepare'
    prepare.write_text('#!/bin/sh\n[ "$2" = shantytown.account_auth ] || exit 9\n'
                       + 'touch ' + shlex.quote(str(prepared)) + '\n')
    prepare.chmod(0o700)
    with monkeypatch.context() as context:
        context.setattr(sys, 'executable', str(prepare))
        launch = account_auth.wrap(card, launch, tmp_path)
    # Change only the optional forge helper, after constructing account preparation.
    if helper != 'missing':
        monkeypatch.setattr(sys, 'executable',
                            str(tmp_path / 'missing-python') if helper == 'interpreter' else '/bin/false')
    command = auth.wrap(card, launch, tmp_path)
    launch_file = tmp_path / 'launch.sh'
    launch_file.write_text(command)
    # pytest paths can exceed the platform's Unix socket path length limit.
    socket_dir = tempfile.TemporaryDirectory(prefix='st-tmux-', dir='/tmp')
    base = ['tmux', '-S', socket_dir.name + '/sock', '-f', '/dev/null']

    def tmux(*args, **kwargs):
        return subprocess.run(base + list(args), capture_output=True, text=True,
                              timeout=10, **kwargs)

    try:
        # Bash can flush queued keystrokes while initializing the terminal.
        command = shlex.join(['bash', '--noprofile', '--norc', '-ic',
                              'source ' + shlex.quote(str(launch_file))])
        tmux('new-session', '-d', '-s', 'fixture', command, check=True)
        deadline = time.monotonic() + 10
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.exists(), tmux('capture-pane', '-p', '-t', 'fixture').stdout
        assert prepared.exists() == account
        current = tmux('display-message', '-p', '-t', 'fixture', '#{pane_current_command}', check=True)
        assert current.stdout.strip() in program, current.stdout
    finally:
        tmux('kill-server')
        socket_dir.cleanup()


@pytest.mark.parametrize('host,repo,projected', [
    ('forge.example', 'example/project', True),
    ('github.com', 'example/project', False),
    ('forge.example', 'example/other', False),
])
@LINUX_ONLY
@pytest.mark.parametrize('program', ['claude', 'codex'])
def test_runtime_resolves_before_isolation(tmp_path, monkeypatch, host, repo, projected, program):
    import shlex
    import subprocess
    import sys
    from shantytown import actor_identity, isolated_launch, job_launch, ephemeral
    from shantytown import memory_lifecycle, job_tools
    from shantytown.runtime import ClaudeRuntime
    from shantytown.tmux import NullPanes

    root = tmp_path / 'controller'
    root.mkdir()
    rec = setup(root, 'env:EXAMPLE_TOKEN')
    rec.update(repo=repo, workspace=str(tmp_path))
    subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)
    subprocess.run(['git', '-C', str(tmp_path), 'remote', 'add', 'origin',
                    f'https://{host}/example/project.git'], check=True)
    monkeypatch.setenv('EXAMPLE_TOKEN', SENTINEL)
    monkeypatch.setenv('SHANTY_FORGE_URL', 'https://forge.example')
    monkeypatch.setenv('SHANTY_FORGEJO_TOKEN', 'inherited')
    monkeypatch.setattr(ephemeral, 'read', lambda *a: rec)
    monkeypatch.setattr(job_launch, 'for_card', lambda *a: None)
    monkeypatch.setattr(account_auth, 'settings_path', lambda *a, prepare=False: '/example/settings')
    monkeypatch.setattr(memory_lifecycle, 'prepare_launch', lambda *a: a[-1])
    monkeypatch.setattr(job_tools, 'prepare_settings', lambda *a: a[-1])
    monkeypatch.setattr(account_auth, 'wrap', lambda card, launch, root: launch)
    inner = shlex.join([sys.executable, '-c',
        'import os, pathlib, hashlib; '
        'assert not pathlib.Path(' + repr(str(root)) + ').exists(); '
        'assert hashlib.sha256(os.environ.get("SHANTY_FORGE_TOKEN", "").encode()).hexdigest() == ' +
        repr(__import__('hashlib').sha256((SENTINEL if projected else '').encode()).hexdigest()) + '; '
        'assert "SHANTY_FORGEJO_TOKEN" not in os.environ; '
        'assert "EXAMPLE_TOKEN" not in os.environ'])
    from shantytown import harness
    selected = harness.ClaudeHarness if program == 'claude' else harness.CodexHarness
    monkeypatch.setattr(selected, 'launch', lambda *a, **k: inner)
    monkeypatch.setattr(selected, 'carries_settings', lambda *a: True)
    card = Agent(name=rec['name'], workspace=str(tmp_path), harness=program)
    command = ClaudeRuntime(NullPanes(), lambda card: '/example/settings', root=root).compose(card)
    assert SENTINEL not in command
    row = dict(uid=51001, home='/var/lib/shantytown/agents/crew-fixture', principal=card.name)
    monkeypatch.setattr(actor_identity, '_policy', lambda *a, **k: row)
    monkeypatch.setattr(actor_identity, 'config_environment', lambda *a: {})
    monkeypatch.setattr(isolated_launch.os, 'geteuid', lambda: 0)
    def fake_isolation(argv, **kwargs):
        assert kwargs['reset_environment'] is False
        # Simulate the actual isolation profile denying the controller store.
        root.rename(tmp_path / 'unreadable')
        return argv
    monkeypatch.setattr(isolated_launch, 'isolated_invocation', fake_isolation)
    def execute(path, argv, env):
        assert SENTINEL not in json.dumps(argv)
        result = subprocess.run(argv, env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        assert SENTINEL not in result.stdout + result.stderr
    monkeypatch.setattr(auth.os, 'execve', execute)
    auth.main(shlex.split(command)[3:])


def test_resolving_inside_isolation_cannot_read_controller_record(tmp_path):
    import shlex
    import subprocess
    import sys
    root = tmp_path / 'controller'
    root.mkdir()
    rec = setup(root, 'env:EXAMPLE_TOKEN')
    ledger = root / 'ephemeral'
    ledger.mkdir()
    (ledger / (rec['name'] + '.json')).write_text(json.dumps(rec))
    # The former runtime order started this resolver only after access was lost.
    inner = shlex.join([sys.executable, '-c',
        'import os; assert os.environ.get("SHANTY_FORGE_AUTH_ERROR") == "1"; '
        'assert "SHANTY_FORGE_TOKEN" not in os.environ'])
    command = auth.wrap(Agent(name=rec['name']), inner, root)
    root.rename(tmp_path / 'unreadable')
    result = subprocess.run(['/bin/sh', '-c', command], capture_output=True, text=True,
                            env=dict(os.environ, EXAMPLE_TOKEN=SENTINEL))
    assert result.returncode == 0, result.stderr
    assert SENTINEL not in command + result.stdout + result.stderr


def test_non_ephemeral_isolation_preserves_configuration_root(tmp_path, monkeypatch):
    from shantytown import isolated_launch

    seen = []
    def wrap(card, launch, root):
        seen.append(root)
        return launch
    monkeypatch.setattr(isolated_launch, 'wrap', wrap)
    assert auth.wrap(Agent(name='worker'), 'true', tmp_path, isolate=True) == 'true'
    assert seen == [tmp_path]


@pytest.mark.parametrize('program', ['claude', 'codex'])
@pytest.mark.parametrize('mode', ['plain', 'account', 'forge', 'isolated', 'policy'])
def test_real_launch_chain_foregrounds_agent(tmp_path, monkeypatch, program, mode):
    """A live harness hidden behind sh must fail the same check as startup delivery."""
    import shlex
    import shutil
    import subprocess
    import sys
    import tempfile
    import time
    from shantytown import harness

    if not shutil.which('tmux') or not shutil.which('bash'):
        pytest.skip('tmux and bash are required for foreground-process evidence')
    setup(tmp_path, None)
    if mode in ('account', 'isolated', 'policy'):
        with (tmp_path / 'shantytown.toml').open('a') as stream:
            stream.write('\n[accounts.team]\nharness = "' + program + '"\n'
                         'model = "model-claude"\ncredential_ref = "env:TEST_ACCOUNT_AUTH"\ndefault = true\n'
                         '[accounts.team.governor]\nsource = "stub"\nstub_pct = 20\nmax_agents = 2\n'
                         '[[accounts.team.governor.tier]]\nat = 95\naction = "drain"\n')
    card = Agent(name='eph-task-123abc', harness=program, workspace=str(tmp_path))
    marker = tmp_path / 'ready'
    # A native executable has its own comm, unlike a shebang script. Keep the
    # harness's real setup/cd/env/exec syntax and substitute only the agent CLI.
    stub = tmp_path / 'stubagent'
    if sys.platform == 'darwin':
        # A macOS interpreter loads libpython from @executable_path/../lib, so a
        # bare copy cannot start; give the copy that layout beside it.
        stub = tmp_path / 'bin' / 'stubagent'
        stub.parent.mkdir()
        (tmp_path / 'lib').symlink_to(Path(sys.base_prefix) / 'lib', target_is_directory=True)
    shutil.copyfile(sys.executable, stub)
    stub.chmod(0o700)
    launch = harness.get(program).launch(card, str(tmp_path / 'settings.json'), root=tmp_path)
    prefix, separator, _ = launch.partition(' ' + program + ' ')
    assert separator, launch
    launch = prefix + ' ' + shlex.join(['PYTHONHOME=' + sys.base_prefix, str(stub), '-c',
        'import pathlib, time; pathlib.Path(' + repr(str(marker)) + ').touch(); time.sleep(30)'])
    if mode != 'plain':
        # Native credential preparation is unrelated to process ownership. The
        # compound account wrapper itself and both forge entrypoints stay real.
        prepare = tmp_path / 'prepare'
        prepare.write_text('#!/bin/sh\nexit 0\n')
        prepare.chmod(0o700)
        with monkeypatch.context() as context:
            context.setattr(sys, 'executable', str(prepare))
            launch = account_auth.wrap(card, launch, tmp_path)
    if mode in ('forge', 'isolated', 'policy'):
        launch = auth.wrap(card, launch, tmp_path, isolate=mode != 'forge')
    if mode in ('isolated', 'policy'):
        # Supply only the policy lookup in the child interpreter. Execute the
        # real CLI, resolver, environment restriction and execve in the pane;
        # the policy case represents introduction under the already-bound UID.
        row = (dict(uid=os.geteuid(), home=str(tmp_path), principal=card.name)
               if mode == 'policy' else None)
        bootstrap = tmp_path / 'introduce.py'
        bootstrap.write_text('import runpy\nfrom shantytown import actor_identity\n'
            + 'actor_identity._policy = lambda *a, **k: ' + repr(row) + '\n'
            + 'runpy.run_module("shantytown.job_forgejo_auth", run_name="__main__")\n')
        launch = launch.replace('-m shantytown.job_forgejo_auth', shlex.quote(str(bootstrap)), 1)
    launch_file = tmp_path / 'launch.sh'
    launch_file.write_text(launch)
    with tempfile.TemporaryDirectory(prefix='st-tmux-', dir='/tmp') as socket_dir:
        base = ['tmux', '-S', socket_dir + '/sock', '-f', '/dev/null']
        def tmux(*args, **kwargs):
            return subprocess.run(base + list(args), capture_output=True, text=True,
                                  timeout=10, **kwargs)
        try:
            # Bash can flush queued keystrokes while initializing the terminal.
            command = shlex.join(['bash', '--noprofile', '--norc', '-ic',
                                  'source ' + shlex.quote(str(launch_file))])
            tmux('new-session', '-d', '-s', 'fixture', command, check=True)
            deadline = time.monotonic() + 10
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert marker.exists(), tmux('capture-pane', '-p', '-t', 'fixture').stdout
            current = tmux('display-message', '-p', '-t', 'fixture', '#{pane_current_command}', check=True)
            assert current.stdout.strip() == 'stubagent', current.stdout
            tmux('send-keys', '-t', 'fixture', 'C-c', check=True)
            # Delivery must still distinguish a terminated agent from a live one.
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                current = tmux('display-message', '-p', '-t', 'fixture', '#{pane_current_command}')
                if current.stdout.strip() != 'stubagent':
                    break
                time.sleep(0.05)
            assert current.stdout.strip() != 'stubagent'
        finally:
            tmux('kill-server')
