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
KEYS = frozenset({'repo', 'pr', 'branch', 'head', 'verified', 'url', 'warnings', 'branch_only',
                  'authorship', 'hold_missing', 'title_kept'})


class Damaged(eph.Refused):
    """The receipt file itself is unusable, whatever the forge would say.

    Apart from a refusal about the world around a sound receipt (a moved head, an
    offline forge), which an ending may pass over: here it is UNKNOWN whether the
    job published, and only its own file can say so."""


def _title_outcome_valid(receipt):
    """Whether the optional title_kept is absent or a real boolean.

    True: the PR kept its title. False: the PR carries the requested title.
    Absent: unknown. A null, a 0/1 or the command's reason string would each read
    as an answer nobody gave, so none is accepted; `in (True, False)` would admit
    0 and 1. A branch checkpoint has no PR and so no title outcome."""
    return 'title_kept' not in receipt or (
        type(receipt['title_kept']) is bool and receipt.get('branch_only') is not True)


def receipt_of(result, title_kept=None):
    """The publication fields of a --publish result, without its diagnostics.

    The result also reports metadata outcomes (title_kept, redacted, ...). Two
    corrected --publish calls in a row were refused as an invalid receipt,
    though the push succeeded, because a kept-title note rode into the receipt."""
    # title_kept in a result is that note, a sentence for the job to read. The
    # receipt field of the same name is a boolean, so the note is never copied.
    # The caller passes the boolean, and None (unknown) writes no field at all.
    receipt = {key: value for key, value in result.items() if key in KEYS and key != 'title_kept'}
    if (result.get("hold") or {}).get("pending"):
        receipt["hold_missing"] = True
    return receipt if title_kept is None else {**receipt, 'title_kept': title_kept}


def same_target(prior, receipt):
    """Whether two receipts describe one PR at one head."""
    return all(prior.get(key) == receipt.get(key) for key in ('repo', 'pr', 'head'))


def carried_title(rec, receipt):
    """The title outcome of this job's previous --publish, for one that asks for no title.

    Every --publish replaces the receipt file, so the focused runner's automatic
    publish erased the outcome of the correction just before it. The file always
    holds the job's newest receipt: the ledger can lag behind it, and reading the
    ledger could bring back an outcome that a refused title has since cleared."""
    from .task_publication import pending_receipt
    prior = pending_receipt(rec, rec['workspace'])
    if prior is None or not same_target(prior, receipt) or not _title_outcome_valid(prior):
        return None
    return prior.get('title_kept')


def _bound_api(rec):
    from . import forge_lifecycle
    from .pr_preflight import github
    return forge_lifecycle.api(rec, github)


def _bound(rec, name, workspace):
    if (not rec or rec.get('name') != name or not eph.source_job(rec)
            or rec.get('state') not in (eph.LIVE, eph.LAUNCHING)
            or rec.get('workspace') != str(workspace)):
        raise eph.Refused('publication receipt is not bound to a live source-job checkout')


_DOC_SUFFIXES = ('.md', '.rst', '.txt', '.adoc')


def _docs_path(path):
    return path.startswith('docs/') or path.lower().endswith(_DOC_SUFFIXES)


def _git_out(workspace, *args):
    result = subprocess.run(['git', '-C', str(workspace), *args], capture_output=True,
                            text=True, timeout=60)
    return None if result.returncode else result.stdout


def head_delta(workspace, tested, published):
    """What the branch gained after the job's tested head, or None if unproved.

    A job pushed a docs commit after its tested fix; the ending kept the tested
    head from the job's cached receipt and refused the real branch head. The
    published head is bindable only as a fast-forward of the tested head that
    the job's own checkout holds; the delta is stated, never silently accepted.
    """
    if not (eph._SHA.fullmatch(tested or '') and eph._SHA.fullmatch(published or '')):
        return None
    for ancestor, descendant in ((tested, published), (published, 'HEAD')):
        if _git_out(workspace, 'merge-base', '--is-ancestor', ancestor, descendant) is None:
            return None
    commits = _git_out(workspace, 'rev-list', '--count', f'{tested}..{published}')
    files = _git_out(workspace, 'diff', '--name-only', '-z', tested, published)
    if commits is None or files is None:
        return None
    paths = sorted(p for p in files.split('\0') if p)
    return {'tested_head': tested, 'published_head': published,
            'delta_commits': int(commits.strip() or 0), 'delta_files': paths[:50],
            'docs_only': all(_docs_path(p) for p in paths)}


