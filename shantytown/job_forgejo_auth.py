"""Resolve job credentials before isolation from a non-secret launch line."""
from __future__ import annotations

import argparse
import os
import json
from pathlib import Path
import shlex
import subprocess
import sys

from . import account_auth, config
from .forgejo import parse_remote
from .deployment_values import FORGE_KEYS


AUTH_KEYS = ('SHANTY_FORGE_TOKEN', 'SHANTY_FORGE_AUTH_ERROR')


def protected_environment(spec):
    """Resolve as the admitted controller, never with the launcher's root authority."""
    import pwd
    try:
        if os.getuid() == spec['controller_uid']:
            env = environment(spec['controller_root'], dict(
                workspace=spec['request'].get('checkout') or spec['workspace'],
                repo=spec['request'].get('repo')))
            return {k: v for k, v in env.items() if k in AUTH_KEYS}
        controller = pwd.getpwuid(spec['controller_uid'])
        result = subprocess.run(
            [sys.executable, '-m', 'shantytown.job_forgejo_auth', '--resolve',
             '--root', spec['controller_root'], '--workspace',
             spec['request'].get('checkout') or spec['workspace'],
             '--repo', spec['request'].get('repo') or ''],
            user=controller.pw_uid, group=controller.pw_gid, extra_groups=[],
            env={'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': controller.pw_dir},
            cwd=controller.pw_dir, capture_output=True, text=True, timeout=40, check=False)
        if result.returncode or len(result.stdout) > 2 * 1024 * 1024:
            raise ValueError('resolver unavailable')
        env = json.loads(result.stdout)
        if not isinstance(env, dict) or set(env) - set(AUTH_KEYS):
            raise ValueError('invalid resolver response')
        return env
    except (OSError, KeyError, ValueError, subprocess.SubprocessError):
        return {'SHANTY_FORGE_AUTH_ERROR': '1'}


def environment(root, rec, *, environ=None, run=subprocess.run):
    env = dict(os.environ if environ is None else environ)
    # A job cannot borrow a controller's credential or a previous job's failure.
    for suffix in ('TOKEN', 'TOKEN_FILE', 'AUTH_ERROR'):
        for key in FORGE_KEYS[suffix]:
            env.pop(key, None)
    try:
        cfg = config.load(root)
        ref = cfg.ephemeral.forge_token_ref
        if not ref or not rec.get('repo'):
            return env
        result = run(['git', '-C', rec['workspace'], 'remote', 'get-url', 'origin'],
                     capture_output=True, text=True, timeout=15, check=False)
        remote = parse_remote(result.stdout) if result.returncode == 0 else None
        if remote is None or remote[0].lower() == 'github.com':
            return env
        if '/'.join(remote[1:]) != rec['repo']:
            return env
        # The PR transport owns origin-host/alias validation, including redirects.
        from .pr_preflight import ForgejoAPI
        ForgejoAPI(remote[0], environ={**env, **cfg.env})
        value = account_auth.resolve_reference(ref, run=run, environ=environ, root=root).rstrip('\r\n')
        if not value or any(c in value for c in '\r\n\0'):
            raise ValueError('invalid token')
        env['SHANTY_FORGE_TOKEN'] = value
    except (OSError, ValueError, subprocess.SubprocessError):
        # Keep the coding job available, but every PR reader refuses explicitly.
        env['SHANTY_FORGE_AUTH_ERROR'] = '1'
    return env


def wrap(card, launch, root, *, isolate=False):
    from .ephemeral import is_ephemeral_name
    if root is None or not is_ephemeral_name(card.name):
        if isolate:
            from .isolated_launch import wrap as isolated_wrap
            return isolated_wrap(card, launch, root)
        return launch
    if isolate:
        return shlex.join([sys.executable, '-m', 'shantytown.job_forgejo_auth',
                           '--root', str(Path(root).resolve()), '--name', card.name,
                           '--isolate', '--command', launch])
    resolver = shlex.join([sys.executable, '-m', 'shantytown.job_forgejo_auth',
                           '--root', str(Path(root).resolve()), '--name', card.name,
                           '--token-only'])
    # The isolated identity may not read the controller's ledger, package or
    # interpreter. Resolve in shell so even Python startup can fail.
    # Capture only a token, never executable shell text or secret argv.
    cleared = shlex.join(['unset', *(key for suffix in ('TOKEN', 'TOKEN_FILE', 'AUTH_ERROR')
                                      for key in FORGE_KEYS[suffix])])
    return (
        cleared + '; '
        'export SHANTY_FORGE_AUTH_ERROR=1; '
        f'if shanty_job_token=$({resolver} 2>/dev/null); then '
        'unset SHANTY_FORGE_AUTH_ERROR; '
        'if [ -n "$shanty_job_token" ]; then '
        'export SHANTY_FORGE_TOKEN="$shanty_job_token"; fi; fi; '
        'unset shanty_job_token; '
        # The interactive shell must retain job control: replacing it with sh
        # leaves sh in the foreground and tmux refuses agent startup delivery.
        + launch)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True)
    parser.add_argument('--name')
    parser.add_argument('--resolve', action='store_true')
    parser.add_argument('--isolate', action='store_true')
    parser.add_argument('--workspace')
    parser.add_argument('--repo')
    parser.add_argument('--command')
    parser.add_argument('--token-only', action='store_true')
    args = parser.parse_args(argv)
    if args.resolve:
        env = environment(args.root, dict(workspace=args.workspace, repo=args.repo))
        print(json.dumps({k: v for k, v in env.items() if k in AUTH_KEYS}))
        return
    try:
        from .ephemeral import read
        rec = read(args.root, args.name)
        if not isinstance(rec, dict) or rec.get('name') != args.name:
            raise ValueError('job launch record unavailable')
        env = dict(os.environ)
        for suffix in ('TOKEN', 'TOKEN_FILE', 'AUTH_ERROR'):
            for key in FORGE_KEYS[suffix]:
                env.pop(key, None)
        env.update(protected_environment(dict(
            controller_uid=os.getuid(), controller_root=args.root,
            workspace=rec['workspace'], request=rec)))
    except Exception:
        # Credential discovery is optional; never let its diagnostics expose a
        # credential or turn an unavailable ledger into a failed agent launch.
        env = dict(os.environ)
        for suffix in ('TOKEN', 'TOKEN_FILE', 'AUTH_ERROR'):
            for key in FORGE_KEYS[suffix]:
                env.pop(key, None)
        env['SHANTY_FORGE_AUTH_ERROR'] = '1'
    if args.token_only:
        if env.get('SHANTY_FORGE_AUTH_ERROR'):
            return 1
        print(env.get('SHANTY_FORGE_TOKEN', ''), end='')
        return 0
    if args.isolate:
        from .isolated_launch import execute
        from .protocols import Agent
        return execute(Agent(name=args.name), args.command, env)
    os.execve('/bin/sh', ['/bin/sh', '-c', args.command], env)


if __name__ == '__main__':
    sys.exit(main())
