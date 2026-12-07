"""Bounded in-memory reuse of identical candidate queries in one tend pass."""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from functools import wraps
import json

_SCOPE = ContextVar('tend_read_scope', default=None)
_SCAN = ContextVar('tend_candidate_scan', default=False)
_FRESH = ContextVar('tend_fresh_read', default=False)


@contextmanager
def read_scope():
    scope = {'entries': {}, 'bytes': 0, 'epoch': 0, 'parent': _SCOPE.get()}
    token = _SCOPE.set(scope)
    try:
        yield
    finally:
        scope['entries'].clear()
        _SCOPE.reset(token)


def scoped_pass(function):
    @wraps(function)
    def run(*args, **kwargs):
        with read_scope():
            return function(*args, **kwargs)
    return run


@contextmanager
def candidate_scan():
    token = _SCAN.set(True)
    try:
        yield
    finally:
        _SCAN.reset(token)


@contextmanager
def fresh_reads():
    token = _FRESH.set(True)
    try:
        yield
    finally:
        _FRESH.reset(token)


def invalidate():
    scope = _SCOPE.get()
    while scope is not None:
        scope['entries'].clear()
        scope['bytes'] = 0
        scope['epoch'] += 1
        scope = scope['parent']


def query(proof, text, timeout, fetch):
    from .query_identity import read_headers
    from . import seeds_read_cache as cache
    scope = _SCOPE.get()
    if (scope is None or not _SCAN.get() or _FRESH.get()
            or cache.primary_reads_required() or cache._DIRECT_READS.get()
            or cache._PROJECTION.get() is not None):
        return fetch()
    # The full query includes graph, owners, fields, filters and limits. Store
    # proof and declared identity keep otherwise identical requests separate.
    key = json.dumps([vars(proof), text, timeout, read_headers()], sort_keys=True)
    entries = scope['entries']
    if key in entries:
        return deepcopy(entries[key])
    epoch = scope['epoch']
    try:
        result = fetch()
    except Exception:
        invalidate()
        raise
    size = len(key.encode()) + len(json.dumps(result).encode())
    if (epoch == scope['epoch'] and len(entries) < 64
            and scope['bytes'] + size <= 1024 * 1024):
        entries[key] = deepcopy(result)
        scope['bytes'] += size
    return result
