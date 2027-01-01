"""Pure watch evidence evaluation; no collector, launcher, approval or Actions.

Source adapters share WatchSpec validation. An admitted controller must verify
reader provenance and the frozen deployment receipt before supplying evidence.
A Result is not a signed verdict or permission to compensate/close an item.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import math
import re
from typing import Mapping


class WatchRefused(ValueError):
    pass


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _grid(start, end, step):
    # Always include the original end, even when cadence does not divide it.
    return (*range(start, end, step), end)


def _check_window(window_seconds, sample_seconds):
    if not sample_seconds <= window_seconds <= 86400:
        raise WatchRefused('watch timing outside program ceiling')
    if math.ceil(window_seconds / sample_seconds) + 1 > 4097:
        raise WatchRefused('sample count exceeds program ceiling')


def _check_limits(limits):
    if not isinstance(limits, dict) or not 1 <= len(limits) <= 32:
        raise WatchRefused('bounded nonempty metric limits required')
    if any(not isinstance(k, str) or not re.fullmatch('[a-z][a-z0-9_]{0,63}', k)
           or not _finite(v) or v < 0 for k, v in limits.items()):
        raise WatchRefused('finite nonnegative named metric limits required')


@dataclass(frozen=True)
class BeforeWindow:
    """The explicit window AFTER is compared to, frozen with the rest of the spec.

    `maximum_increase` names the compared metrics. Each value is how far the
    AFTER mean may rise above the BEFORE mean, in the metric's own unit.
    """
    start: int
    window_seconds: int
    sample_seconds: int
    maximum_increase: tuple[tuple[str, float], ...]

    @classmethod
    def validate(cls, value, *, after_start, sample_seconds, metrics) -> BeforeWindow:
        if not isinstance(value, dict) or set(value) != {'start', 'window_seconds', 'maximum_increase'}:
            raise WatchRefused('exact BEFORE window required: start, window_seconds, maximum_increase')
        for key in ('start', 'window_seconds'):
            if type(value[key]) is not int or value[key] <= 0:
                raise WatchRefused('positive integer BEFORE timing required')
        _check_window(value['window_seconds'], sample_seconds)
        # Strictly earlier: the instant `start` is already an AFTER sample, and
        # one instant counted on both sides would dilute the comparison.
        if value['start'] + value['window_seconds'] >= after_start:
            raise WatchRefused('BEFORE window must end before the watch starts')
        increase = value['maximum_increase']
        _check_limits(increase)
        if not set(increase) <= set(metrics):
            raise WatchRefused('BEFORE comparison names a metric the watch does not limit')
        return cls(value['start'], value['window_seconds'], sample_seconds,
                   tuple(sorted(increase.items())))

    @property
    def end(self):
        return self.start + self.window_seconds

    def grid(self):
        return _grid(self.start, self.end, self.sample_seconds)


@dataclass(frozen=True)
class WatchSpec:
    run_id: str
    source_digest: str
    deployment_receipt: str
    identity: str
    start: int
    window_seconds: int
    sample_seconds: int
    maximum: tuple[tuple[str, float], ...]
    # Optional: a spec without it is evaluated on its absolute limits only.
    before: BeforeWindow | None = None

    @classmethod
    def validate(cls, value: Mapping) -> WatchSpec:
        fields = {'version', 'run_id', 'source_digest', 'deployment_receipt',
                  'identity', 'start', 'window_seconds', 'sample_seconds', 'maximum'}
        if not isinstance(value, dict) or set(value) - {'before'} != fields or type(value['version']) is not int or value['version'] != 1:
            raise WatchRefused('one exact versioned watch specification required')
        for key in ('run_id', 'deployment_receipt', 'identity'):
            if not isinstance(value[key], str) or not 1 <= len(value[key]) <= 256:
                raise WatchRefused('missing frozen watch binding: ' + key)
        if not isinstance(value['source_digest'], str) or not re.fullmatch('[0-9a-f]{64}', value['source_digest']):
            raise WatchRefused('exact selected source digest required')
        for key in ('start', 'window_seconds', 'sample_seconds'):
            if type(value[key]) is not int or value[key] <= 0:
                raise WatchRefused('positive integer timing required')
        _check_window(value['window_seconds'], value['sample_seconds'])
        limits = value['maximum']
        _check_limits(limits)
        # An explicit null is refused: it asks for a comparison and names none.
        before = (BeforeWindow.validate(value['before'], after_start=value['start'],
                                        sample_seconds=value['sample_seconds'], metrics=limits)
                  if 'before' in value else None)
        return cls(**{k: value[k] for k in fields - {'version', 'maximum'}},
                   maximum=tuple(sorted(limits.items())), before=before)

    @property
    def end(self):
        return self.start + self.window_seconds

    def grid(self):
        return _grid(self.start, self.end, self.sample_seconds)


@dataclass(frozen=True)
class Observation:
    at: int
    identity: str
    metrics: Mapping[str, float]


@dataclass(frozen=True)
class BeforeSample:
    """One BEFORE instant. It carries no identity: the probe answers for the
    present only, so what was deployed then was never measured."""
    at: int
    metrics: Mapping[str, float]


@dataclass(frozen=True)
class Comparison:
    metric: str
    maximum_increase: float
    before_mean: float | None
    after_mean: float | None
    verdict: str  # WITHIN, EXCEEDED, UNKNOWN or NOT_EVALUATED


@dataclass(frozen=True)
class WatchResult:
    safety: str
    activation: str
    improvement: str
    reasons: tuple[str, ...]
    compensation: str = 'NOT_EXECUTED'


def next_sample_at(spec: WatchSpec, last: int | None) -> int | None:
    """Resume the frozen grid; do not restart the clock after a collector crash."""
    if last is None:
        return spec.start
    if type(last) is not int or last not in spec.grid():
        raise WatchRefused('last sample is not on the frozen grid')
    return min(last + spec.sample_seconds, spec.end) if last < spec.end else None


def _mean(rows, name) -> Fraction | None:
    """Exact mean over every row, or None when any row lacks a valid value.

    Values are taken as the decimals they print as. In binary floats 0.8 - 0.7
    exceeds 0.1, so a rise exactly at its limit would report a false breach.
    """
    total = Fraction(0)
    for row in rows:
        value = row.metrics.get(name) if isinstance(row.metrics, Mapping) else None
        if not _finite(value) or value < 0:
            return None
        total += Fraction(repr(value))
    return total / len(rows)


def compare_windows(spec: WatchSpec, before: list[BeforeSample],
                    samples: list[Observation]) -> tuple[Comparison, ...]:
    """Compare each named metric's AFTER mean to its BEFORE mean.

    A BEFORE sample that is missing makes the metric UNKNOWN: the mean of what
    remains would be a different baseline from the one that was frozen. Until
    the AFTER window is complete the comparison is NOT_EVALUATED.
    """
    if spec.before is None:
        return ()
    if any(not isinstance(row, BeforeSample) for row in before):
        raise WatchRefused('typed BEFORE samples required')
    points = [row.at for row in before]
    covered = all(type(t) is int for t in points) and points == list(spec.before.grid())
    complete = ([row.at for row in samples] == list(spec.grid())
                and all(row.identity == spec.identity for row in samples))
    result = []
    for name, limit in spec.before.maximum_increase:
        base = _mean(before, name) if covered else None
        after = _mean(samples, name) if complete else None
        if base is None:
            verdict = 'UNKNOWN'
        elif not complete:
            verdict = 'NOT_EVALUATED'
        elif after is None:
            verdict = 'UNKNOWN'
        else:
            verdict = 'EXCEEDED' if after - base > Fraction(repr(limit)) else 'WITHIN'
        result.append(Comparison(name, limit, None if base is None else float(base),
                                 None if after is None else float(after), verdict))
    return tuple(result)


def evaluate_watch(spec: WatchSpec, samples: list[Observation], *, now: float,
                   activation: str, comparison: tuple[float, float] | None = None,
                   comparable: bool = False,
                   before: list[BeforeSample] | None = None) -> WatchResult:
    """Evaluate already qualified evidence, without authentication or effects.

    `before` is the evidence for spec.before. A spec that asks for a comparison
    cannot PASS without it.

    `activation` comes from the native activation probe, never a config flag.
    comparison is (before, after) for a lower-is-better measure; its cohort
    admission belongs to the caller. Missing or flat evidence is not a gain.
    """
    if activation not in ('ACTIVE', 'INACTIVE', 'UNKNOWN'):
        raise WatchRefused('native activation verdict required')
    reasons = []
    if not _finite(now) or now < spec.start:
        return WatchResult('UNKNOWN', 'UNKNOWN', 'NOT_EVALUATED', ('clock outside original window',))
    if len(samples) > len(spec.grid()):
        return WatchResult('UNKNOWN', activation, 'NOT_EVALUATED', ('excess or duplicate samples',))
    if any(not isinstance(row, Observation) for row in samples):
        raise WatchRefused('typed observations required')
    if any(row.identity != spec.identity for row in samples):
        return WatchResult('SUPERSEDED', 'UNKNOWN', 'NOT_EVALUATED', ('deployment identity changed',))
    points = [row.at for row in samples]
    if any(type(t) is not int for t in points) or points != list(spec.grid()[:len(points)]):
        return WatchResult('UNKNOWN', activation, 'NOT_EVALUATED', ('missing, reordered or duplicate samples',))
    if any(t > now for t in points):
        return WatchResult('UNKNOWN', activation, 'NOT_EVALUATED', ('future sample',))
    limits = dict(spec.maximum)
    for row in samples:
        if not isinstance(row.metrics, Mapping):
            reasons.append('metric coverage incomplete')
            continue
        if set(row.metrics) != set(limits):
            reasons.append('metric coverage incomplete')
        for key in sorted(set(row.metrics) & set(limits)):
            value = row.metrics[key]
            if not _finite(value) or value < 0:
                reasons.append('invalid metric: ' + key)
            elif value > limits[key]:
                reasons.append('bound exceeded: ' + key)
    if before and spec.before is None:
        raise WatchRefused('BEFORE samples for a spec without a BEFORE window')
    for row in compare_windows(spec, before or [], samples):
        if row.verdict == 'EXCEEDED':
            reasons.append('bound exceeded: increase over BEFORE: ' + row.metric)
        elif row.verdict == 'UNKNOWN':
            reasons.append(('BEFORE coverage incomplete: ' if row.before_mean is None
                            else 'AFTER coverage incomplete: ') + row.metric)
    breach = any(r.startswith('bound exceeded:') for r in reasons)
    if breach:
        safety = 'BREACH'  # A real bound breach survives another missing probe.
    elif reasons:
        safety = 'UNKNOWN'
    elif len(samples) == len(spec.grid()) and now >= spec.end:
        safety = 'PASS'
    elif now >= spec.end:
        safety = 'UNKNOWN'
        reasons.append('original window ended with incomplete coverage')
    else:
        safety = 'OBSERVING'
    improvement = 'NOT_EVALUATED'
    if safety == 'PASS' and activation == 'ACTIVE':
        improvement = 'UNKNOWN'
        if (comparable is True and isinstance(comparison, tuple) and len(comparison) == 2
                and all(_finite(x) and x > 0 for x in comparison)):
            improvement = 'IMPROVED' if comparison[1] < comparison[0] else 'NO_IMPROVEMENT'
    return WatchResult(safety, activation, improvement, tuple(dict.fromkeys(reasons)))
