"""Receipt for the untracked artifacts actually emitted by provisioning."""
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess

from .files import write_text_atomic
from .workspace_kit import tracked

RECEIPT = '.work/kit-projection.json'
# Runtime hook ledgers change after provisioning, like private task scratch.
RUNTIME_DIRS = {'.bobbin'}


def fingerprint(workspace, name):
    path = Path(workspace)
    parts = name.split('/')
    if not parts or any(part in ('', '.', '..') for part in parts):
        raise ValueError('invalid projection path')
    for part in parts[:-1]:
        path = path / part
        if not stat.S_ISDIR(path.lstat().st_mode):
            raise ValueError('projection parent is not a directory')
    path = path / parts[-1]
    mode = path.lstat().st_mode
    if stat.S_ISLNK(mode):
        return {'link': os.readlink(path)}
    if stat.S_ISREG(mode):
        return {'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
    raise ValueError('projection is not a file or symlink')


def read(workspace):
    path = Path(workspace) / RECEIPT
    if not path.exists() and not path.is_symlink():
        return {}
    if not stat.S_ISDIR(path.parent.lstat().st_mode) or not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError('invalid projection receipt type')
    data = json.loads(path.read_text())
    if data.get('version') != 1 or not isinstance(data.get('files'), dict):
        raise ValueError('invalid projection receipt')
    return data['files']


def update(workspace, name):
    """Record a later lifecycle write only if provisioning already inventoried it."""
    files = read(workspace)
    if name not in files:
        return
    files[name] = fingerprint(workspace, name)
    write_text_atomic(Path(workspace) / RECEIPT, json.dumps({'version': 1, 'files': files}) + '\n')


def _snapshot(workspace):
    result = subprocess.run(['git', '-C', str(workspace), 'ls-files', '--others',
                             '--exclude-standard', '-z'], capture_output=True, timeout=30)
    if result.returncode:
        return None  # Provisioning also supports workspaces without a repository.
    names = result.stdout.decode().split('\0')
    return {name: fingerprint(workspace, name) for name in names
            if name and name.split('/')[0] not in {'.work', '.task-notes'} | RUNTIME_DIRS
            and not name.endswith('/')}


def record(function):
    @wraps(function)
    def provision(card, *args, **kwargs):
        workspace = Path(card.workspace).expanduser() if card.workspace else None
        before = _snapshot(workspace) if workspace and workspace.is_dir() else None
        previous = read(workspace) if before is not None else {}
        if before is not None and tracked(workspace, workspace / RECEIPT):
            raise ValueError('projection receipt is repository-owned')
        result = function(card, *args, **kwargs)
        if before is not None:
            after = _snapshot(workspace)
            if after is None:
                raise ValueError('cannot inventory projected kit')
            files = {name: value for name, value in previous.items()
                     if after.get(name) == value}
            files.update({name: value for name, value in after.items()
                          if before.get(name) != value})
            path = workspace / RECEIPT
            path.parent.mkdir(exist_ok=True)
            if not stat.S_ISDIR(path.parent.lstat().st_mode) or path.is_symlink():
                raise ValueError('invalid projection receipt destination')
            write_text_atomic(path, json.dumps({'version': 1, 'files': files}) + '\n')
        return result
    return provision
