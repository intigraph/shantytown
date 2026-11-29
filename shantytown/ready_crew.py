"""Wake positively idle crew on their ranked plate, with bounded episode state.

# arming: library; the existing tend tick invokes this, no extra poller.
"""
import json
import time
from pathlib import Path

from . import feed_check, triage
from .files import write_json_atomic
from .notify import push_to_admin, push_to_own_pane


class ReadyCrewWaker:
    def __init__(self, root, reg, panes, runtime, *, ready=None, active=None,
                 push=push_to_own_pane, page=push_to_admin, now=time.time,
                 idle=None, verdict=None):
        self.root, self.reg, self.panes, self.runtime = root, reg, panes, runtime
        self.path = Path(root) / 'notify/ready-crew.json'
        self.ready = ready or (lambda names: feed_check.tend_ready(root, reg, names))
        self.active = active or (lambda names: feed_check.tend_active(root, reg, owners=names))
        self.push, self.page, self.now = push, page, now
        self.idle = idle or (lambda: feed_check.free_feedable_workers(
            reg, panes, runtime, root=root, roles=('worker', 'lead', 'administrator')))
        self.verdict = verdict or (lambda card: feed_check.haul_governor_verdict(root, card))

    def sweep(self, agents):
        from .ephemeral import is_ephemeral_name
        from .stop_event import _assigned_to, _stood_down
        from .tend import is_retired
        if _stood_down(self.root):
            return []
        cards = {a.name: a for a in agents if a.pane and not is_ephemeral_name(a.name)
                 and not is_retired(a)}
        # Dismiss only the exact feedback-draft UI, never an arbitrary picker.
        for card in cards.values():
            if feed_check.haul_hold_reason(self.root, card.name):
                continue
            try:
                if (self.panes.exists(card.pane)
                        and triage.feedback_panel(self.panes.capture(card.pane))):
                    self.panes.dismiss_feedback(card.pane)
            except Exception:
                continue
        names = [n for n in self.idle() if n in cards]
        now = self.now()
        try:
            retained = json.loads(self.path.read_text())
            store = retained['episodes']
            if not isinstance(store, dict):
                raise ValueError('episode store malformed')
        except FileNotFoundError:
            store = {}
        if not names:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            write_json_atomic(self.path, dict(checked_at=now, episodes={}))
            self.publish(now)
            return []
        # Read failures propagate to tend: do not publish a false zero census.
        ready, active = self.ready(names), self.active(names)
        from .quiet_waits import ready as quiet_wait_ready
        active = quiet_wait_ready(active, root=self.root)
        episodes, sent = {}, []
        for name in names:
            card = cards[name]
            if feed_check.haul_hold_reason(self.root, name):
                continue
            own = _assigned_to(name, ready)
            own_active = [b for b in _assigned_to(name, active)
                          if not b.get('open_blockers') and not b.get('unreadable_deps')
                          and not b.get('blocker_kind') and not b.get('defer_until')
                          and not any(str(label).startswith(('blocked:', 'parked:'))
                                      for label in (b.get('labels') or []))]
            # Same queue ranking, exclusions and governor admission as normal haul.
            own = feed_check.admitted_haul(own, card, self.verdict(card), lambda _: None,
                                          root=self.root)
            ranked = feed_check.hauls(own, own_active).get(name, [])
            if not ranked:
                continue
            head = ranked[0]
            ep = store.get(name, {})
            if not ep:
                ep = dict(head=head, since=now, attempts=0)
            ep['head'] = head  # re-ranking is not evidence that the pane worked
            ep['attempts'] += 1
            # push_to_own_pane runs the ordinary input ownership/send guards.
            try:
                result = self.push(self.reg, self.panes, name,
                                   f'Your pane is idle with ready plate work. Resume {head} now; '
                                   'record the current state, work through it, and report DONE/BLOCKED to your lead.')
            except Exception:
                result = None
            ep['last_delivery'] = now if result is not None else None
            if result is not None:
                sent.append(name)
            # Still idle after repeated attempts is evidence the wake did not take.
            retry_due = ep['attempts'] >= 3 and not ep.get('retry_paged')
            idle_due = (now - ep['since'] >= 45 * 60
                        and now - ep.get('idle_paged_at', -1e30) >= 1800)
            if retry_due or idle_due:
                try:
                    paged = self.page(self.reg, self.panes,
                                      f'Crew idle with ready work: {name}, head {head}, '
                                      f'{ep["attempts"]} wake attempts, {(now-ep["since"])/60:.0f}m idle; '
                                      'check input delivery and dispatch.')
                except Exception:
                    paged = None
                if paged is not None:
                    if retry_due:
                        ep['retry_paged'] = True
                    if idle_due:
                        ep['idle_paged_at'] = now
            episodes[name] = ep
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self.path, dict(checked_at=now, episodes=episodes))
        self.publish(now)
        return sent

    def publish(self, now):
        import os
        from .governor_metrics import PUSHGATEWAY_ENV, _push
        from .host_identity import physical_hostname
        gateway = os.environ.get(PUSHGATEWAY_ENV)
        if gateway:
            try:
                host = physical_hostname()
                if host and all(c.isalnum() or c in '._-' for c in host):
                    _push(gateway, 'st_ready_crew', host, metrics(self.root, now=now))
            except Exception:
                pass  # freshness carries failure; never print gateway credentials


def metrics(root, *, now=None):
    now = time.time() if now is None else now
    try:
        row = json.loads((Path(root) / 'notify/ready-crew.json').read_text())
        stamp = row['checked_at']
        if not 0 <= now - stamp <= 900:
            raise ValueError('stale census')
        count = sum(now - e['since'] > 900 for e in row['episodes'].values())
    except (OSError, ValueError, KeyError, TypeError):
        return 'shantytown_crew_idle_ready_census_complete 0\n'
    return (f'shantytown_crew_idle_ready_census_complete 1\n'
            f'shantytown_crew_idle_ready_over_15m {count}\n')
