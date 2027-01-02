"""Live, bounded Prometheus sampling for a frozen WatchSpec.

# arming: none. This module reads Prometheus and returns evidence; it executes no
# Action, launches no job and holds no credential beyond a read-only query URL.

Each metric named in the spec's limits has exactly one reviewed PromQL query. A
sample at a grid point asks Prometheus for that query AT that instant. The answer
counts only when it is one finite, nonnegative scalar stamped with exactly that
instant: an empty result, several series, NaN/Inf, a sample time other than the
one asked for (a cached or replayed answer), a non-success status, a timeout, a
broken HTTP exchange or any malformed body leaves the metric OUT of the
observation. The evaluator then reports incomplete coverage
(UNKNOWN), so a failed read can never pass as zero.
"""
from __future__ import annotations

import http.client
import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable, Mapping

from .watch_program import BeforeSample, Observation, WatchRefused, WatchSpec

MAX_QUERY_CHARS = 2048
MAX_RESPONSE_BYTES = 256 * 1024
DEFAULT_TIMEOUT_S = 10.0

# fetch(url, timeout) -> raw response bytes; raises on transport failure.
Fetch = Callable[[str, float], bytes]


@dataclass(frozen=True)
class QuerySet:
    """The reviewed metric -> PromQL map, bound one-to-one to the spec's limits."""
    queries: tuple[tuple[str, str], ...]

    @classmethod
    def validate(cls, spec: WatchSpec, value: Mapping) -> QuerySet:
        if not isinstance(value, dict):
            raise WatchRefused('metric query map required')
        if set(value) != {name for name, _ in spec.maximum}:
            raise WatchRefused('queries must name exactly the limited metrics')
        for name, query in value.items():
            if (not isinstance(query, str) or not query.strip()
                    or len(query) > MAX_QUERY_CHARS or '\x00' in query):
                raise WatchRefused('bounded nonempty query required: ' + name)
        return cls(queries=tuple(sorted(value.items())))


READ_CHUNK = 16 * 1024


def _http_fetch(url: str, timeout: float, *, opener=urllib.request.urlopen,
                clock=time.monotonic) -> bytes:
    """One bounded GET. `timeout` is a deadline for the whole exchange, not
    per socket operation: a body that trickles in is abandoned once the deadline
    passes, whatever each read takes. Each read is a short read of what has
    arrived, so it returns no later than one socket timeout after the deadline."""
    deadline = clock() + timeout
    with opener(url, timeout=timeout) as response:  # noqa: S310 - fixed http(s) base
        chunks, size = [], 0
        while True:
            if clock() >= deadline:
                raise TimeoutError('query deadline passed while reading the body')
            chunk = response.read1(READ_CHUNK)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_RESPONSE_BYTES:
                raise ValueError('response over bound')
            chunks.append(chunk)
    if clock() > deadline:
        raise TimeoutError('query deadline passed')
    return b''.join(chunks)


def _scalar(body: bytes, at: int) -> float | None:
    """One finite nonnegative value sampled at exactly `at`, or None (UNKNOWN)."""
    try:
        doc = json.loads(body, parse_constant=lambda _: None)
    except (ValueError, RecursionError):
        return None
    if not isinstance(doc, dict) or doc.get('status') != 'success':
        return None
    data = doc.get('data')
    if not isinstance(data, dict):
        return None
    kind, result = data.get('resultType'), data.get('result')
    if kind == 'scalar':
        pair = result
    elif kind == 'vector' and isinstance(result, list) and len(result) == 1 and isinstance(result[0], dict):
        pair = result[0].get('value')
    else:
        return None
    if not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[1], str):
        return None
    # The answer must be for the instant asked: a cached or stale response
    # repeated across the grid could otherwise hide a breach.
    stamp = pair[0]
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or stamp != at:
        return None
    try:
        value = float(pair[1])
    except ValueError:
        return None
    return value if math.isfinite(value) and value >= 0 else None


def query_url(base_url: str, query: str, at: int) -> str:
    if not re.fullmatch(r'https?://[^\s?#]+', base_url):
        raise WatchRefused('plain http(s) Prometheus base URL required')
    params = urllib.parse.urlencode({'query': query, 'time': str(at)})
    return base_url.rstrip('/') + '/api/v1/query?' + params


def _read_metrics(queries, at: int, *, base_url: str, timeout: float,
                  fetch: Fetch | None) -> dict[str, float]:
    if not math.isfinite(timeout) or not 0 < timeout <= 60:
        raise WatchRefused('bounded positive timeout required')
    fetch = fetch or _http_fetch
    # Build every URL first: a bad base URL is a refusal, not a per-metric UNKNOWN.
    urls = [(name, query_url(base_url, query, at)) for name, query in queries]
    metrics = {}
    for name, url in urls:
        try:
            body = fetch(url, timeout)
        except (OSError, urllib.error.URLError, ValueError, TimeoutError,
                http.client.HTTPException):
            # HTTPException covers a truncated or malformed exchange
            # (IncompleteRead, BadStatusLine): this metric is unread, not the run.
            continue
        value = _scalar(body, at) if isinstance(body, (bytes, bytearray)) else None
        if value is not None:
            metrics[name] = value
    return metrics


def sample_before(spec: WatchSpec, queries: QuerySet, at: int, *, base_url: str,
                  timeout: float = DEFAULT_TIMEOUT_S,
                  fetch: Fetch | None = None) -> BeforeSample:
    """Sample every compared metric at one BEFORE grid point.

    The same reviewed query answers for both windows, so the comparison cannot
    set two different measures against each other.
    """
    if spec.before is None or type(at) is not int or at not in spec.before.grid():
        raise WatchRefused('sample time is not on the frozen BEFORE grid')
    compared = dict(spec.before.maximum_increase)
    return BeforeSample(at=at, metrics=_read_metrics(
        [(name, query) for name, query in queries.queries if name in compared], at,
        base_url=base_url, timeout=timeout, fetch=fetch))


def sample_at(spec: WatchSpec, queries: QuerySet, at: int, *, identity: str,
              base_url: str, timeout: float = DEFAULT_TIMEOUT_S,
              fetch: Fetch | None = None) -> Observation:
    """Sample every limited metric at one grid point.

    `identity` is the deployment identity the caller measured for this instant;
    the evaluator marks the run SUPERSEDED when it differs from the spec's.
    A metric that cannot be read is omitted, never defaulted.
    """
    if type(at) is not int or at not in spec.grid():
        raise WatchRefused('sample time is not on the frozen grid')
    return Observation(at=at, identity=identity, metrics=_read_metrics(
        queries.queries, at, base_url=base_url, timeout=timeout, fetch=fetch))
