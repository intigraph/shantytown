"""Share complete owner projections only in an explicitly stale display scope."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import inspect
import os

from .answer import Answer
from . import seeds_read_cache as cache
from .seeds_read_flight import coalesce, SharedReadFailed


_DISPLAY = ContextVar('owner_display_read', default=False)


@contextmanager
def display_reads():
    token = _DISPLAY.set(True)
    try:
        with cache.stale_ok():
            yield
    finally:
        _DISPLAY.reset(token)


_HOOK = ContextVar('owner_hook_read', default=False)


@contextmanager
def hook_reads():
    """A Stop hook's reads (n0wc): shared bounded-staleness owner projections,
    and one attempt per projection. A stop that cannot read its plate in one
    attempt reports UNKNOWN; restarting it under load is what saturates Quipu."""
    token = _HOOK.set(True)
    try:
        with display_reads():
            yield
    finally:
        _HOOK.reset(token)


# An owner read given up because the store MOVED under it (watermark or
# store change) describes that one attempt, not the store. It is never
# broadcast to waiters as a shared refusal. Store refusals (HTTP errors, 408,
# time budget) stay shared: the whole cohort would hit the same wall.
CONSISTENCY_MOVED = "consistency moved during the read"


def _shared_refusal(error) -> bool:
    return not (isinstance(error, _Incomplete)
                and CONSISTENCY_MOVED in (error.answer.caveat or ""))


def single_attempt() -> bool:
    """True inside hook_reads(): owner projections must not retry in a loop."""
    return _HOOK.get()


class _Incomplete(Exception):
    def __init__(self, answer):
        self.answer = answer


# One owner projection per stop. A Stop runs `stop_event send`, `drain`
# and `haul` as separate processes, and each asked a DIFFERENT owner shape for
# the same agent (roster capacity, agent decision, haul feed), so the shared
# cache never matched and every stop paid 2-3 projections. Inside hook_reads()
# those single-owner shapes are served from ONE canonical projection (roster
# statuses hooked/in_progress/open/blocked with revision and notes), shared
# across the hook processes for HOOK_SHARE_TTL seconds per agent and harness
# session. An incomplete canonical read is returned incomplete (UNKNOWN),
# never as a narrower answer.
HOOK_SHARE_TTL = 5.0
_CANONICAL = ContextVar('owner_hook_canonical', default=None)
_ROSTER_STATUSES = ('hooked', 'in_progress', 'open', 'blocked')
_DEFAULTS = dict(feed_owners=None, active_only=False, capacity=False, include_waits=False,
                 include_deferred=False, plate_owners=None, include_messages=False,
                 shape_reads=None, decision=False, messages_only=False,
                 include_closed=False, only_specs=False)


def _hook_session():
    env = os.environ
    for name in ('QUIPU_SESSION', 'SEEDS_SESSION', 'CLAUDE_CODE_SESSION_ID',
                 'CODEX_SESSION_ID', 'CODEX_THREAD_ID'):
        if env.get(name):
            return env[name]
    return None


def _hook_shape(agent, options, shape_type):
    """(owner, statuses, extra fields kept) for a shape served canonically, else None."""
    rest = {k: v for k, v in options.items() if k in _DEFAULTS}
    def only(**keep):
        return all(rest.get(k) == keep.get(k, d) for k, d in _DEFAULTS.items())
    shape = options.get('shape_reads')
    plain_guard = shape is None or (type(shape) is shape_type and shape.inline_roster)
    if isinstance(agent, str) and agent and (options.get('decision') or options.get('capacity')):
        if only(decision=options.get('decision'), capacity=options.get('capacity')):
            return agent, _ROSTER_STATUSES, {'revision'} if options.get('decision') else set()
    owners = options.get('plate_owners')
    if (agent is None and isinstance(owners, tuple) and len(owners) == 1 and owners[0]
            and plain_guard and (options.get('decision') or options.get('capacity'))
            and only(plate_owners=owners, decision=options.get('decision'),
                     capacity=options.get('capacity'), shape_reads=shape)):
        return owners[0], _ROSTER_STATUSES, {'revision'}
    feed = options.get('feed_owners')
    if (agent is None and isinstance(feed, tuple) and len(feed) == 1 and feed[0]
            and options.get('active_only')
            and only(feed_owners=feed, active_only=True,
                     include_waits=options.get('include_waits'))):
        return feed[0], ('in_progress',), ({'revision', 'notes'} if options.get('include_waits')
                                          else {'revision'})
    return None


_EXTRA_FIELDS = ('revision', 'notes')


def shared_owner_display(shape_type):
    def decorate(function):
        signature = inspect.signature(function)

        @wraps(function)
        def read(*args, **kwargs):
            if not _DISPLAY.get():
                return function(*args, **kwargs)
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()
            options = dict(bound.arguments)
            if _HOOK.get() and _CANONICAL.get() is None:
                served = _hook_shape(options.get('agent'), options, shape_type)
                if served is not None:
                    owner, statuses, keep = served
                    token = _CANONICAL.set(('canonical', _hook_session()))
                    try:
                        whole = read(options['proof'], None, plate_owners=(owner,),
                                     capacity=True, include_waits=True,
                                     timeout=options['timeout'])
                    finally:
                        _CANONICAL.reset(token)
                    how = 'one hook owner projection per stop; ' + whole.how
                    if not whole.complete:
                        return Answer.capped([], how=how, caveat=whole.caveat)
                    drop = [f for f in _EXTRA_FIELDS if f not in keep]
                    return Answer.complete_read(
                        [{k: v for k, v in row.items() if k not in drop}
                         for row in whole.exact() if row.get('status') in statuses], how=how)
            proof = options.pop('proof')
            shape = options.pop('shape_reads')
            # Only the fused roster guard is independent of a render's prior
            # shape observations. Arbitrary injected guards always execute.
            if shape is not None and not (type(shape) is shape_type
                    and shape.inline_roster and options.get('plate_owners') is not None):
                return function(*args, **kwargs)
            parts = ['owner-display-v1', proof.quipu_url, proof.graph,
                     {k: options[k] for k in sorted(options)},
                     {k: v for k, v in sorted(os.environ.items()) if k.startswith('ST_')}]

            def validate(value):
                if (not isinstance(value, dict) or value.get('complete') is not True
                        or not isinstance(value.get('rows'), list)
                        or not all(isinstance(row, dict) for row in value['rows'])
                        or not isinstance(value.get('how'), str) or not value['how']):
                    raise ValueError('invalid complete owner display')
                return value

            canonical = _CANONICAL.get()
            if canonical is not None:
                # Keyed by agent (in options) and harness session; the short
                # TTL scopes one share to one stop's hook processes.
                parts.append(['hook-share-v1', canonical[1]])

            def lookup():
                return cache.stale_lookup(parts, validate, owner_display=True,
                                          ttl=HOOK_SHARE_TTL if canonical is not None else None)

            hit, publish = lookup()
            if hit is None and publish is None:
                return function(*args, **kwargs)

            def fetch():
                result = function(*args, **kwargs)
                if not result.complete:
                    raise _Incomplete(result)
                return dict(complete=True, rows=result.exact(), how=result.how)

            try:
                if hit is None:
                    # A waiter gets the leader's full read timeout, and
                    # an incomplete single attempt is the leader's own answer,
                    # never a refusal broadcast to every waiting stop hook.
                    hit = coalesce(cache._directory(), parts, options['timeout'],
                                   lookup=lookup, fetch=fetch,
                                   max_wait=min(max(float(options['timeout']), 1), 120),
                                   shared_failure=_shared_refusal)
                return Answer.complete_read(hit['rows'], how=(
                    'bounded-staleness owner display; ' + hit['how']))
            except _Incomplete as error:
                return error.answer
            except (SharedReadFailed, OSError, ValueError) as error:
                return Answer.capped([], how='shared owner display', caveat=str(error))
        return read
    return decorate