def _stale(what, tested, published):
    return eph.Refused(f'{what} remote head read-back differs: the receipt binds tested head '
                       f'{tested}, the remote branch head is {published or "unreadable"}; '
                       'not a fast-forward of the tested head in this checkout')


def _delta_note(delta):
    if not delta:
        return ''
    files = ', '.join(delta['delta_files'][:5]) or '(no file changes)'
    kind = 'docs-only delta' if delta['docs_only'] else 'UNTESTED code delta'
    return (f"; tested head {delta['tested_head']}, published head {delta['published_head']}: "
            f"{delta['delta_commits']} commit(s) after the tested head, {kind}: {files}")


def _branch_only(receipt, name):
    """A job-bound branch checkpoint (aegis-b3d9): no PR, only the job's own branch."""
    return (receipt.get('branch_only') is True and receipt.get('pr') is None
            and receipt.get('branch') == f'wt/{name}')


def submit(root, name, receipt, workspace):
    rec = eph.read(root, name)
    from . import read_only_job
    read_only_job.refuse_publication(rec)
    _bound(rec, name, workspace)
    if (not isinstance(receipt, dict)
            or set(receipt) - KEYS
            or not isinstance(receipt.get('authorship', ''), str)
            or not _title_outcome_valid(receipt)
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


def _open_plain(path, flags):
    # Without O_NONBLOCK a FIFO in its place waits for a writer, and the
    # supervisor's pass over every job waits with it.
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def _document(path):
    """The parsed receipt file, or Damaged. It reads and never changes the file."""
    if path.parent.is_symlink():
        raise Damaged('publication receipt directory is a symlink')
    try:
        with open(path, opener=_open_plain) as stream:
            meta = os.fstat(stream.fileno())
            if not stat.S_ISREG(meta.st_mode) or meta.st_size > 16384:
                raise Damaged('invalid publication receipt file')
            raw = stream.read(16385)
            if len(raw.encode()) > 16384:
                raise Damaged('publication receipt exceeds its bound')
            return json.loads(raw)
    except (OSError, ValueError, RecursionError) as error:
        # RecursionError: 16 KiB of '[' is within the bound and too deep to parse.
        raise Damaged(f'publication receipt unreadable ({type(error).__name__})') from error


def load(rec, name):
    """The job's receipt once its shape and identity hold, or None without one.

    Reads only the record and the file, so a dry run can ask too. The result is
    still the job's claim: merge() proves it."""
    if not rec or not rec.get('workspace') or rec.get('read_only'):
        return None  # A read-only job's ending names such a receipt; nothing adopts it.
    path = Path(rec['workspace']) / FILE
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        pass    # there but out of reach: the read below names it
    _bound(rec, name, rec['workspace'])
    doc = _document(path)
    if (not isinstance(doc, dict) or set(doc) != {'version', 'job', 'publication'}
            or type(doc['version']) is not int or doc['version'] != 1 or doc['job'] != name):
        raise Damaged('publication receipt job differs')
    receipt = doc['publication']
    if isinstance(receipt, dict) and _branch_only(receipt, name):
        if (set(receipt) - {'repo', 'pr', 'branch', 'head', 'verified', 'branch_only'}
                or not isinstance(rec.get('repo'), str) or receipt.get('repo') != rec['repo']
                or receipt.get('verified') is not True
                or not isinstance(receipt.get('head'), str)
                or not eph._SHA.fullmatch(receipt['head'])):
            raise Damaged('branch checkpoint receipt repository or head differs')
        return receipt
    if (not isinstance(receipt, dict)
            or set(receipt) - KEYS
            or not isinstance(receipt.get('authorship', ''), str)
            or receipt.get('repo') != rec.get('repo') or not rec.get('repo')
            or type(receipt.get('pr')) is not int or receipt['pr'] < 1
            or rec.get('pr') and receipt['pr'] != rec['pr']
            or receipt.get('verified') is not True
            or not isinstance(receipt.get('head'), str)
            or not eph._SHA.fullmatch(receipt.get('head') or '')):
        raise Damaged('publication receipt repository, PR or head differs')
    if not _title_outcome_valid(receipt):
        raise Damaged('publication receipt title outcome is not a boolean')
    return receipt


def merge(root, name, *, api=None):
    """No authority comes from verified=True; read back the forge and Git."""
    from . import pr_preflight as preflight
    rec = eph.read(root, name)
    receipt = load(rec, name)
    if receipt is None:
        return None
    if _branch_only(receipt, name):
        return _merge_branch(root, name, rec, receipt, api=api)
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
    if (info.get('number') != receipt['pr']
            or head.get('ref') != branch or (head.get('repo') or {}).get('full_name') != rec['repo']):
        raise eph.Refused('publication receipt remote head read-back differs')
    delta = None
    if head.get('sha') != receipt['head']:
        # Bind the PR's actual pushed head, never the cached tested one.
        delta = head_delta(workspace, receipt['head'], head.get('sha'))
        if delta is None:
            raise _stale('publication receipt', receipt['head'], head.get('sha'))
        # The title was read back at the tested head, so its outcome stays there.
        receipt = {**{k: v for k, v in receipt.items() if k != 'title_kept'},
                   'head': delta['published_head'], 'tested_head': receipt['head'],
                   'delta': {k: delta[k] for k in ('delta_commits', 'delta_files', 'docs_only')}}
        if rec.get('publication') == receipt:
            return None
    elif (preflight.git(workspace, 'rev-parse', 'HEAD') != receipt['head']
            and subprocess.run(['git', '-C', workspace, 'merge-base', '--is-ancestor',
                                receipt['head'], 'HEAD'], capture_output=True, timeout=60).returncode):
        raise eph.Refused('publication receipt remote head read-back differs')
    eph.record_publication(root, name, receipt, workspace)
    # Only a read-back-verified publication starts (or joins) the PR's run:
    # the job's own receipt is a claim, the forge read above is the evidence.
    from . import code_change
    code_change.opened(root, {**rec, 'pr': receipt['pr'], 'head': receipt['head']})
    return 'publication recorded' + _delta_note(delta)


def _merge_branch(root, name, rec, receipt, *, api=None):
    """Record a branch checkpoint apart from any PR binding (aegis-b3d9).

    The job's claim is not evidence: Git reads back the origin branch at the
    receipt head, and that head must be the checkout's HEAD or its ancestor."""
    from . import pr_preflight as preflight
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
    ref = f"refs/heads/{receipt['branch']}"
    remote = preflight.git(workspace, 'ls-remote', '--heads', 'origin', ref).split()
    delta = None
    if remote != [receipt['head'], ref]:
        # The job pushed again after its receipt (a docs commit after the tested
        # fix): bind the re-read remote head and state the delta, or refuse
        # naming both heads.
        published = remote[0] if len(remote) == 2 and remote[1] == ref else None
        delta = head_delta(workspace, receipt['head'], published)
        if delta is None:
            raise _stale('branch checkpoint', receipt['head'], published)
        checkpoint = {**checkpoint, 'head': delta['published_head'],
                      'tested_head': receipt['head'],
                      'delta': {k: delta[k] for k in ('delta_commits', 'delta_files', 'docs_only')}}
        if rec.get('branch_checkpoint') == checkpoint:
            return None
    elif (preflight.git(workspace, 'rev-parse', 'HEAD') != receipt['head']
            and subprocess.run(['git', '-C', workspace, 'merge-base', '--is-ancestor',
                                receipt['head'], 'HEAD'], capture_output=True, timeout=60).returncode):
        raise eph.Refused('branch checkpoint is not in the job checkout history')
    eph.record_branch_checkpoint(root, name, checkpoint, workspace)
    return f"branch checkpoint recorded: {receipt['branch']} at {checkpoint['head']}" + _delta_note(delta)
