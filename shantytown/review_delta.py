"""Two-tree review evidence from controller-bound commit objects."""
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time

from . import ephemeral as eph, forge_lifecycle, pr_events, pr_preflight
from .job_reads import bounded_output

LIMIT = pr_preflight.DIFF_LIMIT
PART_SIZE = 16000
FETCH_LIMIT = 64 * 1024 * 1024


def escape_controls(text):
    return re.sub(r'[\x00-\x08\x0b-\x1f\x7f-\x9f]',
                  lambda m: f'\\x{ord(m[0]):02x}', text)


def fetch(directory, env, deadline, remote, missing):
    # Set the inherited limit before Git can start helpers, without running
    # Python in preexec_fn in a potentially threaded controller. Keep even
    # small transfers packed so loose objects cannot each use the allowance.
    setup = (
        'import os, resource, signal, sys\n'
        'size = int(sys.argv[1])\n'
        'resource.setrlimit(resource.RLIMIT_FSIZE, (size, size))\n'
        'signal.signal(signal.SIGXFSZ, signal.SIG_DFL)\n'
        'os.execvp("git", sys.argv[2:])'
    )
    argv = [sys.executable, '-I', '-S', '-c', setup, str(FETCH_LIMIT),
            'git', '-c', 'core.hooksPath=/dev/null', '-c', 'fetch.unpackLimit=1',
            'fetch', '--quiet', '--no-tags', '--no-recurse-submodules',
            '--no-auto-maintenance', '--', remote, *missing]
    with subprocess.Popen(argv, cwd=directory, env=env, start_new_session=True,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as child:
        try:
            if child.wait(timeout=deadline - time.monotonic()):
                raise eph.Refused('PR delta fetch failed; response UNKNOWN')
        finally:
            if child.returncode != 0:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def earlier_heads(rec, root):
    if root is None or not rec.get('spawned_at'):
        return {}
    target = pr_events.scope(rec)
    heads = {}
    for row in eph.review_records(root, set(), {target}):
        # The archive filter does not filter hot ledger rows.
        if (row.get('job') != 'review' or row.get('repo') != rec['repo']
                or row.get('pr') != rec['pr'] or pr_events.scope(row) != target):
            continue
        when = row.get('spawned_at')
        if not when or when >= rec['spawned_at']:
            continue
        # A requested launch SHA by itself is no proof it ever headed the PR.
        head = row.get('observed_pr_head')
        if head and eph._SHA.fullmatch(head):
            # A force-push can restore a head after another verified head.
            first, last = heads.get(head, (when, when))
            heads[head] = min(first, when), max(last, when)
    return heads


def compare(rec, info, old, new, *, root, part=0):
    main = info['base'].get('sha')
    if info['base'].get('ref') != 'main' or not eph._SHA.fullmatch(main or ''):
        raise eph.Refused('PR main identity unproved')
    prior = earlier_heads(rec, root)
    if new == rec.get('head') and new in (info['head']['sha'], rec.get('observed_pr_head')):
        cutoff = rec.get('spawned_at')
    elif new in prior:
        _, cutoff = prior[new]
    else:
        raise eph.Refused('NEW is not a verified head of this PR')
    known_old = old in prior and prior[old][0] < cutoff
    try:
        result = comparison(rec, root, old, new, main, known_old, part)
        if not part:
            return result
        count = (len(result) + PART_SIZE - 1) // PART_SIZE
        if part > count:
            raise eph.Refused(f'PR delta has only {count} parts')
        start = (part - 1) * PART_SIZE
        page = f'Part {part}/{count} (main {main})\n' + result[start:start + PART_SIZE]
        if len(page.encode()) > LIMIT:
            raise eph.Refused('forge diff exceeds read bound; response UNKNOWN')
        return page
    except (OSError, UnicodeError, subprocess.SubprocessError, pr_preflight.Refused):
        raise eph.Refused('PR delta unavailable; response UNKNOWN') from None


def _checksum(key, data):
    digest = hashlib.sha256(json.dumps(key, separators=(',', ':')).encode())
    digest.update(data)
    return digest.hexdigest()


def comparison(rec, root, old, new, main, known_old, part):
    # Separate CLI invocations share a bounded set of controller-owned slots.
    # A collision costs a render. Never reuse an earlier-head exception when
    # OLD now requires ancestry proof.
    if root is not None:
        slot = hashlib.sha256(rec['name'].encode()).hexdigest()[0]
        path = Path(root) / 'review-deltas' / slot
        key = [1, rec['name'], rec.get('spawned_at'), *pr_events.scope(rec),
               str(rec.get('worktree_of') or rec.get('checkout')), old, new, main, known_old]
        if part:
            try:
                with eph._open_record(root, path) as (stream, meta):
                    eph._trusted_file(meta)
                    # JSON escapes can expand a byte to six ASCII characters.
                    if meta.st_size <= 6 * LIMIT + 8192:
                        cached = json.load(stream)
                        if isinstance(cached, dict) and cached.get('key') == key:
                            result = cached.get('result')
                            if isinstance(result, str):
                                data = result.encode()
                                if (len(data) <= LIMIT
                                        and cached.get('sha256') == _checksum(key, data)):
                                    return result
            except (FileNotFoundError, ValueError, RecursionError):
                pass
    with tempfile.TemporaryDirectory() as directory:
        result = render(rec, directory, old, new, main, known_old)
    if root is not None and (part or len(result) > PART_SIZE):
        checksum = _checksum(key, result.encode())
        eph._write_record(root, path, dict(key=key, result=result, sha256=checksum))
    return result


def render(rec, directory, old, new, main, known_old):
    # A bare repository keeps remerge scratch objects and attributes separate
    # from the job. Do not inherit a worktree's drivers, refs or replacements.
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_TERMINAL_PROMPT='0', GIT_NO_REPLACE_OBJECTS='1')
    deadline = time.monotonic() + 60

    def git(*args, allow_exit_one=False):
        code, data, _ = bounded_output(
            ['git', '-c', 'core.hooksPath=/dev/null', *args], deadline,
            'PR delta', LIMIT, cwd=directory, env=env)
        if allow_exit_one and code == 1:
            return None
        if code:
            raise eph.Refused('PR delta evidence unavailable; response UNKNOWN')
        return data.decode('utf-8')

    git('init', '--bare', '--quiet')
    api = forge_lifecycle.api(rec, None)
    shared = rec.get('worktree_of') or rec.get('checkout')
    if shared:
        remote = git('-C', str(shared), 'remote', 'get-url', 'origin').strip()
        origin = pr_preflight.parse_remote(remote)
        hosts = api.origin_hosts if api else {'github.com'}
        if (not origin or origin[0].lower() not in hosts
                or origin[1:] != tuple(rec['repo'].split('/'))
                or '://' in remote and not remote.startswith(('https://', 'ssh://', 'http://'))):
            raise eph.Refused('checkout origin does not match the job repository')
        objects = git('-C', str(shared), 'rev-parse', '--path-format=absolute',
                      '--git-path', 'objects').strip()
        (Path(directory) / 'objects/info/alternates').write_text(objects + '\n')
    else:
        base = api.base if api else 'https://github.com'
        remote = f"{base}/{rec['repo']}.git"

    # Only fetch proven heads. An ancestor must arrive through NEW's history.
    proven = [new, main] + ([old] if known_old else [])
    missing = [sha for sha in proven if git('cat-file', '-e', sha, allow_exit_one=True) is None]
    if missing:
        fetch(directory, env, deadline, remote, missing)
    if (git('cat-file', '-t', old) != 'commit\n'
            or not known_old and git('merge-base', '--is-ancestor', old, new, allow_exit_one=True) is None):
        raise eph.Refused('OLD is not an ancestor or earlier head of this PR')

    common = git('merge-base', '--all', main, new).splitlines()
    if new in common:
        raise eph.Refused('NEW is already in main; response UNKNOWN')
    options = ('--no-ext-diff', '--no-textconv', '--no-color')
    def changed(left, right):
        # Compare both sides of renames independently, including mode changes.
        names = git('diff-tree', '-r', '--no-commit-id', '--no-renames', '--name-only',
                    '-z', '--ignore-submodules=none', left, right, '--')
        return set(names.split('\0')) - {''}

    paths = changed(old, new)
    omitted = paths.copy()
    comparisons = []
    for base in common:
        against_base = changed(base, new)
        omitted.difference_update(against_base)
        # A later commit can undo a clean merge and leave OLD == NEW.
        # Restrict the extra patch to changes brought in since OLD, or
        # unchanged topic work would reappear on every linear repair.
        candidates = against_base - paths
        if candidates:
            ancestors = git('merge-base', '--all', old, base, allow_exit_one=True)
            if ancestors is not None:
                incoming_paths = set()
                for ancestor in ancestors.splitlines():
                    if ancestor != base:
                        incoming_paths.update(changed(ancestor, base))
                candidates &= incoming_paths
            if candidates:
                comparisons.append((base, candidates, against_base - candidates))
    kept = paths - omitted
    note = ''
    if omitted:
        note = f'{len(omitted)} files omitted (content and mode match every main merge base).\n'
        old_bases = git('merge-base', '--all', main, old, allow_exit_one=True)
        restored = set()
        if old_bases is None:
            note += 'OLD has no common base with main. Omitted paths: '
            restored = omitted
        else:
            for base in old_bases.splitlines():
                restored.update(omitted & changed(base, old))
            if restored:
                note += 'OLD changed, now matches main: '
        if restored:
            note += ', '.join(map(json.dumps, sorted(restored))) + '\n'

    def patch(left, selected, excluded, flags):
        if not selected:
            return ''
        specs = []
        if excluded:
            specs = [':(literal)' + name for name in sorted(selected)]
            # Even a literal file path selects descendants when the other tree
            # has a directory there. Exclude those incoming paths explicitly.
            for name in sorted(excluded):
                parent = name.rpartition('/')[0]
                while parent:
                    if parent in selected:
                        specs.append(':(exclude,literal)' + name)
                        break
                    parent = parent.rpartition('/')[0]

        return git('diff', *options, '--ignore-submodules=none', *flags, left, new, '--', *specs)

    def diff(*flags):
        text = patch(old, kept, omitted, flags)
        for base, selected, excluded in comparisons:
            text += f'\nincoming change taken back ({base}..{new})\n'
            text += patch(base, selected, excluded, flags)
        return text

    incoming = (*common, '^' + old, '--')
    total = git('rev-list', '--count', *incoming).strip()
    parts = [
        ('Files', diff('--name-status')),
        ('Incoming main commits', f'{total} total (newest 20 at most)\n'
         + git('log', '-20', '--format=%H %s', *incoming)),
        ('Merge resolutions', git('log', *options, '--merges', '--remerge-diff', '-p',
                                  '--format=%H %s', new, '^' + old, '^' + main, '--')),
        ('Patch', diff()),
    ]
    result = f'{old}..{new}\n{note}' + ''.join(
        f'\n## {title}\n{escape_controls(text)}' for title, text in parts)
    if len(result.encode()) > LIMIT:
        raise eph.Refused('forge diff exceeds read bound; response UNKNOWN')
    return result
