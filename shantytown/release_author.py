"""Narrow release-author evidence for the guarded merge (aegis-mecge2 c408)."""
import re
from pathlib import PurePosixPath

DEFAULT_BOTS = ("github-actions[bot]", "release-please[bot]", "release-plz[bot]")
VERSION = re.compile(r'(?<![\w.])\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?(?![\w.])')


def release_identity(pr, repo, bots=DEFAULT_BOTS):
    """A configured bot on a generated branch of the target itself, never a fork."""
    user, head, base = (pr.get(k) or {} for k in ('user', 'head', 'base'))
    return (user.get('type') == 'Bot' and user.get('login') in bots
            and isinstance(repo, str) and '/' in repo
            and (head.get('repo') or {}).get('full_name') == repo
            and (base.get('repo') or {}).get('full_name') == repo
            and isinstance(head.get('ref'), str)
            and bool(re.fullmatch(r'(?:release-please--[\w./-]+|release-plz-[\w.-]+)', head['ref'])))


def version_only(pr, files):
    """Missing/truncated inventories or patches never grant the bot exception.

    Version metadata may change only version tokens; changelogs may only grow.
    In particular, a release-looking branch cannot carry implementation changes.
    """
    if (not isinstance(files, list) or not files or len(files) >= 100
            or type(pr.get('changed_files')) is not int or len(files) != pr['changed_files']):
        return False
    changed_version = False
    for f in files:
        path = f.get('filename', '')
        name = PurePosixPath(path).name
        patch = f.get('patch')
        if (f.get('status') != 'modified' or not isinstance(patch, str)
                or not patch.startswith('@@') or len(patch) > 500_000):
            return False
        removed = [s[1:] for s in patch.splitlines() if s.startswith('-')]
        added = [s[1:] for s in patch.splitlines() if s.startswith('+')]
        if len(removed) != f.get('deletions') or len(added) != f.get('additions'):
            return False
        if name == 'CHANGELOG.md':
            if removed or not any(s.startswith('## ') and VERSION.search(s) for s in added):
                return False
            continue
        if name not in {'.release-please-manifest.json', 'Cargo.toml', 'Cargo.lock',
                        'pyproject.toml', 'uv.lock', 'version.txt', '__init__.py',
                        'package.json', 'package-lock.json'}:
            return False
        if name in {'package.json', 'package-lock.json'} and any(
                not re.match(r'^\s*"version"\s*:', s) for s in removed + added):
            return False
        if not removed or not added or removed == added:
            return False
        if name == '__init__.py' and any(not s.startswith('__version__ = ') for s in removed + added):
            return False
        if name in {'Cargo.toml', 'Cargo.lock', 'pyproject.toml', 'uv.lock'} and any(
                not re.match(r'^\s*version\s*=\s*"', s) for s in removed + added):
            return False
        if (not all(VERSION.search(s) for s in removed + added)
                or [VERSION.sub('<version>', s) for s in removed]
                != [VERSION.sub('<version>', s) for s in added]):
            return False
        changed_version = True
    return changed_version
