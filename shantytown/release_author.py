"""Narrow release-author evidence for the guarded merge (aegis-mecge2 c408)."""
import ast
import json
import re
import tomllib
from pathlib import PurePosixPath

DEFAULT_BOTS = ("github-actions[bot]", "release-please[bot]", "release-plz[bot]")
VERSION = re.compile(r'(?<![\w.])\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?(?![\w.])')


def release_branch(pr):
    """Generated release namespace, reserved even while its lane is paused.

    This is a conservative exclusion, not a grant of release authority.
    Enrollment, quiet windows and publication admission stay with that lane.
    """
    branch = (pr.get('head') or {}).get('ref')
    return isinstance(branch, str) and branch.startswith(('release-please--', 'release-plz-'))


def release_identity(pr, repo, bots=DEFAULT_BOTS):
    """A configured bot on a generated branch of the target itself, never a fork."""
    user, head, base = (pr.get(k) or {} for k in ('user', 'head', 'base'))
    return (user.get('type') == 'Bot' and user.get('login') in bots
            and isinstance(repo, str) and '/' in repo
            and (head.get('repo') or {}).get('full_name') == repo
            and (base.get('repo') or {}).get('full_name') == repo
            and isinstance(head.get('ref'), str)
            and bool(re.fullmatch(r'(?:release-please--[\w./-]+|release-plz-[\w.-]+)', head['ref'])))


def release_contents(pr, files, repo, gh):
    """Read metadata at immutable commits, including the lockfile's manifest."""
    import base64
    from urllib.parse import quote

    if (not isinstance(files, list) or not files or len(files) >= 100
            or type(pr.get('changed_files')) is not int or len(files) != pr['changed_files']):
        raise ValueError("release file inventory is incomplete")
    refs = {side: (pr.get(side) or {}).get('sha') for side in ('base', 'head')}
    if not all(isinstance(sha, str) and re.fullmatch(r'[0-9a-f]{40}', sha)
               for sha in refs.values()):
        raise ValueError("release metadata commit is missing")
    # PR patches compare against the merge base, not today's base branch tip.
    # Reading the tip can hide a dependency edit already present on that branch.
    comparison = gh(f"repos/{repo}/compare/{refs['base']}...{refs['head']}")
    refs['base'] = comparison['merge_base_commit']['sha']
    cache = {}

    def read(path, sha):
        key = (path, sha)
        if key not in cache:
            if not re.fullmatch(r"[0-9a-f]{40}", sha or ""):
                raise ValueError("release metadata commit is missing")
            data = gh(f"repos/{repo}/contents/{quote(path, safe='/')}?ref={sha}")
            if data.get('type') != 'file' or data.get('encoding') != 'base64':
                raise ValueError("release metadata contents are incomplete")
            cache[key] = base64.b64decode(data['content']).decode('utf-8')
        return cache[key]

    result = []
    for original in files:
        f = dict(original)
        path = PurePosixPath(f['filename'])
        if path.name != 'CHANGELOG.md':
            for side in ('base', 'head'):
                f[side + '_content'] = read(str(path), refs[side])
            manifest = {'Cargo.lock': 'Cargo.toml', 'uv.lock': 'pyproject.toml',
                        'package-lock.json': 'package.json'}.get(path.name)
            if manifest:
                f['release_manifest'] = {
                    side: read(str(path.with_name(manifest)), refs[side])
                    for side in ('base', 'head')}
        result.append(f)
    return result


def _json_document(source):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON metadata key")
            result[key] = value
        return result
    return json.loads(source, object_pairs_hook=unique)


def _package(data, name):
    if name.startswith('Cargo'):
        return data['package']
    if name in {'pyproject.toml', 'uv.lock'}:
        return data['project']
    return data


def _metadata_only(f, name):
    """Mask only the released package's own fields; dependencies compare exactly.

    Line prefixes cannot distinguish project versions from dependency versions.
    Full commit-pinned documents supply the section and package identity instead.
    """
    try:
        before, after = (f[side + '_content'] for side in ('base', 'head'))
        if name == '__init__.py':
            trees = []
            for source in (before, after):
                tree = ast.parse(source)
                assignments = [node for node in tree.body if isinstance(node, ast.Assign)
                               and len(node.targets) == 1
                               and isinstance(node.targets[0], ast.Name)
                               and node.targets[0].id == '__version__']
                if (len(assignments) != 1
                        or not isinstance(assignments[0].value, ast.Constant)
                        or not isinstance(assignments[0].value.value, str)
                        or not VERSION.fullmatch(assignments[0].value.value)):
                    return False
                assignments[0].value = ast.Constant(value='<version>')
                trees.append(ast.dump(tree))
            return trees[0] == trees[1]
        if name == 'version.txt':
            return all(VERSION.fullmatch(s.strip()) for s in (before, after))
        parse = _json_document if name.endswith('.json') else tomllib.loads
        old, new = parse(before), parse(after)
        if name == '.release-please-manifest.json':
            return (old.keys() == new.keys() and bool(old)
                    and all(isinstance(v, str) and VERSION.fullmatch(v)
                            for d in (old, new) for v in d.values()))
        lock = name in {'Cargo.lock', 'uv.lock', 'package-lock.json'}
        if lock:
            manifests = f['release_manifest']
            pkg_old, pkg_new = (_package(parse(manifests[side]), name)
                                for side in ('base', 'head'))
        else:
            pkg_old, pkg_new = _package(old, name), _package(new, name)
        identity = pkg_old['name']
        versions = (pkg_old['version'], pkg_new['version'])
        if (not isinstance(identity, str) or not identity
                or pkg_new['name'] != identity or versions[0] == versions[1]
                or not all(isinstance(v, str) and VERSION.fullmatch(v) for v in versions)):
            return False
        if lock:
            for document, version in zip((old, new), versions):
                if name == 'package-lock.json':
                    # Both npm lockfile formats retain root package metadata.
                    if document.get('name') != identity or document.get('version') != version:
                        return False
                    document['version'] = '<version>'
                    if 'packages' in document:
                        root = document['packages']['']
                        if root.get('name') != identity or root.get('version') != version:
                            return False
                        root['version'] = '<version>'
                else:
                    matches = [p for p in document['package'] if p.get('name') == identity]
                    if len(matches) != 1 or matches[0].get('version') != version:
                        return False
                    package = matches[0]
                    if name == 'Cargo.lock' and 'source' in package:
                        return False
                    if name == 'uv.lock' and package.get('source') not in (
                            {'editable': '.'}, {'virtual': '.'}):
                        return False
                    package['version'] = '<version>'
        else:
            pkg_old['version'] = pkg_new['version'] = '<version>'
        return old == new
    except (AttributeError, KeyError, TypeError, ValueError, SyntaxError):
        return False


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
        if name == '__init__.py' and any(not re.fullmatch(
                r'__version__ = [\"\']' + VERSION.pattern + r'[\"\'](?:\s*#.*)?', s)
                for s in removed + added):
            return False
        if name in {'Cargo.toml', 'Cargo.lock', 'pyproject.toml', 'uv.lock'} and any(
                not re.match(r'^\s*version\s*=\s*"', s) for s in removed + added):
            return False
        if (not all(VERSION.search(s) for s in removed + added)
                or [VERSION.sub('<version>', s) for s in removed]
                != [VERSION.sub('<version>', s) for s in added]):
            return False
        if not _metadata_only(f, name):
            return False
        changed_version = True
    return changed_version
