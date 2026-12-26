"""Two-tree review evidence from controller-bound commit objects."""
import os
from pathlib import Path
import subprocess
import tempfile
import time

from . import ephemeral as eph, forge_lifecycle, pr_events, pr_preflight
from .job_reads import bounded_output

LIMIT = pr_preflight.DIFF_LIMIT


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
            heads[head] = min(when, heads.get(head, when))
    return heads


def compare(rec, info, old, new, *, root):
    main = info['base'].get('sha')
    if info['base'].get('ref') != 'main' or not eph._SHA.fullmatch(main or ''):
        raise eph.Refused('PR main identity unproved')
    prior = earlier_heads(rec, root)
    if new == rec.get('head') and new in (info['head']['sha'], rec.get('observed_pr_head')):
        cutoff = rec.get('spawned_at')
    elif new in prior:
        cutoff = prior[new]
    else:
        raise eph.Refused('NEW is not a verified head of this PR')
    known_old = old in prior and prior[old] < cutoff
    try:
        with tempfile.TemporaryDirectory() as directory:
            return render(rec, directory, old, new, main, known_old)
    except (OSError, UnicodeError, subprocess.SubprocessError, pr_preflight.Refused):
        raise eph.Refused('PR delta unavailable; response UNKNOWN') from None


def render(rec, directory, old, new, main, known_old):
    # A bare repository keeps remerge scratch objects and attributes separate
    # from the job. Do not inherit a worktree's drivers, refs or replacements.
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_TERMINAL_PROMPT='0', GIT_NO_REPLACE_OBJECTS='1')
    deadline = time.monotonic() + 60

    def git(*args, allow_failure=False):
        code, data, _ = bounded_output(
            ['git', '-c', 'core.hooksPath=/dev/null', *args], deadline,
            'PR delta', LIMIT, cwd=directory, env=env)
        if code and not allow_failure:
            raise eph.Refused('PR delta evidence unavailable; response UNKNOWN')
        return None if code else data.decode('utf-8')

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
    missing = [sha for sha in proven if git('cat-file', '-e', sha, allow_failure=True) is None]
    if missing:
        git('fetch', '--quiet', '--no-tags', '--no-recurse-submodules', '--', remote, *missing)
    if (git('cat-file', '-t', old, allow_failure=True) != 'commit\n'
            or not known_old and git('merge-base', '--is-ancestor', old, new, allow_failure=True) is None):
        raise eph.Refused('OLD is not an ancestor or earlier head of this PR')

    common = git('merge-base', '--all', main, new).splitlines()
    options = ('--no-ext-diff', '--no-textconv', '--no-color')
    parts = [
        ('Files', git('diff', *options, '--name-status', old, new, '--')),
        ('Incoming main commits', git('log', '--format=%H %s', *common, '^' + old, '--')),
        ('Merge resolutions', git('log', *options, '--merges', '--remerge-diff', '-p',
                                  '--format=%H %s', new, '^' + old, '^' + main, '--')),
        ('Patch', git('diff', *options, old, new, '--')),
    ]
    result = f'{old}..{new}\n' + ''.join(f'\n## {title}\n{text}' for title, text in parts)
    if len(result.encode()) > LIMIT:
        raise eph.Refused('forge diff exceeds read bound; response UNKNOWN')
    return result
