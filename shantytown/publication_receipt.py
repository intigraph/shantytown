"""Job-owned publication evidence, independently verified by the supervisor."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile

from . import ephemeral as eph

FILE = '.work/publication-receipt.json'


def _bound(rec, name, workspace):
    if (not rec or rec.get('name') != name or not eph.source_job(rec)
            or rec.get('state') not in (eph.LIVE, eph.LAUNCHING)
            or rec.get('workspace') != str(workspace)):
        raise eph.Refused('publication receipt is not bound to a live source-job checkout')


def submit(root, name, receipt, workspace):
    rec = eph.read(root, name)
    _bound(rec, name, workspace)
    if (not isinstance(receipt, dict)
            or set(receipt) - {'repo', 'pr', 'branch', 'head', 'verified', 'url', 'warnings'}
            or receipt.get('verified') is not True
            or not isinstance(receipt.get('head'), str)
            or not eph._SHA.fullmatch(receipt.get('head') or '')
            or receipt.get('repo') != rec.get('repo')
            or type(receipt.get('pr')) is not int or receipt['pr'] < 1
            or not isinstance(receipt.get('branch'), str)):
        raise eph.Refused('invalid publication receipt')
    path = Path(workspace) / FILE
    path.parent.mkdir(exist_ok=True)
    if path.parent.is_symlink():
        raise eph.Refused('publication receipt directory is a symlink')
    document = {'version': 1, 'job': name, 'publication': receipt}
    raw = json.dumps(document, sort_keys=True)
    if len(raw.encode()) > 16384:
        raise eph.Refused('publication receipt exceeds its bound')
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.publication-')
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return f'publication receipt pending supervisor merge: {path}'


def merge(root, name, *, api=None):
    """No authority comes from verified=True; read back the forge and Git."""
    from . import pr_preflight as preflight
    rec = eph.read(root, name)
    if not rec or not rec.get('workspace'):
        return None
    path = Path(rec['workspace']) / FILE
    if not path.exists():
        return None
    _bound(rec, name, rec['workspace'])
    if path.parent.is_symlink():
        raise eph.Refused('publication receipt directory is a symlink')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd) as stream:
        meta = os.fstat(stream.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_size > 16384:
            raise eph.Refused('invalid publication receipt file')
        raw = stream.read(16385)
        if len(raw.encode()) > 16384:
            raise eph.Refused('publication receipt exceeds its bound')
        doc = json.loads(raw)
    if (not isinstance(doc, dict) or set(doc) != {'version', 'job', 'publication'}
            or type(doc['version']) is not int or doc['version'] != 1 or doc['job'] != name):
        raise eph.Refused('publication receipt job differs')
    receipt = doc['publication']
    if (not isinstance(receipt, dict)
            or set(receipt) - {'repo', 'pr', 'branch', 'head', 'verified', 'url', 'warnings'}
            or receipt.get('repo') != rec.get('repo') or not rec.get('repo')
            or type(receipt.get('pr')) is not int or receipt['pr'] < 1
            or rec.get('pr') and receipt['pr'] != rec['pr']
            or receipt.get('verified') is not True
            or not isinstance(receipt.get('head'), str)
            or not eph._SHA.fullmatch(receipt.get('head') or '')):
        raise eph.Refused('publication receipt repository, PR or head differs')
    if rec.get('publication') == receipt:
        return None
    workspace = rec['workspace']
    # A new PR can be created from the tested source branch rather than the
    # job's initial wt/ branch. Existing-PR jobs retain their launch lease;
    # other jobs must prove the actual local branch and the matching forge head.
    branch = (rec.get('publication_binding') or {}).get('branch') or preflight.git(
        workspace, 'symbolic-ref', '--quiet', '--short', 'HEAD')
    if receipt.get('branch') != branch:
        raise eph.Refused('publication receipt branch differs')
    origin = preflight.parse_remote(preflight.git(workspace, 'remote', 'get-url', 'origin'))
    if origin is None:
        raise eph.Refused('publication origin unproved')
    api = api or (preflight.github if origin[0] == 'github.com' else preflight.ForgejoAPI(origin[0]))
    preflight.verify_origin(workspace, rec['repo'], api)
    info = api(f"repos/{rec['repo']}/pulls/{receipt['pr']}")
    if not isinstance(info, dict) or not isinstance(info.get('head'), dict):
        raise eph.Refused('publication remote head unreadable')
    head = info['head']
    if (info.get('number') != receipt['pr'] or head.get('sha') != receipt['head']
            or head.get('ref') != branch or (head.get('repo') or {}).get('full_name') != rec['repo']
            or (preflight.git(workspace, 'rev-parse', 'HEAD') != receipt['head']
                and subprocess.run(['git', '-C', workspace, 'merge-base', '--is-ancestor',
                                    receipt['head'], 'HEAD'], capture_output=True, timeout=60).returncode)):
        raise eph.Refused('publication receipt remote head read-back differs')
    eph.record_publication(root, name, receipt, workspace)
    # Only a read-back-verified publication starts (or joins) the PR's run:
    # the job's own receipt is a claim, the forge read above is the evidence.
    from . import code_change
    code_change.opened(root, {**rec, 'pr': receipt['pr'], 'head': receipt['head']})
    return 'publication recorded'
