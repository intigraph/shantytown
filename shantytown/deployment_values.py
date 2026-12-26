"""Deployment values and one-release credential aliases.

Aliases are read at the boundary, so neutral values always take precedence.
"""
import logging
import os
import re
import sys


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
