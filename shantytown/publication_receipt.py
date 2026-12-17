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


def _bound_api(rec):
    from . import forge_lifecycle
    from .pr_preflight import github
    return forge_lifecycle.api(rec, github)


def _bound(rec, name, workspace):
    if (not rec or rec.get('name') != name or not eph.source_job(rec)
            or rec.get('state') not in (eph.LIVE, eph.LAUNCHING)
            or rec.get('workspace') != str(workspace)):
        raise eph.Refused('publication receipt is not bound to a live source-job checkout')


def _branch_only(receipt, name):
    """A job-bound branch checkpoint (aegis-b3d9): no PR, only the job's own branch."""
    return (receipt.get('branch_only') is True and receipt.get('pr') is None
            and receipt.get('branch') == f'wt/{name}')


def submit(root, name, receipt, workspace):
    rec = eph.read(root, name)
    _bound(rec, name, workspace)
    if (not isinstance(receipt, dict)
            or set(receipt) - {'repo', 'pr', 'branch', 'head', 'verified', 'url', 'warnings', 'branch_only', 'authorship'}
            or not isinstance(receipt.get('authorship', ''), str)
            or receipt.get('verified') is not True
            or not isinstance(receipt.get('head'), str)
            or not eph._SHA.fullmatch(receipt.get('head') or '')
            or receipt.get('repo') != rec.get('repo')
            or not (_branch_only(receipt, name)
                    or type(receipt.get('pr')) is int and receipt['pr'] >= 1)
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
    if isinstance(receipt, dict) and _branch_only(receipt, name):
        return _merge_branch(root, name, rec, receipt, api=api)
    if (not isinstance(receipt, dict)
            or set(receipt) - {'repo', 'pr', 'branch', 'head', 'verified', 'url', 'warnings', 'branch_only', 'authorship'}
            or not isinstance(receipt.get('authorship', ''), str)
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
    # The forge comes from the job's trusted binding, never from origin: an
    # origin may not choose the API that then vouches for it (aegis-b3d9).
    api = api or _bound_api(rec)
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


def _merge_branch(root, name, rec, receipt, *, api=None):
    """Record a branch checkpoint apart from any PR binding (aegis-b3d9).

    The job's claim is not evidence: Git reads back the origin branch at the
    receipt head, and that head must be the checkout's HEAD or its ancestor."""
    from . import pr_preflight as preflight
    if (set(receipt) - {'repo', 'pr', 'branch', 'head', 'verified', 'branch_only'}
            or not isinstance(rec.get('repo'), str) or receipt.get('repo') != rec['repo']
            or receipt.get('verified') is not True
            or not isinstance(receipt.get('head'), str) or not eph._SHA.fullmatch(receipt['head'])):
        raise eph.Refused('branch checkpoint receipt repository or head differs')
    checkpoint = {key: receipt[key] for key in ('repo', 'branch', 'head')}
    if rec.get('branch_checkpoint') == checkpoint:
        return None
    workspace = rec['workspace']
    # The read-back is only evidence if origin IS the bound repository: an
    # unrelated remote holding the same branch and head proves nothing.
    origin = preflight.parse_remote(preflight.git(workspace, 'remote', 'get-url', 'origin'))
    if origin is None:
        raise eph.Refused('branch checkpoint origin unproved')
    # The forge comes from the job's trusted binding, never from origin: an
    # origin may not choose the API that then vouches for it (aegis-b3d9).
    api = api or _bound_api(rec)
    try:
        preflight.verify_origin(workspace, rec['repo'], api)
    except preflight.Refused as error:
        raise eph.Refused(f'branch checkpoint origin differs: {error}'[:300]) from None
    remote = preflight.git(workspace, 'ls-remote', '--heads', 'origin', f"refs/heads/{receipt['branch']}")
    if remote.split() != [receipt['head'], f"refs/heads/{receipt['branch']}"]:
        raise eph.Refused('branch checkpoint remote head read-back differs')
    if (preflight.git(workspace, 'rev-parse', 'HEAD') != receipt['head']
            and subprocess.run(['git', '-C', workspace, 'merge-base', '--is-ancestor',
                                receipt['head'], 'HEAD'], capture_output=True, timeout=60).returncode):
        raise eph.Refused('branch checkpoint is not in the job checkout history')
    eph.record_branch_checkpoint(root, name, checkpoint, workspace)
    return f"branch checkpoint recorded: {receipt['branch']} at {receipt['head']}"
