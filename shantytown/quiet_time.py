"""Aggregate quiet-time holds; only probes advance automatic state.

One confirmed hold wins over clear/unknown peers. Stale evidence fails open,
with UNKNOWN exported, matching the original gaming governor contract.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from . import gaming
from .files import write_json_atomic
from .quiet_detectors import Detector, Policy, READERS, FULL, NO_HEAVY_BUILDS


@dataclass(frozen=True)
class Observation:
    state: str = 'off'
    since: float = 0
    observed: float = 0
    error: str = ''
    retained_hold: bool = False

    @property
    def held(self):
        return self.retained_hold or self.state in {'active', 'manual', 'ending'}


@dataclass(frozen=True)
class Status:
    entries: tuple[tuple[str, object], ...]
    # (name, effect) per detector; a name absent here is "full", which keeps
    # every Status built before effects existed meaning what it meant.
    effects: tuple[tuple[str, str], ...] = ()
    probe_enabled: tuple[tuple[str, bool], ...] = ()

    def effect(self, name):
        return dict(self.effects).get(name, FULL)

    @property
    def reasons(self):
        """Detectors holding launches, dispatch and respawns."""
        return tuple(name for name, status in self.entries
                     if status.held and self.effect(name) == FULL)

    @property
    def build_reasons(self):
        """Detectors refusing only heavy builds; launches continue (aegis-nh4)."""
        return tuple(name for name, status in self.entries
                     if status.held and self.effect(name) == NO_HEAVY_BUILDS)

    @property
    def build_unknown(self):
        """Unreadable builds-only detectors, for diagnostics. UNKNOWN alone fails
        open; a last good active/ending observation retains its lift delay."""
        return tuple(name for name, status in self.entries
                     if status.state == 'unknown' and self.effect(name) == NO_HEAVY_BUILDS)

    @property
    def launch_unknown(self):
        return any(status.state == 'unknown' and self.effect(name) == FULL
                   for name, status in self.entries)

    @property
    def builds_held(self):
        """Heavy local builds must wait. A launch hold or throttle implies it."""
        return bool(self.held or self.throttled or self.build_reasons)

    @property
    def held(self):
        return bool(self.reasons)

    @property
    def throttled(self):
        """Crew CPU slowdown applies. A superset of held: gaming's `shader` state
        (a Steam precompile with no game) throttles without holding dispatch
        (aegis-da2tfj). A builds-only detector (media) never throttles: the
        operator's media rule is "still do work, just refrain from heavy builds", and
        throttling every crew pane under it slowed the fleet while the render said
        only builds were held (aegis-nh4 review)."""
        return any(getattr(s, 'throttled', s.held) for n, s in self.entries
                   if self.effect(n) == FULL)

    @property
    def build_refusal(self):
        """What a heavy-build gate (the Yupana policy, the cargo wrapper) says."""
        if self.held:
            return self.refusal
        if self.build_reasons:
            return (f"QUIET-TIME HEAVY BUILDS HELD — {', '.join(self.build_reasons)}; heavy local "
                    'builds (cargo build/test/clippy) refused, launches, dispatch and respawns '
                    'continue. Retry after the hold lifts (lift_delay after the signal ends).')
        return ''

    @property
    def state(self):
        if self.held:
            return 'manual' if all(s.state == 'manual' for n, s in self.entries
                                   if n in self.reasons) else 'active'
        # A healthy negative is a usable admission decision. An unavailable
        # peer remains visible in its own metrics/rendering, not an outage of
        # every consumer (notably while a new detector awaits its first probe).
        # A shader-only phase is CLEAR for admission: dispatch is not held, and it is
        # reported as throttled instead. Surfacing it as its own aggregate state would
        # send the coordinator a SHADER message and then a false "HOLD LIFTED" for
        # every background Steam precompile.
        return ('clear' if any(s.state in {'clear', 'shader'} for _, s in self.entries) else
                'unknown' if any(s.state == 'unknown' for _, s in self.entries) else 'off')

    @property
    def game_present_idle(self):
        return any(getattr(s, 'game_present_idle', False) for _, s in self.entries)

    @property
    def refusal(self):
        return (f"GOVERNOR HOLD — {', '.join(self.reasons)}; launches, dispatch and respawns held. "
                'Wait for quiet time to end or clear the corresponding manual hold.') if self.held else ''

    def render(self):
        failures = ', '.join(name for name, s in self.entries if s.state == 'unknown')
        text = (self.refusal + ' Recommend leads only; defer heavy local work.' if self.held else
                'quiet-time observation UNKNOWN — automatic hold not applied' if self.state == 'unknown' else
                'QUIET-TIME HOLD LIFTED — resume per the budget governor, not automatically to cap.'
                if self.state == 'clear' else 'quiet-time detection off')
        if self.build_refusal and not self.held:
            text = self.build_refusal + (' ' + text if self.state == 'unknown' else '')
        if self.throttled and not self.held:
            text += ' Steam shader compile with no game: crew CPU throttled, dispatch NOT held.'
        if self.game_present_idle:
            text += ' game_present_idle — weak activity evidence never lifts gaming.'
        return text + (f' UNKNOWN detectors: {failures}.' if failures else '')

    def override_lines(self, invocation=''):
        if not self.held:
            return ()
        lines = [f"launch anyway, this once:  {invocation or 'st <command>'} {gaming.OVERRIDE_FLAG}"]
        for name, status in self.entries:
            if name in self.reasons:
                lines.append(f'st fleet hold {name} --clear' if status.state == 'manual' else
                             f'{name} is automatic; --clear cannot lift it.')
        return tuple(lines)


def folder(root, name):
    return Path(root) / 'gaming' if name == 'gaming' else Path(root) / 'quiet_time' / name


def fingerprint(spec):
    # effect changes what a hold refuses, not what is observed: changing it must
    # not discard the fresh observation and leave the detector UNKNOWN.
    data = {k: v for k, v in asdict(spec).items() if k != 'effect'}
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def enabled(root, spec):
    path = folder(root, spec.name)
    return not (path / 'disabled').exists() and bool(spec.enabled)


def _read(root, spec, now):
    path = folder(root, spec.name)
    try:
        if (path / 'manual').exists():
            return Observation('manual', (path / 'manual').stat().st_mtime, now)
        if not enabled(root, spec):
            return Observation()
        data = json.loads((path / 'state.json').read_text())
        if data['config'] != fingerprint(spec) or not 0 <= now - data['observed'] <= gaming.MAX_AGE:
            raise ValueError('stale observation or changed config')
        if data['state'] not in {'active', 'ending', 'clear', 'unknown'}:
            raise ValueError('invalid state')
        good = data.get('last_good', {})
        retained = (spec.effect == NO_HEAVY_BUILDS and data['state'] == 'unknown'
                    and good.get('state') in {'active', 'ending'}
                    and 0 <= now - good.get('observed', 0) < spec.lift_delay)
        return Observation(data['state'], data['since'], data['observed'],
                           data.get('error', ''), retained)
    except (OSError, ValueError, KeyError, TypeError):
        return Observation('unknown', error='scheduled observation missing, stale or invalid')


def _probe(root, spec, proc, now):
    path = folder(root, spec.name)
    path.mkdir(parents=True, exist_ok=True)
    with (path / 'probe.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not enabled(root, spec):
            return _read(root, spec, now)
        try:
            previous = json.loads((path / 'state.json').read_text())
            if previous['config'] != fingerprint(spec):
                previous = {}
        except (OSError, ValueError, TypeError, KeyError):
            previous = {}
        last_good = previous.get('last_good', {})
        if previous.get('state') in {'active', 'ending', 'clear'}:
            last_good = {key: previous[key] for key in ('state', 'since', 'observed')}
        failures = previous.get('failures', [])[-16:]
        if not 0 <= now - previous.get('observed', 0) <= gaming.MAX_AGE:
            previous = {}
        data = dict(config=fingerprint(spec), observed=now, since=0, state='unknown')
        try:
            signal = READERS[spec.kind](spec, proc, previous, now)
            data.update(signal.data)
            if signal.active is None:
                data['error'] = signal.error or 'signal unavailable'
            else:
                was_held = previous.get('state') in {'active', 'ending'}
                active = signal.active or (was_held and spec.lift_rule == 'absent' and signal.present)
                if active:
                    pending = previous.get('pending_since', now)
                    data['pending_since'] = pending
                    if was_held or now - pending >= spec.enter_delay:
                        data.update(state='active', since=previous['since'] if was_held else now)
                    else:
                        data['state'] = 'clear'
                elif was_held:
                    absent = previous.get('absent_since', now)
                    data.update(absent_since=absent, since=previous['since'])
                    data['state'] = ('ending' if now < previous['since'] + spec.grace or
                                     now - absent < spec.lift_delay else 'clear')
                    if data['state'] == 'clear':
                        data['since'] = 0
                else:
                    data['state'] = 'clear'
        except Exception as exc:
            # Credentials, URLs and response bodies must never reach state or logs.
            data['error'] = f'{spec.kind} observation failed ({type(exc).__name__})'
        if data['state'] != 'unknown':
            last_good = {key: data[key] for key in ('state', 'since', 'observed')}
        else:
            # Readers' fixed diagnostics and exception class names exclude payloads.
            failures.append(dict(observed=now, error=data['error']))
        data.update(last_good=last_good, failures=failures[-16:])
        write_json_atomic(path / 'state.json', data)
        return _read(root, spec, now)


def _collect(root, *, probing=False, proc=Path('/proc'), now=None):
    from .config import load, ConfigError
    now = time.time() if now is None else now
    try:
        policy = load(root).quiet_time
    except ConfigError:
        # Invalid new config cannot hide a manual gaming hold.
        return Status((('gaming', gaming.read(root, now=now)),
                       ('config', Observation('unknown', error='invalid quiet-time configuration'))))
    entries = []
    probe_enabled = []
    for spec in policy.detectors:
        if spec.kind == 'steam':
            # Preserve the old API and status for unconfigured installations.
            kwargs = {} if spec == Policy().detectors[0] else {'spec': spec}
            value = (gaming.probe(root, proc=proc, now=now, **kwargs) if probing else
                     gaming.read(root, now=now, **kwargs))
            detecting = gaming.detection_enabled(folder(root, spec.name), spec)
        else:
            value = _probe(root, spec, proc, now) if probing else _read(root, spec, now)
            detecting = enabled(root, spec)
        entries.append((spec.name, value))
        probe_enabled.append((spec.name, detecting))
    return (entries[0][1] if len(entries) == 1 else
            Status(tuple(entries), tuple((spec.name, spec.effect) for spec in policy.detectors),
                   tuple(probe_enabled)))


def read(root, *, now=None):
    return _collect(root, now=now)


def probe(root, *, proc=Path('/proc'), now=None):
    return _collect(root, probing=True, proc=proc, now=now)


def manual(root, name, *, clear=False):
    path = folder(root, name)
    path.mkdir(parents=True, exist_ok=True)
    if clear:
        (path / 'manual').unlink(missing_ok=True)
    else:
        (path / 'manual').touch()


def metrics(status):
    entries = status.entries if isinstance(status, Status) else (('gaming', status),)
    probe_enabled = dict(status.probe_enabled) if isinstance(status, Status) else {}
    text = gaming.metrics(dict(entries).get('gaming', gaming.Status()))
    text += '# TYPE aegis_quiet_time_hold_active gauge\n'
    text += f'aegis_quiet_time_hold_active {int(status.held)}\n'
    # The build hold is its OWN gauge (aegis-nh4). Labelling the launch-hold series by
    # effect instead made every existing `aegis_quiet_time_hold_active == 1` rule match
    # the build series too, so long-hold alerts would fire on a film. It is 1 under a
    # full hold, a throttle or an UNKNOWN builds-only detector as well, so a build gate
    # (the Yupana policy) watches this one series and fails closed.
    text += '# HELP aegis_quiet_time_build_hold_active Heavy local builds (cargo) refused.\n'
    text += '# TYPE aegis_quiet_time_build_hold_active gauge\n'
    text += (f'aegis_quiet_time_build_hold_active '
             f'{int(getattr(status, "builds_held", status.held or getattr(status, "throttled", False)))}\n')
    text += '# HELP aegis_quiet_time_throttled Crew CPU slowdown applies (a hold, or a shader compile).\n'
    text += '# TYPE aegis_quiet_time_throttled gauge\n'
    text += f'aegis_quiet_time_throttled {int(getattr(status, "throttled", status.held))}\n'
    text += '# HELP aegis_quiet_time_probe_enabled Automatic detector observation is enabled.\n'
    text += '# TYPE aegis_quiet_time_probe_enabled gauge\n'
    for name, value in entries:
        text += f'aegis_quiet_time_detector_active{{reason="{name}"}} {int(value.held)}\n'
        detecting = probe_enabled.get(name, value.state != 'off')
        text += f'aegis_quiet_time_probe_enabled{{reason="{name}"}} {int(detecting)}\n'
        # OFF is an intentional setting, not failed evidence.
        # A manual hold stays visible even when its automatic reader is disabled.
        if not detecting:
            continue
        text += f'aegis_quiet_time_probe_ok{{reason="{name}"}} {int(value.state not in {"unknown", "off"})}\n'
        text += f'aegis_quiet_time_probe_timestamp_seconds{{reason="{name}"}} {value.observed}\n'
    return text
