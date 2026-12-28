"""Launch-time credential projection. No credential values in cards or argv.

The operator provisions the reference; this module never creates an account or
logs in. Native authentication refreshes stay in an account-specific private
profile. A secret/environment reference bootstraps that profile once, so a
later launch does not overwrite a token the harness has refreshed.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import shutil
import sys
import tempfile

from .accounts import AccountError, selected


def profile(root, account) -> Path:
    base = Path(os.environ.get('XDG_STATE_HOME', Path.home() / '.local' / 'state'))
    identity = hashlib.sha256((str(Path(root).resolve()) + '\0' + account.name
                               + '\0' + account.credential_ref).encode()).hexdigest()[:20]
    return base / 'shantytown' / 'account-profiles' / identity


def auth_name(account) -> str:
    return 'auth.json' if account.harness == 'codex' else '.credentials.json'


def available(root, account):
    if (profile(root, account) / auth_name(account)).is_file():
        return True
    kind, reference = account.credential_ref.split(':', 1)
    if kind == 'file':
        return Path(reference).is_file()
    if kind == 'env':
        return bool(os.environ.get(reference))
    command = secret_command(root)
    return (kind in {'secret', 'infisical'} and bool(command)
            and any('{reference}' in arg for arg in command)
            and shutil.which(command[0]) is not None)


def _check_directory(path):
    if path.is_symlink():
        raise AccountError('account profile must not be a symlink')
    if path.exists() and not path.is_dir():
        raise AccountError('account profile must be a directory')
    if path.exists() and hasattr(os, 'getuid') and path.stat().st_uid != os.getuid():
        raise AccountError('account profile has another owner')
    resolved = path.resolve()
    for parent in (resolved, *resolved.parents):
        if (parent / '.git').exists():
            raise AccountError('account credentials cannot be projected into a Git checkout')


@contextmanager
def _profile_lock(path):
    import fcntl
    descriptor = os.open(path / '.credential.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'a') as handle:
        os.chmod(handle.name, 0o600)
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def secret_command(root=None, environ=None):
    from .config import load
    env = os.environ if environ is None else environ
    declared = load(root).env if root is not None else {}
    command = declared.get('SHANTY_SECRET_COMMAND', env.get('SHANTY_SECRET_COMMAND'))
    return shlex.split(command) if command else []


def resolve_reference(ref, *, run=subprocess.run, environ=None, root=None):
    """Read a reference without persisting it or exposing resolver diagnostics."""
    from .accounts import validate_credential_ref
    validate_credential_ref(ref, 'credential reference')
    env = os.environ if environ is None else environ
    kind, reference = ref.split(':', 1)
    try:
        if kind == 'file':
            payload = Path(reference).read_text()
        elif kind == 'env':
            payload = env.get(reference, '')
        else:
            if kind == 'infisical':
                from .deployment_values import deprecated
                deprecated('infisical:', 'secret:')
            command = secret_command(root, environ)
            if not command or not any('{reference}' in arg for arg in command):
                raise AccountError('secret command not configured; set SHANTY_SECRET_COMMAND with {reference}')
            result = run([arg.replace('{reference}', reference) for arg in command],
                         capture_output=True, text=True, timeout=15, check=False)
            if result.returncode != 0:
                raise AccountError('account credential resolver refused the reference')
            payload = result.stdout
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise AccountError('account credential resolver is unavailable') from None
    if not payload or len(payload.encode()) > 1024 * 1024:
        raise AccountError('account credential payload is missing or too large')
    return payload


def check_profile(root, account):
    """Share initialization policy with preflight without creating a profile."""
    home = profile(root, account)
    _check_directory(home)
    destination = home / auth_name(account)
    kind, reference = account.credential_ref.split(':', 1)
    if destination.is_symlink():
        if kind != 'file' or destination.resolve() != Path(reference).resolve():
            raise AccountError('account credential projection is an unexpected symlink')
    if destination.exists() and not destination.is_file():
        raise AccountError('account credential projection must be a file')
    if not destination.is_file() and kind == 'file' and not Path(reference).is_file():
        raise AccountError('account credential file is unavailable')
    return destination


def initialize(root, account, *, run=subprocess.run, environ=None):
    """Resolve once, under a lock. Fail closed without printing resolver output."""
    env = os.environ if environ is None else environ
    home = profile(root, account)
    _check_directory(home)
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    _check_directory(home)
    os.chmod(home, 0o700)
    with _profile_lock(home):
        destination = check_profile(root, account)
        if destination.is_file():
            return home
        kind, reference = account.credential_ref.split(':', 1)
        if kind == 'file':
            source = Path(reference)
            # Preserve the operator's refresh authority; never copy into the store.
            destination.symlink_to(source.resolve())
            return home
        payload = resolve_reference(account.credential_ref, run=run, environ=env, root=root)
        # Native files are JSON objects, not API-key command-line arguments.
        if not payload or len(payload.encode()) > 1024 * 1024:
            raise AccountError('account credential payload is missing or too large')
        try:
            value = json.loads(payload)
        except (ValueError, TypeError):
            raise AccountError('account reference must contain native credential JSON') from None
        if not isinstance(value, dict) or not value:
            raise AccountError('account reference must contain native credential JSON')
        descriptor, temporary = tempfile.mkstemp(dir=home, prefix='.auth-')
        try:
            with os.fdopen(descriptor, 'w') as handle:
                json.dump(value, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, destination)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    return home


def settings_path(card, path, root, *, prepare=False):
    """A Codex settings home for THIS account; never rewrite role-shared auth."""
    if not path or root is None:
        return path
    from .config import load
    account = selected(card, load(root))
    if account is None or account.harness != 'codex':
        return path
    from . import codex
    if not card.name or Path(card.name).name != card.name or card.name in {'.', '..'}:
        raise AccountError('agent name is unsafe for an account profile')
    original = Path(path).resolve()
    home = Path(root) / 'settings' / 'accounts' / account.name / card.name
    dest = home / original.name
    if not prepare:
        return str(dest)
    if dest.is_symlink() or home.resolve() != Path(root).resolve() / home.relative_to(root):
        raise AccountError('account settings are redirected')
    home.mkdir(parents=True, exist_ok=True)

    def project(existing):
        # Refresh the role without discarding local project policy. An explicit
        # denial in either home wins over an earlier grant in the other.
        import tomllib
        text = original.read_text()
        local = tomllib.loads(existing).get("projects", {})
        if not isinstance(local, dict):
            raise AccountError("invalid account project policy")
        if not local:
            return text
        data = tomllib.loads(text)
        projects = data.setdefault("projects", {})
        if not isinstance(projects, dict):
            raise AccountError("invalid role project policy")
        for name, entry in local.items():
            inherited = projects.setdefault(name, {})
            if not isinstance(inherited, dict) or not isinstance(entry, dict):
                raise AccountError("invalid project policy")
            projects[name] = {**inherited, **entry}
            if inherited.get("trust_level", "trusted") != "trusted":
                projects[name]["trust_level"] = inherited["trust_level"]
        return codex.dumps(data, existing=text)

    codex.update_config(dest, project, create=True, private=True)
    # Credential links point outside the tracked deployment, while config and
    # managed packages continue to come from its selected settings artifact.
    for name in ('packages', 'plugins'):
        source = original.parent / name
        link = home / name
        if source.exists() and not link.exists():
            link.symlink_to(source, target_is_directory=True)
    link = home / 'auth.json'
    target = profile(root, account) / auth_name(account)
    if link.is_symlink() and link.readlink() == target:
        return str(dest)
    if link.exists() and not link.is_symlink():
        raise AccountError('account settings contain an unexpected credential file')
    if link.is_symlink():
        link.unlink()
    link.symlink_to(target)
    return str(dest)


STRIPPED_ENV = ('OPENAI_API_KEY', 'CODEX_API_KEY', 'ANTHROPIC_API_KEY',
                'CLAUDE_CODE_OAUTH_TOKEN', 'CLAUDE_CONFIG_DIR', 'CODEX_HOME')


def wrap(card, launch, root):
    if root is None:
        return launch
    from .config import load
    account = selected(card, load(root))
    if account is None:
        return launch
    prepare = shlex.join([sys.executable, '-m', 'shantytown.account_auth',
                          '--root', str(Path(root).resolve()), '--account', account.name])
    # Ambient API keys or another account's config directory must never win over
    # the selected subscription. All values here are identity/path references.
    command = [shlex.join(['unset', *STRIPPED_ENV])]
    command += [shlex.join(['export', 'SHANTY_ACCOUNT=' + account.name])]
    if account.harness == 'claude':
        command += [shlex.join(['export', 'CLAUDE_CONFIG_DIR=' + str(profile(root, account))])]
    # Keep the interactive shell's job control through account preparation too;
    # an env -> sh wrapper otherwise hides the agent from tmux's foreground check.
    return prepare + ' && { ' + '; '.join(command) + '; ' + launch + '\n}'


def main(argv=None):
    parser = argparse.ArgumentParser(description='Project a named account credential reference')
    parser.add_argument('--root', required=True)
    parser.add_argument('--account', required=True)
    args = parser.parse_args(argv)
    try:
        from .config import load
        account = load(args.root).accounts[args.account]
        initialize(args.root, account)
    except (KeyError, ValueError, OSError):
        # Resolver diagnostics and JSON parse exceptions may contain credentials.
        print('account authentication could not be established; nothing launched',
              file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
