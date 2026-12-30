"""Read-only, zero-model-turn quota reader, measured on agy 1.4.12.

The provider exposes separate quota groups. No default group is safe: Argon can
be exhausted while the general Gemini bucket still reports 100% remaining.
"""
from __future__ import annotations

import json
import math
import subprocess
import time
from datetime import datetime


class AgyUsageReader:
    def __init__(self, window='five_hour', limit_id=None, *, run=subprocess.run, now=time.time):
        self.window, self.limit_id, self.run, self.now = window, limit_id, run, now

    def _read(self):
        from .governor import Reading, FIVE_HOUR, SEVEN_DAY
        if not self.limit_id:
            raise ValueError('agy_usage requires an explicit group limit_id')
        result = self.run(['agy', '-p', '/usage', '--output-format', 'json'],
                          capture_output=True, text=True, timeout=30, check=False)
        if result.returncode != 0:
            raise ValueError('agy quota command failed')
        data = json.loads(result.stdout)
        turns = data.get('num_turns')
        if data.get('status') != 'SUCCESS' or type(turns) is not int or turns != 0:
            raise ValueError('agy quota response is not a zero-turn success')
        command = data.get('command') or {}
        if command.get('name') != 'usage':
            raise ValueError('agy response is not usage')
        groups = [g for g in command['data']['groups'] if g.get('name') == self.limit_id]
        if len(groups) != 1:
            raise ValueError('agy quota group absent or ambiguous')
        now = self.now()
        readings = {}
        for b in groups[0]['buckets']:
            window = {'5h': FIVE_HOUR, 'weekly': SEVEN_DAY}.get(b.get('window'))
            if window is None or window in readings:
                raise ValueError('agy quota window unsupported or duplicated')
            fraction = b.get('remaining_fraction')
            if type(fraction) not in (float, int) or not 0 <= fraction <= 1:
                raise ValueError('agy remaining quota malformed')
            stamp = b.get('reset_time')
            if not isinstance(stamp, str) or not stamp.endswith('Z'):
                raise ValueError('agy reset timestamp malformed')
            reset = datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp()
            # A fresh invocation can return a bucket from the previous period.
            if reset <= now:
                raise ValueError('agy quota window expired')
            readings[window] = Reading(pct=(1-fraction)*100, at=now, ok=True,
                                      reset_at=reset, source='agy_usage', limit_id=self.limit_id)
        if not readings:
            raise ValueError('agy quota has no usable windows')
        return readings

    def read_all(self):
        from .governor import Reading
        try:
            return self._read()
        except (OSError, OverflowError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
            return {self.window: Reading(ok=False, source='agy_usage',
                                        error='agy quota could not be verified', limit_id=self.limit_id)}

    def read(self):
        from .governor import Reading
        return self.read_all().get(self.window, Reading(ok=False, source='agy_usage',
                                                       error='agy selected window absent', limit_id=self.limit_id))


def ephemeral_refusal(root, model, *, run=None):
    why, _ = probe_quota(root, model, run=run)
    return why


def probe_quota(root, model, *, run=None):
    """A tierless telemetry policy still needs positive proof before spending."""
    from . import config, governor
    from .agy_job import model_group
    from .ephemeral import PassingText

    try:
        cfg = config.load(root)
        if not model or model != cfg.ephemeral.model_by_harness.get('agy'):
            return 'agy quota requires an explicit matching ephemeral model', None
        group = model_group(model)
        # A base policy or a fleet verdict can describe another subscription.
        policy = cfg.governor.by_harness.get('agy')
        if not policy or policy.source != 'agy_usage' or policy.limit_id != group:
            return 'agy quota requires explicit agy_usage for ' + group, None
        reader = (governor.reader_for(policy, now=time.time) if run is None else
                  AgyUsageReader(policy.window, group, run=run, now=time.time))
        readings = reader.read_all()
        # A funded response can belong to a model or policy retired during /usage.
        current = config.load(root)
        if (current.ephemeral.model_by_harness.get('agy') != model
                or current.governor.by_harness.get('agy') != policy):
            return 'agy quota policy changed during probe', None
        # Only a quota snapshot can recover on retry. Model and policy
        # mismatches above remain permanent, even with a governor override.
        def recheck():
            why = weekly_refusal(readings, group, policy.max_age_seconds)
            return PassingText(why) if why else ""

        return recheck(), recheck
    except Exception:
        # Neither a provider diagnostic nor a config exception is safe to relay.
        return 'agy model or quota could not be verified', None


def weekly_refusal(readings, group, max_age):
    """Validate the launcher's own snapshot without probing a second account."""
    from . import governor

    now = time.time()
    if (governor.SEVEN_DAY not in readings
            or readings.keys() - {governor.SEVEN_DAY, governor.FIVE_HOUR}):
        return 'agy weekly quota unknown for ' + group
    for reading in readings.values():
        if (reading.source != 'agy_usage' or reading.limit_id != group
                or reading.ok is not True
                or any(type(n) not in (int, float) or not math.isfinite(n)
                       for n in (reading.at, reading.reset_at, reading.pct))
                or reading.lost(now, max_age)
                or not reading.at <= now < reading.reset_at
                or not 0 <= reading.pct < 100):
            return 'agy quota exhausted or unverified for ' + group
    return ''
