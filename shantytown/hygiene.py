"""Read-only repository sweep; remote reachability is explicitly last-fetch evidence."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Policy:
    roots: tuple[str, ...] = ()
    exemptions: tuple[str, ...] = ()
    forgejo_hosts: tuple[str, ...] = ()


def configuration(table: dict) -> Policy:
    if set(table) - {'roots', 'exemptions', 'forgejo_hosts'}:
        raise ValueError('unknown hygiene key')
    values = {}
    for key in ('roots', 'exemptions', 'forgejo_hosts'):
        value = table.get(key, [])
        if (not isinstance(value, list)
                or any(not isinstance(v, str) or not v.strip() for v in value)):
            raise ValueError(f'hygiene.{key} must be a list of nonempty strings')
        values[key] = tuple(value)
    if any(not re.fullmatch(r'[A-Za-z0-9.-]+', host) for host in values['forgejo_hosts']):
        raise ValueError('hygiene.forgejo_hosts must contain hostnames without URLs or ports')
    values['forgejo_hosts'] = tuple(host.lower() for host in values['forgejo_hosts'])
    return Policy(**values)


class Unknown(RuntimeError):
    pass


def git(path: Path, *args: str, allowed=(0,)) -> str:
    try:
        result = subprocess.run(['git', '-C', str(path), *args], capture_output=True,
                                timeout=15, env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0'})
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Unknown(f'git {args[0]} unavailable') from error
    if result.returncode not in allowed:
        # Git errors may contain credential-bearing URLs. Report the operation only.
        raise Unknown(f'git {args[0]} failed (exit {result.returncode})')
    return os.fsdecode(result.stdout)


def remote_host(url: str) -> str | None:
    if '://' in url:
        try:
            return urlsplit(url).hostname
        except ValueError:
            return None
    match = re.match(r'(?:[^/@:]+@)?([^/:]+):[^/].*', url)
    return match[1].lower() if match else None


def exempt(path: Path, policy: Policy) -> bool:
    return any(fnmatchcase(path.as_posix(), pattern) for pattern in policy.exemptions)


def last_fetch(repo: Path) -> str:
    location = git(repo, 'rev-parse', '--git-path', 'FETCH_HEAD').strip()
    path = Path(location)
    if not path.is_absolute():
        path = repo / path
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
    except FileNotFoundError:
        return 'UNKNOWN (FETCH_HEAD missing)'
    except OSError as error:
        raise Unknown('FETCH_HEAD unreadable') from error


def inspect_repo(repo: Path, policy: Policy) -> list[dict]:
    rows = []

    def finding(kind, path=repo, **details):
        rows.append({'path': str(path), 'kind': kind, **details})

    try:
        remotes = git(repo, 'remote').splitlines()
        if not remotes:
            finding('no_remote')
        elif not policy.forgejo_hosts:
            finding('unknown', detail='hygiene.forgejo_hosts is not configured')
        else:
            hosts = []
            for name in remotes:
                # Include all push URLs: a fetch mirror alone does not store local work.
                urls = git(repo, 'remote', 'get-url', '--push', '--all', name).splitlines()
                hosts.extend(remote_host(url) for url in urls)
            if not any(host in policy.forgejo_hosts for host in hosts):
                finding('no_forgejo_remote')
        records = iter(git(repo, 'status', '--porcelain=v1', '-z', '--untracked-files=all').split('\0'))
        for record in records:
            if not record:
                continue
            code, name = record[:2], record[3:]
            names = [name]
            if 'R' in code or 'C' in code:
                names.append(next(records))
            for name in names:
                path = repo / name
                if not exempt(path, policy):
                    finding('untracked' if code == '??' else 'modified', path)
        # An unborn branch has no commits; other failures must stay UNKNOWN.
        head = git(repo, 'rev-parse', '--verify', '-q', 'HEAD', allowed=(0, 1)).strip()
        branches = git(repo, 'for-each-ref', '--format=%(refname)', 'refs/heads').splitlines()
        tips = [*branches, *(['HEAD'] if head else [])]
        if tips:
            count = int(git(repo, 'rev-list', '--count', *tips, '--not', '--remotes').strip())
            if count:
                finding('unpushed', count=count, as_of_last_fetch=last_fetch(repo))
    except (Unknown, ValueError, StopIteration) as error:
        finding('unknown', detail=str(error) or 'malformed git status')
    return rows


def git_marker(path: Path) -> bool:
    marker = path / '.git'
    if marker.is_file():
        return True
    if marker.is_dir():
        # An empty directory is not Git metadata (some sandboxes project these).
        return next(marker.iterdir(), None) is not None
    return False


def sweep(paths, policy: Policy, *, max_entries=100000) -> dict:
    rows, seen, repositories = [], set(), set()
    pending = [Path(os.path.abspath(Path(p).expanduser())) for p in paths]
    entries = 0
    while pending:
        path = pending.pop()
        if path in seen or exempt(path, policy):
            continue
        seen.add(path)
        entries += 1
        if entries > max_entries:
            rows.append({'path': str(path), 'kind': 'unknown', 'detail': 'scan entry limit exceeded'})
            break
        try:
            if not path.exists():
                raise Unknown('path does not exist')
            directory = path if path.is_dir() else path.parent
            # Check ancestors without interpreting every git failure as "no git".
            ancestor = next((p for p in (directory, *directory.parents)
                             if git_marker(p)), None)
            if ancestor is not None:
                repo = Path(git(directory, 'rev-parse', '--show-toplevel').strip())
                if repo not in repositories:
                    repositories.add(repo)
                    rows.extend(inspect_repo(repo, policy))
                if path.is_dir() and not path.is_symlink():
                    pending.extend(child for child in path.iterdir()
                                   if child.name != '.git' and child.is_dir() and not child.is_symlink())
                continue
            if path.is_symlink() or not path.is_dir():
                rows.append({'path': str(path), 'kind': 'no_git'})
                continue
            children = list(path.iterdir())
            if not children:
                rows.append({'path': str(path), 'kind': 'no_git'})
            pending.extend(children)
        except (OSError, Unknown) as error:
            rows.append({'path': str(path), 'kind': 'unknown', 'detail': str(error)})
    rows.sort(key=lambda row: (row['path'], row['kind']))
    return {'exit_code': 3 if any(r['kind'] == 'unknown' for r in rows) else 2 if rows else 0,
            'repositories': len(repositories), 'findings': rows}


def command(args, registry=None) -> int:
    from .config import ConfigError, load
    if getattr(args, 'storage', None) is not None:
        # Fleet storage lifecycle (aegis-wye3 D1): no new verb, a hygiene mode.
        from . import config, fleet_storage
        cfg, _err = config.load_or_default(Path(args.root))
        return fleet_storage.main(args.storage, root=str(args.root), policy=cfg.ephemeral)
    from .answer import CouldNotLook, PartialAnswer
    try:
        policy = load(args.root).hygiene
        paths = args.paths
        if not paths:
            paths = list(policy.roots)
            if not paths:
                paths = [str(Path(args.root).parent)]
            if registry is not None:
                paths.extend(agent.workspace for agent in registry.all().exact() if agent.workspace)
        result = sweep(paths, policy)
    except (ConfigError, OSError, LookupError, ValueError, CouldNotLook, PartialAnswer) as error:
        result = {'exit_code': 3, 'repositories': 0,
                  'findings': [{'path': str(args.root), 'kind': 'unknown', 'detail': str(error)}]}
    if getattr(args, 'metrics', None):
        import socket
        import sys
        from .peer_watch import write_metrics
        try:
            write_metrics(args.metrics, metrics(result, socket.gethostname()))
        except OSError as error:
            print(f"hygiene: UNKNOWN writing metrics: {error}", file=sys.stderr)
            result['exit_code'] = 3
    if args.json:
        print(json.dumps(result, ensure_ascii=True))
    else:
        for row in result['findings']:
            details = ''
            if row['kind'] == 'unpushed':
                details = f" ({row['count']} commits; as of last fetch {row['as_of_last_fetch']})"
            elif 'detail' in row:
                details = ': ' + row['detail']
            print(f"{row['kind']}: {json.dumps(row['path'], ensure_ascii=True)}{details}")
        print(f"hygiene: {len(result['findings'])} findings; {result['repositories']} repositories")
    return result['exit_code']


def metrics(result: dict, host: str) -> str:
    kinds = ('no_git', 'no_remote', 'no_forgejo_remote', 'modified',
             'untracked', 'unpushed', 'unknown')
    paths = {kind: set() for kind in kinds}
    for row in result['findings']:
        paths[row['kind']].add(row['path'])
    return '# TYPE aegis_unpushed_paths gauge\n' + ''.join(
        f'aegis_unpushed_paths{{host={json.dumps(host)},kind="{kind}"}} {len(paths[kind])}\n'
        for kind in kinds)
