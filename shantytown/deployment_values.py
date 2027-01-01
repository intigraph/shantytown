"""Deployment values and one-release credential aliases.

Aliases are read at the boundary, so neutral values always take precedence.
"""
import logging
import os
from pathlib import Path
import re
import sys


def deprecated(old, new):
    logging.getLogger(__name__).warning("%s is deprecated; use %s", old, new)


_deprecated_noticed = set()


def deprecated_once(old, new):
    """deprecated(), said once per process: a drain reads these values in a loop."""
    if old not in _deprecated_noticed:
        _deprecated_noticed.add(old)
        deprecated(old, new)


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


def fleet_script(name, former):
    """Path of one helper in the deployment's own script checkout.

    SHANTY_FLEET_SCRIPTS names the checkout. While it is unset, `former` (the
    caller's built-in path) is used as before, whether or not the helper is
    there: each caller already refuses a missing one in its own words.
    A setting that does not lead to the helper raises ValueError. Falling back
    then would run an old copy of a policy the operator believes was replaced.
    """
    from .deployment import deployment_default
    declared = deployment_default(os.environ.get('SHANTY_ROOT'), FLEET_SCRIPTS_ENV)
    if declared is None:
        # os.path, not Path: Path.is_file raises on a folder it may not search.
        if os.path.isfile(former):
            folder = former.parents[len(Path(name).parts) - 1]
            deprecated_once(f'the built-in script folder {folder}', FLEET_SCRIPTS_ENV)
        return former
    path = Path(declared) / name
    if not path.is_absolute() or not os.path.isfile(path):
        raise ValueError(f'{FLEET_SCRIPTS_ENV} must be the absolute path of a folder '
                         f'that holds {name}')
    return path


_METRIC_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')


FALLBACK_METRICS_PREFIX = 'shantytown'
_prefix_notice_given = False


def metrics_prefix_status(root=None):
    """(prefix, problem): problem is None when the deployment declared a usable one.

    A value that is not a valid metric-name start falls back to the neutral
    default: a series Prometheus refuses to parse would take the whole textfile
    with it.
    """
    from .deployment import deployment_default
    value = deployment_default(root or os.environ.get('SHANTY_ROOT'), 'SHANTY_METRICS_PREFIX') or ''
    if _METRIC_NAME.fullmatch(value):
        return value, None
    return FALLBACK_METRICS_PREFIX, ('is not a valid metric name' if value else 'is not set')


def metrics_prefix_notice(problem):
    return (f'SHANTY_METRICS_PREFIX {problem}; metric series use the fallback prefix '
            f'{FALLBACK_METRICS_PREFIX!r}, so alerts and dashboards keyed on another prefix '
            'will not see them')


def metrics_prefix(root=None):
    """The first word of every Prometheus series st writes.

    A deployment's alert rules and dashboards are keyed on the series names, so
    the prefix is its value to declare (SHANTY_METRICS_PREFIX), not a name st
    picks for everyone. Falling back says so once per process on stderr: the
    prefix used to be built in, and a deployment that never declared it would
    otherwise see every series renamed and its alerts go blind without a word.
    """
    global _prefix_notice_given
    prefix, problem = metrics_prefix_status(root)
    if problem and not _prefix_notice_given:
        _prefix_notice_given = True
        print('st: ' + metrics_prefix_notice(problem), file=sys.stderr)
    return prefix
