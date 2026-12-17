"""Run one frozen watch to its window end, with no crew pane.

# arming: invoked by its own managed unit (one config per unit instance, default
# off), never by an agent wake. It reads Prometheus and two reviewed probe
# commands and executes no revert. With an optional `breach` config, a BREACH
# hands the pre-approved revert to exactly ONE triage job (watch_breach), which
# runs it through the normal lanes; without one, a breach is only reported.

One runner config binds the watch spec, the metric queries, the Prometheus URL
and two probes given as argv lists (no shell):

- `identity_argv` prints the deployment identity being watched (for example the
  installed revision). A changed identity makes the run SUPERSEDED.
- `activation_argv` prints ACTIVE or INACTIVE: the native activation probe the
  evaluator requires, never a config flag.

Every sample is persisted to the state directory before the next one is taken,
so a killed or restarted runner resumes on the ORIGINAL grid (`next_sample_at`):
its clock never restarts. A grid point that has already passed is still sampled
at its own instant, because Prometheus answers for a past time. When the
identity probe cannot be read, the run stops with UNKNOWN and keeps its state;
a later start resumes from the same point.

Exit status: 0 PASS, 1 any other verdict, 2 refused (bad config or state).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Callable

from .files import write_json_atomic
from .watch_program import Observation, WatchRefused, WatchSpec, evaluate_watch, next_sample_at
from .watch_replay import _json, _read
from .watch_sampler import QuerySet, sample_at
from . import watch_breach

SCHEMA = 'shantytown.watch-run/v1'
PROBE_TIMEOUT_S = 10
PROBE_MAX_BYTES = 256
TERMINAL = ('PASS', 'BREACH', 'SUPERSEDED')


def _argv(value, name):
    if (not isinstance(value, list) or not 1 <= len(value) <= 32
            or any(not isinstance(a, str) or not a or '\x00' in a for a in value)):
        raise WatchRefused('probe argv list required: ' + name)
    return tuple(value)


class RunnerConfig:
    FIELDS = {'version', 'spec', 'queries', 'prometheus_url', 'identity_argv',
              'activation_argv', 'timeout_seconds'}

    def __init__(self, value: dict, digest: str):
        if (not isinstance(value, dict) or value.get('version') != 1
                or set(value) - {'breach'} != self.FIELDS):
            raise WatchRefused('one exact versioned runner config required')
        self.spec = WatchSpec.validate(value['spec'])
        self.queries = QuerySet.validate(self.spec, value['queries'])
        if not isinstance(value['prometheus_url'], str):
            raise WatchRefused('Prometheus URL required')
        self.prometheus_url = value['prometheus_url']
        self.identity_argv = _argv(value['identity_argv'], 'identity_argv')
        self.activation_argv = _argv(value['activation_argv'], 'activation_argv')
        timeout = value['timeout_seconds']
        if type(timeout) not in (int, float) or not 0 < timeout <= 60:
            raise WatchRefused('bounded positive timeout required')
        self.timeout = float(timeout)
        # Optional: without it a breach is reported only. With it, the watch
        # cannot be armed unless it names a pre-approved revert.
        self.breach = (watch_breach.BreachConfig(value['breach'])
                       if 'breach' in value else None)
        self.digest = digest

    @classmethod
    def load(cls, path: Path) -> RunnerConfig:
        raw = _read(path)
        return cls(_json(raw), hashlib.sha256(raw.encode()).hexdigest())


def run_probe(argv, *, runner=subprocess.run) -> str | None:
    """Stripped single-line stdout of a successful probe, else None (UNKNOWN)."""
    try:
        done = runner(list(argv), capture_output=True, timeout=PROBE_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    out = done.stdout if isinstance(done.stdout, bytes) else b''
    if done.returncode != 0 or len(out) > PROBE_MAX_BYTES:
        return None
    try:
        text = out.decode().strip()
    except UnicodeDecodeError:
        return None
    return text if text and '\n' not in text else None


def _load_state(path: Path, config: RunnerConfig) -> list[Observation]:
    if not path.exists():
        return []
    value = _json(_read(path))
    spec = config.spec
    if (not isinstance(value, dict) or value.get('schema') != SCHEMA
            or value.get('run_id') != spec.run_id
            or value.get('source_digest') != spec.source_digest
            or value.get('config_sha256') != config.digest):
        raise WatchRefused('state belongs to a different watch or config')
    rows = value.get('samples')
    if not isinstance(rows, list):
        raise WatchRefused('state samples required')
    samples = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {'at', 'identity', 'metrics'}:
            raise WatchRefused('exact state observation fields required')
        samples.append(Observation(**row))
    points = [s.at for s in samples]
    if points != list(spec.grid()[:len(points)]):
        raise WatchRefused('state samples are not a prefix of the frozen grid')
    return samples


def _save_state(path: Path, config: RunnerConfig, samples) -> None:
    spec = config.spec
    write_json_atomic(path, {'schema': SCHEMA, 'run_id': spec.run_id,
                             'source_digest': spec.source_digest,
                             'config_sha256': config.digest,
                             'samples': [asdict(s) for s in samples]})


def run(config: RunnerConfig, state_dir: Path, *, clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep, probe=run_probe, fetch=None,
        command_runner=subprocess.run) -> dict:
    spec = config.spec
    state_dir.mkdir(parents=True, exist_ok=True)
    state = state_dir / 'state.json'
    samples = _load_state(state, config)
    stop_reason = None
    while True:
        at = next_sample_at(spec, samples[-1].at if samples else None)
        if at is None:
            break
        wait = at - clock()
        if wait > 0:
            sleep(min(wait, 60))  # short naps survive clock jumps
            continue
        identity = probe(config.identity_argv)
        if identity is None:
            stop_reason = 'deployment identity unreadable'
            break
        samples.append(sample_at(spec, config.queries, at, identity=identity,
                                 base_url=config.prometheus_url, timeout=config.timeout,
                                 fetch=fetch))
        _save_state(state, config, samples)
        verdict = evaluate_watch(spec, samples, now=max(clock(), at), activation='UNKNOWN')
        if verdict.safety in ('BREACH', 'SUPERSEDED'):
            break  # Terminal already; the window need not be served out.
    activation = probe(config.activation_argv)
    activation = activation if activation in ('ACTIVE', 'INACTIVE') else 'UNKNOWN'
    result = evaluate_watch(spec, samples, now=max(clock(), samples[-1].at if samples else spec.start),
                            activation=activation)
    reasons = list(result.reasons)
    if stop_reason:
        reasons.append(stop_reason)
    safety = result.safety if result.safety in TERMINAL else 'UNKNOWN' if stop_reason else result.safety
    report = {'schema': SCHEMA, 'mode': 'LIVE_READ_ONLY', 'run_id': spec.run_id,
              'source_digest': spec.source_digest, 'deployment_receipt': spec.deployment_receipt,
              'config_sha256': config.digest,
              'result': dict(asdict(result), safety=safety, reasons=list(dict.fromkeys(reasons))),
              'samples': len(samples), 'grid': len(spec.grid()),
              'next_sample_at': None if safety in TERMINAL else next_sample_at(
                  spec, samples[-1].at if samples else None),
              'actions_executed': [], 'jobs_launched': []}
    if safety == 'BREACH' and config.breach is not None:
        handled = watch_breach.handle(state_dir, report, config.breach, runner=command_runner)
        report['breach_handling'] = handled
        if handled.get('state') == 'SPAWNED':
            report['jobs_launched'] = [{'job': 'triage', 'item': config.breach.item}]
    write_json_atomic(state_dir / 'result.json', report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--state-dir', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        report = run(RunnerConfig.load(args.config), args.state_dir)
    except (WatchRefused, ValueError, OSError, TypeError, OverflowError, RecursionError) as error:
        print(json.dumps({'schema': SCHEMA, 'refused': str(error)}))
        return 2
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0 if report['result']['safety'] == 'PASS' else 1


if __name__ == '__main__':
    sys.exit(main())
