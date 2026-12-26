"""Watermark-certified inbox snapshots shared by list and stop readers."""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
import hashlib
import json
from urllib.request import urlopen
from urllib.error import HTTPError

from . import seeds_read_cache as cache

_SCOPE = ContextVar('inbox_observations', default=None)


@contextmanager
def observation():
    """One recipient observation per stop/haul, including failed observations."""
    if _SCOPE.get() is not None:
        yield
        return
    token = _SCOPE.set({})
    try:
        yield
    finally:
        _SCOPE.reset(token)


def invalidate():
    scope = _SCOPE.get()
    if scope is not None:
        scope.clear()


def read(server, graph, recipient, legacy_read, timeout, fetch, *, counted=False):
    identity = json.dumps(['inbox-snapshot-v2', server, graph, recipient, legacy_read, counted])
    scope = _SCOPE.get()
    if scope is not None and identity in scope:
        result = scope[identity]
        if isinstance(result, Exception):
            raise result
        return deepcopy(result)
    try:
        from .seeds_push_read import serves
        if serves(server, graph):
            result = _validate(fetch())
        else:
            result = _read(server, identity, timeout, fetch,
                           retry_counted=counted and scope is None)
    except Exception as error:
        unknown = RuntimeError(f'inbox snapshot UNKNOWN: {error}')
        if scope is not None:
            scope[identity] = unknown
        raise unknown from error
    if scope is not None:
        scope[identity] = deepcopy(result)
    return result


def _validate(value):
    if not isinstance(value, dict) or set(value) not in ({'legacy', 'window'}, {'legacy', 'window', 'total', 'has_more'}):
        raise ValueError('invalid inbox snapshot')
    if 'total' in value:
        if (type(value['total']) is not int or type(value['has_more']) is not bool
                or value['total'] < len(value['window'])
                or value['has_more'] != (value['total'] > len(value['window']))):
            raise ValueError('invalid counted snapshot')
    for rows in (value['legacy'], value['window']):
        if not isinstance(rows, list):
            raise ValueError('invalid inbox rows')
        for row in rows:
            if (not isinstance(row, dict) or set(row) != {'id', 'to', 'body', 'frm', 'read', 'window'}
                    or not all(isinstance(row[k], str) for k in ('id', 'to', 'body'))
                    or not row['id'] or type(row['read']) is not bool or row['read']
                    or any(row[k] is not None and not isinstance(row[k], str)
                           for k in ('frm', 'window'))):
                raise ValueError('invalid inbox message')
    return value


def _read(server, identity, timeout, fetch, *, retry_counted=False):
    # Missing freshness evidence disables reuse, never the original full read.
    # Policy/quota refusals retain their gate instead of taking another path.
    try:
        before = cache._watermark_once(server, timeout, urlopen)
    except (cache.ReadBudgetRefused, HTTPError):
        raise
    except (OSError, ValueError):
        return _validate(fetch())
    key = hashlib.sha256(identity.encode()).hexdigest()
    directory = path = None
    try:
        directory = cache._directory()
        path = directory / ('read-' + key + '.json')
        hit = cache._cached(path, before, _validate)
        if hit is not None:
            return hit
    except (OSError, ValueError):
        pass
    result = _validate(fetch())
    after = cache._watermark_once(server, timeout, urlopen)
    if retry_counted and before[0] == after[0] and before[1] < after[1]:
        # An unrelated write can race the first bounded page. Discard it
        # and require a stable interval for the replacement as well.
        before = after
        result = _validate(fetch())
        after = cache._watermark_once(server, timeout, urlopen)
    if before != after:
        raise RuntimeError('watermark moved during inbox read')
    if directory is not None and path is not None:
        try:
            with cache._locked(directory, key):
                cache._publish(directory, path, after, result)
        except (OSError, ValueError):
            pass
    return result
