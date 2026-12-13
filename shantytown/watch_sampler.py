"""Live, bounded Prometheus sampling for a frozen WatchSpec.

# arming: none. This module reads Prometheus and returns evidence; it executes no
# Action, launches no job and holds no credential beyond a read-only query URL.

Each metric named in the spec's limits has exactly one reviewed PromQL query. A
sample at a grid point asks Prometheus for that query AT that instant. The answer
counts only when it is one finite, nonnegative scalar: an empty result, several
series, NaN/Inf, a non-success status, a timeout or any malformed body leaves the
metric OUT of the observation. The evaluator then reports incomplete coverage
(UNKNOWN), so a failed read can never pass as zero.
"""
from __future__ import annotations

import json
import math
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable, Mapping

from .watch_program import Observation, WatchRefused, WatchSpec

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


def _http_fetch(url: str, timeout: float) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 - fixed http(s) base
        body = response.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        raise ValueError('response over bound')
    return body


def _scalar(body: bytes) -> float | None:
    """One finite nonnegative value, or None (UNKNOWN)."""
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
    if not math.isfinite(timeout) or not 0 < timeout <= 60:
        raise WatchRefused('bounded positive timeout required')
    fetch = fetch or _http_fetch
    # Build every URL first: a bad base URL is a refusal, not a per-metric UNKNOWN.
    urls = [(name, query_url(base_url, query, at)) for name, query in queries.queries]
    metrics = {}
    for name, url in urls:
        try:
            body = fetch(url, timeout)
        except (OSError, urllib.error.URLError, ValueError, TimeoutError):
            continue
        value = _scalar(body) if isinstance(body, (bytes, bytearray)) else None
        if value is not None:
            metrics[name] = value
    return Observation(at=at, identity=identity, metrics=metrics)
