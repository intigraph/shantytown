"""Build, verify and start the protected job controller, without an installation.

The runtime here is a fixture: this repository's own application beside an inert
ELF header. It proves refusals and reproducible bytes, never a native runtime.
"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest

from shantytown import actor_identity, job_launch

ROOT = Path(__file__).parents[1]
TOOL = ROOT / 'scripts/job-controller.py'
SPEC = importlib.util.spec_from_file_location('job_controller', TOOL)
jc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(jc)

ARCH = 'x86_64'
ELF = b'\x7fELF\x02\x01' + bytes(10) + (3).to_bytes(2, 'little') + (62).to_bytes(2, 'little') + bytes(64)
GIT = ['git', '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid',
       '-c', 'commit.gpgsign=false']


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def commit(repo):
    subprocess.run([*GIT, '-C', repo, 'add', '-A'], check=True, capture_output=True)
    subprocess.run([*GIT, '-C', repo, 'commit', '-qm', 'fixture'], check=True, capture_output=True)
    return subprocess.check_output(['git', '-C', repo, 'rev-parse', 'HEAD'], text=True).strip()


def seal(runtime, change=None):
    """Write the manifest of whatever the directory holds; return its digest."""
    (runtime / 'manifest.json').unlink(missing_ok=True)
    files = {path.relative_to(runtime).as_posix(): sha(path.read_bytes())
             for path in runtime.rglob('*') if path.is_file()}
    manifest = {'version': 1, 'platform': 'linux', 'files': files}
    if change:
        change(manifest)
    raw = json.dumps(manifest).encode()
    (runtime / 'manifest.json').write_bytes(raw)
    return sha(raw)


@pytest.fixture(scope='module')
def inputs(tmp_path_factory):
    base = tmp_path_factory.mktemp('controller')
    repo, runtime = base / 'repo', base / 'runtime'
    plain = shutil.ignore_patterns('__pycache__')
    shutil.copytree(ROOT / 'shantytown', repo / 'shantytown', ignore=plain)
    (repo / 'scripts').mkdir()
    for name in ('st-job-controller', 'st-job-launcher'):
        shutil.copy(ROOT / 'scripts' / name, repo / 'scripts' / name)
    subprocess.run(['git', 'init', '-q', repo], check=True, capture_output=True)
    source = commit(repo)
    shutil.copytree(ROOT / 'shantytown', runtime / 'runtime/app/shantytown', ignore=plain)
    shutil.copy(ROOT / 'scripts/st-job-launcher', runtime / 'launcher')
    for name, raw in (('bin/python3', ELF), ('lib/python3.12/os.py', b'# fixture\n'),
                      ('lib/python3.12/encodings/__init__.py', b'# fixture\n')):
        path = runtime / 'runtime' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    return SimpleNamespace(repo=repo, commit=source, runtime=runtime, pin=seal(runtime))


@pytest.fixture
def own(inputs, tmp_path):
    """A private copy of the runtime for a test that changes it."""
    runtime = tmp_path / 'runtime'
    shutil.copytree(inputs.runtime, runtime)
    return SimpleNamespace(**{**vars(inputs), 'runtime': runtime})


def arguments(given):
    return given.repo, given.commit, given.runtime, given.pin, ARCH


@pytest.fixture(scope='module')
def built(inputs, tmp_path_factory):
    output = tmp_path_factory.mktemp('built') / 'out'
    return output, jc.build(*arguments(inputs), output)['observed_controller_sha256']


# --- the build -----------------------------------------------------------

def test_two_builds_agree_across_clone_environment_and_dirty_tree(inputs, tmp_path):
    clone = tmp_path / 'elsewhere'
    subprocess.run(['git', 'clone', '-q', inputs.repo, clone], check=True, capture_output=True)
    # Only the commit counts, never what the working tree holds.
    (clone / 'scripts/st-job-controller').write_text('#!/usr/bin/python3\nraise SystemExit(9)\n')
    results = []
    for number, (repo, umask, extra) in enumerate((
            (inputs.repo, 0o022, {'TZ': 'UTC', 'LC_ALL': 'C', 'PYTHONHASHSEED': '1'}),
            (clone, 0o077, {'TZ': 'Asia/Tokyo', 'LC_ALL': 'C.UTF-8', 'PYTHONHASHSEED': '2',
                            'GIT_DIR': '/nonexistent', 'SOURCE_DATE_EPOCH': '7'}))):
        output = tmp_path / f'out{number}'
        answer = subprocess.run(
            [sys.executable, TOOL, 'build', '--repo', repo, '--source-commit', inputs.commit,
             '--runtime', inputs.runtime, '--runtime-manifest-sha256', inputs.pin,
             '--architecture', ARCH, '--output', output],
            cwd=tmp_path, env={**os.environ, **extra}, umask=umask,
            capture_output=True, text=True, timeout=60)
        assert answer.returncode == 0, answer.stderr
        results.append((answer.stdout, {p.name: (p.read_bytes(), stat.S_IMODE(p.stat().st_mode))
                                        for p in output.iterdir()}))
    assert results[0] == results[1]
    assert set(results[0][1]) == {'controller', jc.STATEMENT}


def test_build_binds_commit_and_runtime_and_keeps_the_fixed_first_line(inputs, built):
    raw = (built[0] / 'controller').read_bytes()
    assert raw.splitlines()[0] == b'#!/opt/shantytown-job-launcher/bin/python3 -BIS'
    statement = json.loads((built[0] / jc.STATEMENT).read_bytes())
    assert statement['subject'] == [{'name': 'controller', 'digest': {'sha256': sha(raw)}}]
    assert statement['predicate'] == {
        'version': 1, 'platform': 'linux', 'architecture': ARCH,
        'source_commit': inputs.commit, 'runtime_manifest_sha256': inputs.pin}
    with pytest.raises(FileExistsError):
        jc.build(*arguments(inputs), built[0])


def edit(name, raw):
    def change(runtime):
        (runtime / name).write_bytes(raw)
    return change


def drop(name):
    return lambda runtime: (runtime / name).unlink()


def link_interpreter(runtime):
    path = runtime / 'runtime/bin/python3'
    path.unlink()
    path.symlink_to('/usr/bin/python3')


@pytest.mark.parametrize('change,manifest,reason', [
    (edit('runtime/bin/python3', b'#!/bin/sh\nexec /usr/bin/python3 "$@"\n'), None, 'ELF interpreter'),
    (edit('runtime/bin/python3', ELF[:18] + (183).to_bytes(2, 'little') + ELF[20:]), None, 'ELF interpreter'),
    (edit('runtime/bin/python3', ELF[:20]), None, 'ELF interpreter'),
    (drop('runtime/bin/python3'), None, 'private interpreter'),
    (drop('runtime/app/shantytown/job_apply.py'), None, 'lacks application modules'),
    (drop('runtime/app/shantytown/actor_identity.py'), None, 'lacks application modules'),
    (drop('runtime/app/shantytown/inbox.py'), None, 'lacks application modules'),
    (drop('runtime/lib/python3.12/encodings/__init__.py'), None, 'standard library'),
    (edit('runtime/app/shantytown/job_launch.py', b'# other commit\n'), None, 'application differs'),
    (edit('runtime/app/shantytown/extra.py', b''), None, 'application differs'),
    (edit('runtime/app/sitecustomize.py', b''), None, 'application differs'),
    (edit('launcher', b'#!/usr/bin/python3\n'), None, 'launcher differs'),
    (None, lambda m: m.update(platform='macos'), 'Linux runtime manifest'),
    (None, lambda m: m.update(version=True), 'Linux runtime manifest'),
    (None, lambda m: m.update(extra=1), 'Linux runtime manifest'),
    (None, lambda m: m['files'].update({'../escape': '0' * 64}), 'invalid runtime manifest entry'),
    (None, lambda m: m['files'].update({'runtime/lib/gone.py': '0' * 64}), 'missing or extra members'),
    (None, lambda m: m['files'].update({'runtime/lib/python3.12/os.py': '0' * 64}), 'runtime file differs'),
])
def test_a_resealed_wrong_runtime_refuses(own, tmp_path, change, manifest, reason):
    """Each one has a matching pin, so the pin alone would admit it."""
    if change:
        change(own.runtime)
    own.pin = seal(own.runtime, manifest)
    with pytest.raises(jc.Refused, match=reason):
        jc.build(*arguments(own), tmp_path / 'out')
    assert not (tmp_path / 'out').exists()


@pytest.mark.parametrize('change,reason', [
    (edit('runtime/lib/python3.12/os.py', b'# altered\n'), 'runtime file differs'),
    (edit('runtime/lib/python3.12/added.pth', b'import os\n'), 'missing or extra members'),
    (drop('runtime/lib/python3.12/os.py'), 'missing or extra members'),
    (link_interpreter, 'link or special file'),
    (lambda runtime: (runtime / 'runtime/empty').mkdir(), 'missing or extra members'),
])
def test_a_runtime_changed_after_its_pin_refuses(own, tmp_path, change, reason):
    change(own.runtime)
    with pytest.raises(jc.Refused, match=reason):
        jc.build(*arguments(own), tmp_path / 'out')


@pytest.mark.parametrize('fault,reason', [
    ('hard-link', 'single-link'), ('large', 'exceeds its bound'), ('many', 'exceeds its bound'),
    ('linked-root', 'runtime directory required')])
def test_an_unbounded_or_redirected_runtime_refuses(own, tmp_path, monkeypatch, fault, reason):
    if fault == 'hard-link':
        os.link(own.runtime / 'launcher', tmp_path / 'second-name')
    elif fault == 'large':
        monkeypatch.setattr(jc.bounded, '__defaults__', (len(ELF) - 1,))
    elif fault == 'many':
        monkeypatch.setattr(jc, 'MAX_ENTRIES', 10)
    else:
        (tmp_path / 'link').symlink_to(own.runtime)
        own.runtime = tmp_path / 'link'
    with pytest.raises(jc.Refused, match=reason):
        jc.build(*arguments(own), tmp_path / 'out')


@pytest.mark.parametrize('count,admitted', [(4096, True), (4097, False)])
def test_the_build_has_the_file_limit_of_the_installer(own, tmp_path, count, admitted):
    """A controller for a larger runtime could be built and never installed."""
    folder = own.runtime / 'runtime/lib/python3.12/filler'
    folder.mkdir()
    held = len(json.loads((own.runtime / 'manifest.json').read_bytes())['files'])
    for number in range(count - held):
        (folder / f'{number}.py').touch()
    own.pin = seal(own.runtime)
    assert len(json.loads((own.runtime / 'manifest.json').read_bytes())['files']) == count
    if admitted:
        artifact = tmp_path / 'out'
        pin = jc.build(*arguments(own), artifact)['observed_controller_sha256']
        assert jc.verify(*arguments(own), artifact, pin)['rebuilt'] is True
    else:
        with pytest.raises(jc.Refused, match='more than 4096 files'):
            jc.build(*arguments(own), tmp_path / 'out')
        assert not (tmp_path / 'out').exists()


@pytest.mark.parametrize('pin', ['', '0' * 64, 'A' * 64])
def test_a_wrong_runtime_pin_refuses(inputs, tmp_path, pin):
    with pytest.raises(jc.Refused, match='pin|SHA256'):
        jc.build(inputs.repo, inputs.commit, inputs.runtime, pin, ARCH, tmp_path / 'out')


def test_duplicate_manifest_keys_refuse(own, tmp_path):
    path = own.runtime / 'manifest.json'
    path.write_bytes(path.read_bytes().replace(b'{', b'{"version": 2, ', 1))
    own.pin = sha(path.read_bytes())
    with pytest.raises(jc.Refused, match='duplicate JSON key'):
        jc.build(*arguments(own), tmp_path / 'out')


@pytest.mark.parametrize('value', ['HEAD', 'abc1234', '0' * 40])
def test_an_inexact_or_unknown_commit_refuses(inputs, tmp_path, value):
    with pytest.raises(jc.Refused, match='commit'):
        jc.build(inputs.repo, value, inputs.runtime, inputs.pin, ARCH, tmp_path / 'out')


def test_a_tree_is_not_a_source_commit(inputs, tmp_path):
    tree = subprocess.check_output(['git', '-C', inputs.repo, 'rev-parse', 'HEAD^{tree}'], text=True).strip()
    with pytest.raises(jc.Refused, match='must be a commit'):
        jc.build(inputs.repo, tree, inputs.runtime, inputs.pin, ARCH, tmp_path / 'out')


@pytest.mark.parametrize('fault,reason', [
    ('module', 'lacks a required controller module'), ('link', 'regular files only'),
    ('shebang', 'controller must use the fixed'), ('bound', 'one unbound BINDING line'),
    ('launcher', 'launcher must use the fixed')])
def test_an_unsuitable_source_commit_refuses(own, tmp_path, fault, reason):
    repo = tmp_path / 'repo'
    subprocess.run(['git', 'clone', '-q', own.repo, repo], check=True, capture_output=True)
    controller = repo / 'scripts/st-job-controller'
    text = controller.read_text()
    if fault == 'module':
        (repo / 'shantytown/job_apply.py').unlink()
    elif fault == 'link':
        (repo / 'shantytown/alias.py').symlink_to('cli.py')
    elif fault == 'shebang':
        controller.write_text(text.replace(' -BIS', '', 1))
    elif fault == 'launcher':
        for path in (repo / 'scripts/st-job-launcher', own.runtime / 'launcher'):
            path.write_text('#!/usr/bin/python3\n')
        own.pin = seal(own.runtime)
    else:
        controller.write_text(text.replace('BINDING = None', 'BINDING = {}'))
    with pytest.raises(jc.Refused, match=reason):
        jc.build(repo, commit(repo), own.runtime, own.pin, ARCH, tmp_path / 'out')


def test_a_replace_ref_cannot_substitute_the_commit(inputs, tmp_path, built):
    repo = tmp_path / 'repo'
    subprocess.run(['git', 'clone', '-q', inputs.repo, repo], check=True, capture_output=True)
    (repo / 'shantytown/cli.py').write_text('raise SystemExit(9)\n')
    other = commit(repo)
    subprocess.run(['git', '-C', repo, 'replace', inputs.commit, other], check=True, capture_output=True)
    shown = subprocess.check_output(['git', '-C', repo, 'show', f'{inputs.commit}:shantytown/cli.py'])
    assert shown == b'raise SystemExit(9)\n'  # git itself is fooled
    result = jc.build(repo, inputs.commit, inputs.runtime, inputs.pin, ARCH, tmp_path / 'out')
    assert result['observed_controller_sha256'] == built[1]


# --- the verifier --------------------------------------------------------

def test_verifier_rebuilds_and_does_not_claim_a_signature(inputs, built):
    answer = jc.verify(*arguments(inputs), *built)
    assert answer['rebuilt'] is True
    assert answer['signature'] == answer['installed'] == 'NOT CHECKED'


def test_verifier_has_no_default_pin(inputs, built, capsys):
    with pytest.raises(SystemExit):
        jc.main(['verify', '--source-commit', inputs.commit, '--runtime', str(inputs.runtime),
                 '--runtime-manifest-sha256', inputs.pin, '--architecture', ARCH,
                 '--artifact', str(built[0])])
    assert '--controller-sha256' in capsys.readouterr().err


@pytest.mark.parametrize('fault,reason', [
    ('pin', 'independent pin'), ('bytes', 'independent pin'), ('repinned', 'not the build'),
    ('interpreter', 'fixed isolated interpreter'), ('statement', 'another identity'),
    ('missing', 'missing or extra'), ('extra', 'missing or extra'), ('commit', 'another|differs|not the build'),
    ('architecture', 'ELF interpreter')])
def test_verifier_refuses(inputs, built, tmp_path, fault, reason):
    artifact = tmp_path / 'artifact'
    shutil.copytree(built[0], artifact)
    controller, statement = artifact / 'controller', artifact / jc.STATEMENT
    controller.chmod(0o644)
    statement.chmod(0o644)
    args, pin = list(arguments(inputs)), built[1]
    if fault == 'pin':
        pin = '0' * 64
    elif fault in ('bytes', 'repinned'):
        controller.write_bytes(controller.read_bytes() + b'# altered\n')
        if fault == 'repinned':
            pin = sha(controller.read_bytes())
    elif fault == 'interpreter':
        controller.write_bytes(controller.read_bytes().replace(
            b'#!/opt/shantytown-job-launcher/bin/python3 -BIS', b'#!/usr/bin/env python3', 1))
        pin = sha(controller.read_bytes())
    elif fault == 'statement':
        statement.write_bytes(statement.read_bytes().replace(inputs.commit.encode(), b'a' * 40))
    elif fault == 'missing':
        statement.unlink()
    elif fault == 'extra':
        (artifact / 'note').write_text('x')
    elif fault == 'commit':
        # Same files, another commit: the runtime fits but the identity does not.
        repo = tmp_path / 'repo'
        subprocess.run(['git', 'clone', '-q', inputs.repo, repo], check=True, capture_output=True)
        (repo / 'README').write_text('later\n')
        args[:2] = [repo, commit(repo)]
    else:
        args[4] = 'aarch64'
    with pytest.raises(jc.Refused, match=reason):
        jc.verify(*args, artifact, pin)


# --- the controller's own gates ------------------------------------------

@pytest.fixture
def installed(inputs, built, tmp_path, monkeypatch):
    """The built controller and runtime laid out as the installer leaves them,
    with only the fixed paths, ownership and process identity simulated."""
    root = tmp_path / 'installed'
    shutil.copytree(inputs.runtime / 'runtime', root)
    shutil.copy(inputs.runtime / 'manifest.json', root / '.artifact.json')
    launcher, controller = tmp_path / 'st-job-launcher', tmp_path / 'st-job-controller'
    shutil.copy(inputs.runtime / 'launcher', launcher)
    shutil.copy(built[0] / 'controller', controller)
    scope = {'__name__': 'controller_fixture', '__file__': str(controller)}
    exec(compile(controller.read_bytes(), str(controller), 'exec'), scope)
    scope.update(ROOT=root, RECEIPT=root / '.artifact.json', LAUNCHER=launcher, OWNER=os.getuid())
    original = Path.lstat

    def lstat(path, *args, **kwargs):
        if path.is_relative_to(tmp_path):
            return original(path, *args, **kwargs)
        return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=os.getuid())

    monkeypatch.setattr(Path, 'lstat', lstat)
    for path in (tmp_path, root, *root.rglob('*'), launcher, controller):
        path.chmod(stat.S_IMODE(original(path).st_mode) & ~0o022)
    scope['sys'] = SimpleNamespace(
        platform='linux', flags=SimpleNamespace(isolated=1, no_site=1), dont_write_bytecode=True,
        prefix=str(root), base_prefix=str(root), executable=str(root / 'bin/python3'),
        path=[str(root / 'lib/python312.zip'), str(root / 'lib/python3.12')])
    environment = {'PYTHONPATH': '/ambient', 'PYTHONHOME': '/ambient', 'HOME': '/fixture'}
    scope['os'] = SimpleNamespace(**{
        **vars(os), 'environ': environment, 'geteuid': lambda: 51000,
        'getresuid': lambda: (51000,) * 3, 'getresgid': lambda: (51000,) * 3,
        'uname': lambda: SimpleNamespace(machine=ARCH)})
    monkeypatch.setattr(actor_identity, '_policy', lambda path: {'principal': 'crew-controller'})
    monkeypatch.setattr(job_launch, 'inventory', lambda: [({'controller_uid': 51000}, '0' * 64)])
    return SimpleNamespace(scope=scope, root=root, launcher=launcher, controller=controller,
                           environment=environment)


def test_the_pinned_installation_is_admitted(installed):
    from shantytown import cli
    assert installed.scope['admit']() is cli.main
    assert installed.scope['sys'].path[0] == str(installed.root / 'app')
    assert installed.environment == {
        'HOME': '/fixture', 'PYTHONPATH': str(installed.root / 'app'), 'PYTHONSAFEPATH': '1',
        'PYTHONNOUSERSITE': '1', 'PYTHONDONTWRITEBYTECODE': '1'}


@pytest.mark.parametrize('where,name,value,reason', [
    ('sys', 'platform', 'darwin', 'isolated Linux'),
    ('sys', 'flags', SimpleNamespace(isolated=0, no_site=1), 'isolated Linux'),
    ('sys', 'flags', SimpleNamespace(isolated=1, no_site=0), 'isolated Linux'),
    ('sys', 'dont_write_bytecode', False, 'isolated Linux'),
    ('sys', 'prefix', '/usr', 'private interpreter'),
    ('sys', 'base_prefix', '/usr', 'private interpreter'),
    ('sys', 'executable', '/usr/bin/python3', 'private interpreter'),
    ('sys', 'path', [''], 'ambient'),
    ('sys', 'path', ['lib/python3.12'], 'outside the private runtime'),
    ('sys', 'path', ['/usr/lib/python3/dist-packages'], 'outside the private runtime'),
    ('os', 'getresuid', lambda: (0, 0, 0), 'unprivileged controller'),
    ('os', 'getresuid', lambda: (51000, 51000, 0), 'unprivileged controller'),
    ('os', 'getresgid', lambda: (51000, 0, 0), 'unprivileged controller'),
    ('os', 'getresuid', lambda: (1000, 1000, 1000), 'unprivileged controller'),
    ('os', 'uname', lambda: SimpleNamespace(machine='aarch64'), 'another architecture'),
])
def test_a_wrong_process_refuses_before_any_application_import(installed, where, name, value, reason):
    setattr(installed.scope[where], name, value)
    installed.scope['check_identity'] = lambda: pytest.fail('reached the application')
    with pytest.raises(installed.scope['Refused'], match=reason):
        installed.scope['admit']()


@pytest.mark.parametrize('fault,reason', [
    ('unbound', 'unbound'), ('receipt', 'another runtime'), ('altered', 'file differs'),
    ('module', 'missing or extra'), ('extra', 'missing or extra'), ('link', 'missing or extra'),
    ('launcher', 'launcher differs'), ('large', 'unbounded'), ('writable', 'mutable'), ('writable-self', 'mutable'),
    ('foreign', 'mutable')])
def test_a_changed_installation_refuses_before_any_application_import(installed, fault, reason):
    module = installed.root / 'app/shantytown/job_apply.py'
    if fault == 'unbound':
        installed.scope['BINDING'] = None
    elif fault == 'receipt':
        with installed.scope['RECEIPT'].open('ab') as stream:
            stream.write(b'\n')
    elif fault == 'altered':
        module.write_text('# altered\n')
    elif fault == 'module':
        module.unlink()
    elif fault == 'extra':
        (installed.root / 'app/shantytown/added.py').write_text('')
    elif fault == 'link':
        (installed.root / 'app/alias').symlink_to('/tmp')
    elif fault == 'launcher':
        installed.launcher.write_text('#!/usr/bin/python3\n')
    elif fault == 'large':
        installed.scope['MAX_FILE'] = 1
    elif fault == 'writable':
        module.chmod(0o666)
    elif fault == 'writable-self':
        installed.controller.chmod(0o666)
    else:
        installed.scope['OWNER'] = os.getuid() + 1
    installed.scope['check_identity'] = lambda: pytest.fail('reached the application')
    with pytest.raises(installed.scope['Refused'], match=reason):
        installed.scope['admit']()


@pytest.mark.parametrize('fault,reason', [
    ('policy', 'identity policy'), ('job', 'a job cannot'), ('catalog', 'another controller')])
def test_identity_and_catalog_gates_have_no_fallback(installed, monkeypatch, tmp_path, fault, reason):
    if fault == 'policy':
        # The real reader: an absent file is None, which `st` alone would accept.
        monkeypatch.undo()
        monkeypatch.setattr(actor_identity, 'POLICY_PATH', tmp_path / 'absent.json')
        monkeypatch.setenv('SHANTY_AGENT', 'crew-controller')
    elif fault == 'job':
        monkeypatch.setattr(actor_identity, '_policy', lambda path: {'principal': 'eph-apply-123abc'})
    else:
        monkeypatch.setattr(job_launch, 'inventory', lambda: [({'controller_uid': 52000}, '0' * 64)])
    with pytest.raises(installed.scope['Refused'], match=reason):
        installed.scope['check_identity']()


def test_an_unreadable_catalog_is_not_an_empty_one(installed, monkeypatch, tmp_path):
    monkeypatch.undo()
    monkeypatch.setattr(actor_identity, '_policy', lambda path: {'principal': 'crew-controller'})
    monkeypatch.setattr(job_launch, 'BASE', tmp_path / 'absent')
    with pytest.raises((actor_identity.IdentityError, OSError)):
        installed.scope['check_identity']()


@pytest.mark.parametrize('flags', [[], ['-BIS']])
def test_the_real_file_refuses_under_the_host_interpreter(built, flags):
    answer = subprocess.run([sys.executable, *flags, built[0] / 'controller', '--version'],
                            capture_output=True, text=True, timeout=30)
    assert (answer.returncode, answer.stdout) == (1, '')
    assert answer.stderr.startswith('refused: ') and 'Traceback' not in answer.stderr


def test_a_missing_module_is_a_refusal_not_a_traceback(built, tmp_path):
    source = (built[0] / 'controller').read_text()
    assert source.count('\n    check_process()\n    check_runtime()\n') == 1
    path = tmp_path / 'controller'  # no application on its import path
    path.write_text(source.replace('\n    check_process()\n    check_runtime()\n', '\n'))
    answer = subprocess.run([sys.executable, '-BIS', path], capture_output=True, text=True, timeout=30)
    assert (answer.returncode, answer.stderr) == (1, 'refused: ModuleNotFoundError\n')


def test_children_load_the_pinned_application_not_the_working_directory(installed, tmp_path):
    decoy = tmp_path / 'checkout/shantytown'
    decoy.mkdir(parents=True)
    (decoy / '__init__.py').write_text('')
    (decoy / 'cli.py').write_text('print("ambient checkout")')
    installed.scope['isolate_children']()

    def child(environment):
        return subprocess.run([sys.executable, '-m', 'shantytown.cli', '--version'], env=environment,
                              cwd=decoy.parent, capture_output=True, text=True, timeout=30).stdout

    plain = {'HOME': str(tmp_path), 'PATH': os.defpath}
    assert child(plain) == 'ambient checkout\n'  # what the gate is for
    assert child({**plain, **installed.environment}).startswith('st ')


def test_the_controller_modules_import_with_the_standard_library_alone(inputs):
    names = sorted(name.removesuffix('.py').replace('/', '.').removesuffix('.__init__')
                   for name in jc.MODULES)
    code = ('import importlib, sys; sys.path.insert(0, sys.argv[1])\n'
            'for name in sys.argv[2:]: print(importlib.import_module(name).__file__)')
    answer = subprocess.run([sys.executable, '-BIS', '-c', code, inputs.runtime / 'runtime/app', *names],
                            capture_output=True, text=True, timeout=30)
    assert answer.returncode == 0, answer.stderr
    assert all(Path(line).is_relative_to(inputs.runtime) for line in answer.stdout.splitlines())
