"""Generic delivery uses declared names without service knowledge."""
import json
import os
import shlex
from pathlib import Path
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest

from shantytown import config, credentials
from shantytown.protocols import Agent


def test_launch_ignores_package_in_target_checkout(tmp_path):
    root = tmp_path / 'state'
    root.mkdir()
    declare(root)
    workspace = tmp_path / 'checkout'
    package = workspace / 'shantytown'
    package.mkdir(parents=True)
    (package / '__init__.py').write_text('raise RuntimeError("checkout imported")\n')
    argv = shlex.split(credentials.wrap(Agent(name='example-test-worker'), 'true', root))
    env = {k: v for k, v in os.environ.items()
           if k not in ('PYTHONPATH', 'PYTHONSAFEPATH')}
    env['EXAMPLE_SOURCE'] = 'synthetic-child-value'
    broken = subprocess.run([arg for arg in argv if arg != '-P'], cwd=workspace,
                            env=env, capture_output=True, text=True)
    assert broken.returncode != 0
    assert 'checkout imported' in broken.stderr
    fixed = subprocess.run(argv, cwd=workspace, env=env, capture_output=True, text=True)
    assert fixed.returncode == 0, fixed.stderr


def declare(root, *, source='env:EXAMPLE_SOURCE', deliver='env', targets='["crew", "jobs"]'):
    root.joinpath('shantytown.toml').write_text(
        '[[credentials]]\nname="EXAMPLE_CREDENTIAL"\n'
        f'source={json.dumps(source)}\ndeliver="{deliver}"\nto={targets}\n')


@pytest.mark.parametrize('target', ['crew', 'jobs'])
@pytest.mark.parametrize('kind', ['file', 'env', 'command'])
@pytest.mark.parametrize('delivery', ['env', 'file'])
def test_source_and_delivery_matrix(tmp_path, target, kind, delivery):
    source = tmp_path / 'source'
    source.write_text('synthetic-payload\n')
    refs = {'file': 'file:' + str(source), 'env': 'env:EXAMPLE_SOURCE',
            'command': 'command:example-resolver read'}
    declare(tmp_path, source=refs[kind], deliver=delivery)
    def run(argv, **kwargs):
        assert argv == ['example-resolver', 'read']
        assert kwargs['timeout'] == 15
        return SimpleNamespace(returncode=0, stdout='synthetic-payload\n')
    payloads = credentials.resolve(tmp_path, target,
        environ={'EXAMPLE_SOURCE': 'synthetic-payload\n'}, run=run)
    values = credentials.materialize(payloads, tmp_path)
    value = values['EXAMPLE_CREDENTIAL']
    if delivery == 'file':
        path = Path(value)
        assert path.read_text() == 'synthetic-payload\n'
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    else:
        assert value == 'synthetic-payload\n'
    assert 'synthetic-payload' not in repr(config.load(tmp_path))
    command = credentials.wrap(Agent(name='worker'), 'example-harness', tmp_path)
    assert 'synthetic-payload' not in command


def test_target_scope_and_absent_source(tmp_path):
    declare(tmp_path, targets='["jobs"]')
    assert credentials.resolve(tmp_path, 'crew', environ={}) == {}
    with pytest.raises(credentials.DeliveryError, match='EXAMPLE_CREDENTIAL'):
        credentials.resolve(tmp_path, 'jobs', environ={})


@pytest.mark.parametrize('row', [None, {}, {'name': 'X'},
    {'name': 'bad name', 'source': 'env:X', 'deliver': 'env', 'to': ['crew']},
    {'name': 'X', 'source': 'file:relative', 'deliver': 'file', 'to': ['jobs']},
    {'name': 'X', 'source': 'command:', 'deliver': 'env', 'to': ['crew']},
    {'name': 'X', 'source': 'env:X', 'deliver': 'public', 'to': ['crew']},
    {'name': 'X', 'source': 'env:X', 'deliver': 'env', 'to': ['unknown']}])
def test_invalid_declarations(row):
    with pytest.raises(ValueError):
        credentials.validate([row])


def test_duplicates_and_symlink_source(tmp_path):
    row = dict(name='X', source='env:X', deliver='env', to=['crew'])
    with pytest.raises(ValueError):
        credentials.validate([row, row])
    source = tmp_path / 'source'
    source.write_text('synthetic')
    link = tmp_path / 'link'
    link.symlink_to(source)
    declare(tmp_path, source='file:' + str(link))
    with pytest.raises(credentials.DeliveryError):
        credentials.resolve(tmp_path, 'crew')


