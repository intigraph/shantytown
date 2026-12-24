"""Deployment values and one-release credential aliases.

Aliases are read at the boundary, so neutral values always take precedence.
"""
import logging
import os


def deprecated(old, new):
    logging.getLogger(__name__).warning("%s is deprecated; use %s", old, new)


FORGE_KEYS = {
    'URL': ('SHANTY_FORGE_URL', 'SHANTY_FORGEJO_URL'),
    'TOKEN': ('SHANTY_FORGE_TOKEN', 'SHANTY_FORGEJO_TOKEN'),
    'TOKEN_FILE': ('SHANTY_FORGE_TOKEN_FILE', 'SHANTY_FORGEJO_TOKEN_FILE'),
    'AUTH_ERROR': ('SHANTY_FORGE_AUTH_ERROR', 'SHANTY_FORGEJO_AUTH_ERROR'),
    'HOST_ALIASES': ('SHANTY_FORGE_HOST_ALIASES', 'SHANTY_FORGEJO_HOST_ALIASES'),
}


def forge_value(suffix, environ=None):
    env = os.environ if environ is None else environ
    key, old = FORGE_KEYS[suffix]
    if old in env:
        deprecated(old, key)
    return env.get(key, env.get(old, ''))


def ontology_base(root=None):
    from .deployment import deployment_default
    return (deployment_default(root or os.environ.get('SHANTY_ROOT'), 'SHANTY_ONTO_NS')
            or 'http://shantytown.example/ontology/')


FLEET_SCRIPTS_ENV = 'SHANTY_FLEET_SCRIPTS'


def fleet_scripts_dir(environ=None):
    """The deployment's script checkout (holds scripts/...), or None when unset.

    Its location used to be built in under one deployment's own directory name.
    It is now named by SHANTY_FLEET_SCRIPTS, an absolute path; there is no
    default, so each consumer says what it does without the helpers. A relative
    value raises ValueError: it would resolve against whatever cwd the caller
    happened to run in.
    """
    env = os.environ if environ is None else environ
    value = (env.get(FLEET_SCRIPTS_ENV) or '').strip()
    if not value:
        return None
    from pathlib import Path
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError(f'{FLEET_SCRIPTS_ENV} must be an absolute path')
    return path
