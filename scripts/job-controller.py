#!/usr/bin/env python3
"""Build or verify the standalone protected job controller, offline.

The controller is `st-job-controller` with one line filled in: the Shantytown
commit and the runtime manifest it may run with. The same inputs give the same
bytes on any host, so a second person can rebuild it instead of trusting the
first build. Nothing here installs, signs, uploads or runs an artifact.

`build` prints the digest it observed. That is not a pin: `verify` needs the
digest from somewhere else (docs/job-controller.md).
"""
# arming: agent-invoked before a separately reviewed release or installation
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

REPO = Path(__file__).resolve().parents[1]
SHEBANG = b'#!/opt/shantytown-job-launcher/bin/python3 -BIS\n'
TEMPLATE = 'scripts/st-job-controller'
LAUNCHER = 'scripts/st-job-launcher'
UNBOUND = b'\nBINDING = None\n'
APP = 'runtime/app/'
# The controller calls these itself or needs them for every protected job. The
# exact comparison below covers the rest of the package.
MODULES = {f'shantytown/{name}.py' for name in (
    '__init__', 'cli', 'ephemeral', 'actor_identity', 'job_launch', 'job_metadata', 'job_apply')}
MACHINES = {'x86_64': 62, 'aarch64': 183}  # ELF e_machine
MAX_FILE = 256 * 1024 * 1024
MAX_TOTAL = 1024 * 1024 * 1024
MAX_ENTRIES = 8192
# The installer refuses a manifest with more files, so a controller bound to one
# could be built and never installed.
MAX_FILES = 4096
STATEMENT = 'controller.statement.json'


class Refused(ValueError):
    pass


def need(condition, message):
    if not condition:
        raise Refused(message)


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def encode(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()


def bounded(path, limit=MAX_FILE):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        meta = os.fstat(stream.fileno())
        need(stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1,
             f'{path.name}: regular single-link file required')
        raw = stream.read(limit + 1)
    need(len(raw) <= limit, f'{path.name}: exceeds its bound')
    return raw


def unique(pairs):
    value = dict(pairs)
    need(len(value) == len(pairs), 'duplicate JSON key')
    return value


def git(repo, *args, stdin=None):
    # Caller GIT_* settings, user configuration and replace refs could each
    # substitute another object for the reviewed commit.
    env = {'PATH': os.environ.get('PATH', os.defpath), 'LC_ALL': 'C',
           'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
           'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_NO_LAZY_FETCH': '1'}
    answer = subprocess.run(['git', '-C', str(repo), *args], input=stdin, env=env,
                            capture_output=True, timeout=60)
    need(answer.returncode == 0, 'source commit is not readable in this repository')
    return answer.stdout


def source(repo, commit):
    """{path: bytes} of the package and both entrypoints, from the commit only."""
    need(re.fullmatch('[0-9a-f]{40}', commit), 'full source commit required')
    need(git(repo, 'cat-file', '-t', commit).strip() == b'commit', 'source must be a commit')
    rows = []
    listing = git(repo, 'ls-tree', '-r', '-z', '--full-tree', commit, '--',
                  'shantytown', TEMPLATE, LAUNCHER)
    for row in listing.split(b'\0')[:-1]:
        meta, _, name = row.partition(b'\t')
        mode, kind, blob = meta.split()
        need(kind == b'blob' and mode in (b'100644', b'100755'),
             'source must hold regular files only')
        rows.append((name.decode(), blob))
    need({TEMPLATE, LAUNCHER} | MODULES <= {name for name, _ in rows},
         'source commit lacks a required controller module')
    raw = git(repo, 'cat-file', '--batch', stdin=b''.join(blob + b'\n' for _, blob in rows))
    files, at = {}, 0
    for name, blob in rows:
        end = raw.index(b'\n', at)
        found, kind, size = raw[at:end].split()
        need(found == blob and kind == b'blob', 'source object differs')
        files[name] = raw[end + 1:end + 1 + int(size)]
        at = end + 2 + int(size)
    return files


def inventory(root):
    def failed(error):
        raise error

    files, directories = set(), set()
    for directory, names, leaves in os.walk(root, followlinks=False, onerror=failed):
        for name in names + leaves:
            path = Path(directory) / name
            mode = path.lstat().st_mode
            need(stat.S_ISDIR(mode) or stat.S_ISREG(mode), 'runtime has a link or special file')
            (directories if stat.S_ISDIR(mode) else files).add(path.relative_to(root).as_posix())
        need(len(files) + len(directories) <= MAX_ENTRIES, 'runtime inventory exceeds its bound')
    return files, directories


def check_runtime(root, pin, architecture, app):
    """The exact pinned runtime, holding exactly this commit's application."""
    need(re.fullmatch('[0-9a-f]{64}', pin), 'reviewed runtime manifest SHA256 required')
    need(stat.S_ISDIR(root.lstat().st_mode), 'runtime directory required')
    raw = bounded(root / 'manifest.json', 1024 * 1024)
    need(sha256(raw) == pin, 'runtime manifest differs from its reviewed pin')
    manifest = json.loads(raw, object_pairs_hook=unique)
    need(isinstance(manifest, dict) and set(manifest) == {'version', 'platform', 'files'}
         and type(manifest['version']) is int and manifest['version'] == 1
         and manifest['platform'] == 'linux', 'Linux runtime manifest v1 required')
    files = manifest['files']
    need(isinstance(files, dict), 'runtime manifest files required')
    need(len(files) <= MAX_FILES, f'runtime has more than {MAX_FILES} files')
    need(all(
        re.fullmatch('[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*', name)
        and not {'.', '..'} & set(name.split('/'))
        and isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value)
        for name, value in files.items()), 'invalid runtime manifest entry')

    # Compare with the source first: "module missing" says more than a digest.
    expected = {APP + name: sha256(data) for name, data in app.items()
                if name.startswith('shantytown/')}
    held = {name: value for name, value in files.items() if name.startswith(APP)}
    need(not set(expected) - set(held), 'runtime lacks application modules of this commit')
    need(held == expected, 'runtime application differs from this commit')
    need(files.get('launcher') == sha256(app[LAUNCHER]), 'runtime launcher differs from this commit')
    need(app[LAUNCHER].startswith(SHEBANG), 'launcher must use the fixed isolated interpreter')
    libraries = [match[1] for name in files
                 if (match := re.fullmatch(r'runtime/lib/python3\.([0-9]+)/os\.py', name))]
    need(len(libraries) == 1 and int(libraries[0]) >= 11
         and f'runtime/lib/python3.{libraries[0]}/encodings/__init__.py' in files,
         'one private Python >=3.11 standard library required')
    need('runtime/bin/python3' in files, 'private interpreter required')

    names = set(files) | {'manifest.json'}
    parents = {parent.as_posix() for name in names for parent in Path(name).parents} - {'.'}
    need(inventory(root) == (names, parents), 'runtime has missing or extra members')
    total = 0
    for name, value in files.items():
        data = bounded(root / name)
        total += len(data)
        need(total <= MAX_TOTAL and sha256(data) == value, f'runtime file differs: {name}')
        if name == 'runtime/bin/python3':
            # 64-bit little-endian ET_EXEC or ET_DYN for this machine. A venv
            # link or a wrapper script would bring back the host's Python.
            need(len(data) >= 64 and data[:6] == b'\x7fELF\x02\x01'
                 and int.from_bytes(data[16:18], 'little') in (2, 3)
                 and int.from_bytes(data[18:20], 'little') == MACHINES[architecture],
                 f'native {architecture} ELF interpreter required')