def test_resolver_failure_does_not_echo_output(tmp_path):
    declare(tmp_path, source='command:example-resolver')
    with pytest.raises(credentials.DeliveryError) as error:
        credentials.resolve(tmp_path, 'crew', run=lambda *a, **k:
            SimpleNamespace(returncode=1, stdout='synthetic-secret', stderr='synthetic-secret'))
    assert 'synthetic-secret' not in str(error.value)


def test_crew_launch_delivers_only_through_process_environment(tmp_path):
    declare(tmp_path)
    output = tmp_path / 'observed.json'
    # A real child executes the wrapper and a harness substitute; no production identity.
    command = f'{sys.executable} -c ' + __import__('shlex').quote(
        f'import os,json;open({str(output)!r},"w").write(json.dumps(os.environ.get("EXAMPLE_CREDENTIAL")))')
    result = subprocess.run([sys.executable, '-m', 'shantytown.credentials',
        '--root', str(tmp_path), '--name', 'example-test-worker', '--command', command],
        env={**os.environ, 'EXAMPLE_SOURCE': 'synthetic-child-value'},
        capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(output.read_text()) == 'synthetic-child-value'
    assert 'synthetic-child-value' not in result.stdout + result.stderr


def test_private_file_delivery_drops_identity_before_writing(tmp_path, monkeypatch):
    payloads = {'EXAMPLE': {'deliver': 'file', 'value': 'synthetic-private'}}
    monkeypatch.setattr(credentials.os, 'geteuid', lambda: 0)
    def run(argv, **kwargs):
        assert 'synthetic-private' not in ' '.join(argv)
        assert kwargs['user'] == kwargs['group'] == 51001
        assert kwargs['extra_groups'] == []
        assert json.loads(kwargs['input']) == payloads
        return SimpleNamespace(returncode=0, stdout='{"EXAMPLE":"/private/delivered"}')
    monkeypatch.setattr(credentials.subprocess, 'run', run)
    assert credentials.materialize(payloads, '/private/home', uid=51001) == {
        'EXAMPLE': '/private/delivered'}
    assert not (tmp_path / '.shantytown-credentials').exists()


def test_job_controller_resolution_does_not_borrow_privileged_environment(monkeypatch):
    import pwd
    monkeypatch.setattr(credentials.os, 'getuid', lambda: 0)
    monkeypatch.setattr(pwd, 'getpwuid', lambda uid:
        SimpleNamespace(pw_uid=1001, pw_gid=1001, pw_dir='/controller'))
    monkeypatch.setenv('EXAMPLE_SOURCE', 'synthetic-root-secret')
    def run(argv, **kwargs):
        assert kwargs['user'] == 1001
        assert 'EXAMPLE_SOURCE' not in kwargs['env']
        assert 'synthetic-root-secret' not in ' '.join(argv)
        return SimpleNamespace(returncode=0, stdout='{}')
    monkeypatch.setattr(credentials.subprocess, 'run', run)
    assert credentials.protected_payloads({'controller_uid':1001, 'controller_root':'/store'}) == {}


@pytest.mark.parametrize('remote', [False, True])
def test_codex_disables_snapshot_capture_for_declared_delivery(tmp_path, remote):
    from shantytown.harness import CodexHarness
    CODEX = CodexHarness()
    declare(tmp_path)
    if remote:
        with (tmp_path / 'shantytown.toml').open('a') as stream:
            stream.write('[env]\nSHANTY_REMOTE_CONTROL="true"\n')
    settings = tmp_path / 'settings/codex/worker/config.toml'
    settings.parent.mkdir(parents=True)
    settings.write_text('')
    if remote:
        managed = settings.parent / 'packages/standalone/current/codex'
        managed.parent.mkdir(parents=True)
        managed.write_text('')
    # A short name: the socket path below the runtime directory must fit the
    # platform ceiling (103 bytes on macOS), and the name is not under test.
    launch = CODEX.launch(Agent(name='worker', role='worker'), str(settings), root=tmp_path)
    assert 'features.shell_snapshot=false' in launch
    assert 'features.shell_snapshot_v2=false' in launch
    if remote:
        start = launch.split('codex remote-control start ', 1)[1].split('--json', 1)[0]
        assert 'features.shell_snapshot=false' in start


@pytest.mark.parametrize('name', sorted(credentials.RESERVED))
def test_identity_variables_cannot_be_credentials(name):
    with pytest.raises(ValueError):
        credentials.validate([dict(name=name, source='env:EXAMPLE_SOURCE',
                                   deliver='env', to=['jobs'])])
