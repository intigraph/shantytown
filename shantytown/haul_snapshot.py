"""Reuse certified active-item fields; dependency readiness is checked separately."""
from copy import deepcopy
import hashlib
import json
import os
from urllib.request import urlopen

from . import seeds_read_cache as cache


def _validate(rows):
    if (not isinstance(rows, list) or len(rows) >= 10000
            or not all(isinstance(row, dict) and isinstance(row.get('id'), str)
                       and row['id'] and row.get('status') == 'in_progress'
                       for row in rows)):
        raise ValueError('invalid haul active snapshot')
    return rows


def read(proof, owner, timeout, fetch):
    """One fresh watermark on hits, with the same expiry as inbox snapshots.

    Only complete owner projections are published. Gates stay outside this cache:
    a dependency or external wait may become eligible without an item revision.
    Refused or unreadable watermark observations never authorize old rows.
    """
    if os.environ.get('ST_SEEDS_READ_CACHE') == '0':
        return fetch()
    from .seeds_push_read import serves
    if serves(proof.quipu_url, proof.graph):
        return _validate(fetch())
    server = proof.quipu_url
    before = cache._watermark_once(server, timeout, urlopen)
    identity = ['haul-active-v1', server, proof.graph, owner,
                {k: v for k, v in sorted(os.environ.items()) if k.startswith('ST_')}]
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    directory = path = None
    try:
        directory = cache._directory()
        path = directory / ('read-' + key + '.json')
        hit = cache._cached(path, before, _validate)
        if hit is not None:
            return deepcopy(hit)
    except (OSError, ValueError):
        pass
    result = _validate(fetch())
    after = cache._watermark_once(server, timeout, urlopen)
    if before != after:
        raise RuntimeError('watermark moved during haul active read')
    if directory is not None and path is not None:
        try:
            with cache._locked(directory, key):
                cache._publish(directory, path, after, result)
        except (OSError, ValueError):
            pass
    return result
