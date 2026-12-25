"""Idle owned-work recovery evidence, from the scheduled tend observation.

# arming: library; IdleFleetAlerter runs on every non-preview tend tick.
"""
import json
import math
import subprocess
import time
from pathlib import Path

from .files import write_json_atomic


def feedback_panel(screen):
    # Match the complete footer, never a lone 'dismiss' in transcript prose.
    from .triage import strip_attrs
    tail = strip_attrs(screen).splitlines()[-8:]
    return any('1 to review' in line and '2 to send' in line
               and '0 to dismiss' in line for line in tail)


def clear_panels(root, reg, panes, log):
    from .ephemeral import is_ephemeral_name
    from .feed_check import haul_hold_reason, st_launched_agents
    from .runtime import live_wiring
    from .tend import is_retired
    stamped = st_launched_agents(root)
    if stamped is None:
        return
    for card in reg.all().exact():
        if (is_ephemeral_name(card.name) or is_retired(card)
                or card.name not in stamped or not card.pane
                or haul_hold_reason(root, card.name)
                or not panes.exists(card.pane)):
            continue
        try:
            wiring = live_wiring(card.pane, panes.cmdline)
            if wiring is None or 'send' not in wiring.directions:
                continue
            if feedback_panel(panes.capture(card.pane, attrs=True)):
                if panes.dismiss_feedback(card.pane):
                    log(f'idle-work: dismissed feedback draft for {card.name}')
        except Exception as exc:
            log(f'idle-work: feedback recovery unavailable for {card.name} ({type(exc).__name__})')


# Freshness is two timer intervals plus a run, so ONE late or incomplete run
# is not a coverage gap. At 900 s a 12 minute timer left 180 s of slippage, and
# complete observations 917 s and 1404 s apart went UNKNOWN with nothing wrong.
TEND_INTERVAL_S = 720
RUN_ALLOWANCE_S = 10
MAX_GAP = 2 * TEND_INTERVAL_S + RUN_ALLOWANCE_S
DAY = 86400

# A failed census names where it stopped and a short code, never exception text:
# both become metric labels, so each must stay a small fixed set. A bare
# "ValueError" could not tell an unknown pane from a timed-out tracker read.
STAGES = ('setup', 'workers', 'anchors', 'continuations', 'leads', 'ready',
          'admission', 'publish')
REASONS = ('timeout', 'partial', 'pane_unknown', 'unreadable', 'malformed',
           'invalid', 'error')


class CensusIncomplete(Exception):
    def __init__(self, stage, reason):
        assert stage in STAGES and reason in REASONS
        super().__init__(f'stage={stage} reason={reason}')
        self.stage, self.reason = stage, reason


def reason_code(exc):
    from .answer import PartialAnswer
    from .feed_check import PaneUnknown
    if isinstance(exc, CensusIncomplete):
        return exc.reason
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) or getattr(exc, 'code', None) == 408:
        return 'timeout'
    if isinstance(exc, PartialAnswer):
        return 'partial'
    if isinstance(exc, PaneUnknown):
        return 'pane_unknown'
    if isinstance(exc, (json.JSONDecodeError, KeyError, TypeError, AttributeError)):
        return 'malformed'
    if isinstance(exc, OSError):
        return 'unreadable'
    if isinstance(exc, ValueError):
        return 'invalid'
    return 'error'


def incomplete(stage, exc):
    return exc if isinstance(exc, CensusIncomplete) else CensusIncomplete(stage, reason_code(exc))


def record_failure(root, stage, reason, *, now=None):
    """Note the latest failed census beside, never inside, the last complete one."""
    now = time.time() if now is None else now
    path = Path(root) / 'notify/idle-work-failure.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, dict(stage=stage, reason=reason, at=now))


def _failure(root, now):
    try:
        row = json.loads((Path(root) / 'notify/idle-work-failure.json').read_text())
        at = row['at']
        if (row['stage'] in STAGES and row['reason'] in REASONS
                and type(at) in (int, float) and math.isfinite(at) and 0 <= at <= now):
            return row
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _history(report, now):
    """Keep one sample before the cutoff so a crossing interval can be clipped."""
    samples = report.get('samples', [])
    if not isinstance(samples, list):
        return []
    retained = []
    for sample in samples:
        if not isinstance(sample, list) or len(sample) != 2:
            return []
        stamp, count = sample
        if (type(stamp) not in (int, float) or not 0 <= stamp <= now
                or type(count) is not int or count < 0
                or (retained and stamp <= retained[-1][0])):
            return []
        if stamp >= now - DAY - MAX_GAP:
            retained.append(sample)
    return retained