def derive(repo, commit, runtime, pin, architecture):
    """(controller bytes, unsigned statement bytes) from checked inputs."""
    need(architecture in MACHINES, 'supported architecture required')
    files = source(repo, commit)
    template = files[TEMPLATE]
    need(template.startswith(SHEBANG), 'controller must use the fixed isolated interpreter')
    need(template.count(UNBOUND) == 1, 'controller source must have one unbound BINDING line')
    check_runtime(runtime, pin, architecture, files)
    binding = {'architecture': architecture, 'platform': 'linux', 'version': 1,
               'runtime_manifest_sha256': pin, 'source_commit': commit}
    # Only checked hex and fixed words get here, so JSON is also a Python literal.
    line = f'\nBINDING = {json.dumps(binding, sort_keys=True)}\n'.encode()
    controller = template.replace(UNBOUND, line)
    compile(controller, 'controller', 'exec', dont_inherit=True)
    statement = {
        '_type': 'https://in-toto.io/Statement/v1',
        'subject': [{'name': 'controller', 'digest': {'sha256': sha256(controller)}}],
        'predicateType': 'https://github.com/intigraph/shantytown/job-controller/v1',
        'predicate': binding}
    return controller, encode(statement)


def build(repo, commit, runtime, pin, architecture, output):
    controller, statement = derive(repo, commit, runtime, pin, architecture)
    output.mkdir(mode=0o755)  # exclusive: never mix with an earlier build
    for name, raw, mode in (('controller', controller, 0o555), (STATEMENT, statement, 0o444)):
        path = output / name
        with path.open('xb') as stream:
            stream.write(raw)
        path.chmod(mode)
    return {'observed_controller_sha256': sha256(controller),
            'observed_statement_sha256': sha256(statement), 'signed': False}


def verify(repo, commit, runtime, pin, architecture, artifact, controller_pin):
    need(re.fullmatch('[0-9a-f]{64}', controller_pin), 'independent controller SHA256 required')
    names = {path.name for path in artifact.iterdir()}
    need(names == {'controller', STATEMENT}, 'controller artifact has missing or extra files')
    controller = bounded(artifact / 'controller')
    need(controller.startswith(SHEBANG), 'controller must use the fixed isolated interpreter')
    need(sha256(controller) == controller_pin, 'controller differs from its independent pin')
    expected, statement = derive(repo, commit, runtime, pin, architecture)
    need(controller == expected, 'controller is not the build of these inputs')
    need(bounded(artifact / STATEMENT) == statement, 'statement names another identity')
    return {'controller_sha256': controller_pin, 'rebuilt': True,
            'signature': 'NOT CHECKED', 'installed': 'NOT CHECKED'}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('build', 'verify'):
        command = commands.add_parser(name, allow_abbrev=False)
        command.add_argument('--repo', type=Path, default=REPO, help='repository holding the commit')
        command.add_argument('--source-commit', required=True)
        command.add_argument('--runtime', type=Path, required=True,
                             help='runtime artifact directory with manifest.json')
        command.add_argument('--runtime-manifest-sha256', required=True)
        command.add_argument('--architecture', choices=sorted(MACHINES), required=True)
        if name == 'build':
            command.add_argument('--output', type=Path, required=True, help='new directory')
        else:
            command.add_argument('--artifact', type=Path, required=True,
                                 help='directory written by build')
            command.add_argument('--controller-sha256', required=True,
                                 help='digest from an independent source')
    args = parser.parse_args(argv)
    inputs = (args.repo, args.source_commit, args.runtime, args.runtime_manifest_sha256,
              args.architecture)
    try:
        if args.command == 'build':
            result = build(*inputs, args.output)
        else:
            result = verify(*inputs, args.artifact, args.controller_sha256)
    except (ValueError, OSError, SyntaxError, subprocess.SubprocessError) as error:
        print(f'refused: {error}', file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