def _coverage(samples, now):
    crew = covered = 0
    for (start, count), (end, _) in zip(samples, samples[1:]):
        if end - start <= MAX_GAP:
            seconds = max(0, end - max(start, now - DAY))
            covered += seconds
            crew += count * seconds
    return crew, covered


def observe(root, heads, reg, panes, *, push, log, now=None):
    now = time.time() if now is None else now
    path = Path(root) / 'notify/idle-work.json'
    try:
        report = json.loads(path.read_text())
        samples = _history(report, now)
        previous = report['agents'] if 0 <= now - report['checked_at'] <= MAX_GAP else {}
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        previous, samples = {}, []
    if samples and samples[-1][0] == now:
        samples.pop()
    samples.append([now, len(heads)])
    agents = {}
    for name, item in heads.items():
        old = previous.get(name, {})
        same = old.get('item') == item
        since = old.get('since', now) if same else now
        # Backward clock movement begins a new measurable interval.
        since = min(now, since)
        ticks = old.get('ticks', 0) + 1 if same else 1
        agents[name] = dict(item=item, since=since, ticks=ticks,
                            paged=bool(old.get('paged')) if same else False,
                            duration_paged=bool(old.get('duration_paged')) if same else False)
    overdue = [name for name, row in agents.items() if now - row['since'] > 900]
    # N=3 unsuccessful idle observations; the duration page is independently
    # >15m idle continuously for another 30m (45m since first observation).
    page = [name for name, row in agents.items()
            if ((not row['paged'] and row['ticks'] >= 3)
                or (not row['duration_paged'] and now - row['since'] >= 2700))]
    if page and push is not None:
        target = push(reg, panes, 'IDLE WITH READY WORK: ' + ', '.join(page)
                      + '; repeated automatic wakes have not started work. Inspect these panes.')
        if target is not None:
            for name in page:
                agents[name]['paged'] = True
                if now - agents[name]['since'] >= 2700:
                    agents[name]['duration_paged'] = True
            log('idle-work: paged administrator for ' + ', '.join(page))
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, dict(checked_at=now, agents=agents, over_15m=len(overdue),
                                 samples=samples))
    # A complete observation supersedes any earlier failure.
    (path.parent / 'idle-work-failure.json').unlink(missing_ok=True)


def metrics(root, *, now):
    freshness = f'shantytown_crew_idle_ready_freshness_seconds {MAX_GAP}\n'
    failure = _failure(root, now)
    census = _census_metrics(root, now)
    stamp = census[1] if census else None
    failed = ''
    if failure is not None and (stamp is None or failure['at'] >= stamp):
        failed = ('shantytown_crew_idle_ready_census_failure_timestamp_seconds'
                  f'{{stage="{failure["stage"]}",reason="{failure["reason"]}"}} {failure["at"]}\n')
    if not census and not failed:
        return ''
    return (census[0] if census else '') + failed + freshness


def _census_metrics(root, now):
    try:
        report = json.loads((Path(root) / 'notify/idle-work.json').read_text())
        stamp = report['checked_at']
        count = report['over_15m']
        if (type(stamp) not in (int, float) or not math.isfinite(stamp)
                or not 0 <= stamp <= now or type(count) is not int or count < 0):
            return None
        # A gateway PUT replaces the entire group. Preserve the last observation
        # with its source time so consumers can distinguish stale from missing.
        last = (f'shantytown_crew_idle_ready_timestamp_seconds {stamp}\n'
                f'shantytown_crew_idle_ready_over_15m {count}\n')
        if now - stamp > MAX_GAP:
            return last, stamp
        crew, covered = _coverage(_history(report, stamp), stamp)
        return (last + f'shantytown_crew_idle_ready_crew_seconds_24h {crew}\n'
                f'shantytown_crew_idle_ready_coverage_seconds_24h {covered}\n'), stamp
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return None
