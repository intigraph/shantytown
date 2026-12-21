"""Weekly retrospective on the fleet owner's real tend pass."""
from __future__ import annotations

import hashlib
import math
import re
import time
from pathlib import Path

from . import sprint_boundary as sprint
from .work_item import exact

WEEK = 7 * 86400


def observe(state, readings, policy, now):
    """Keep spend across resets, without counting a carried balance twice."""
    due = state.setdefault("due", now + WEEK)
    previous = state.setdefault("usage", {})
    trigger = None
    for name, (harness, reading) in readings.items():
        pct = reading.pct
        old = previous.get(name, {})
        reset = reading.reset_at
        prior_reset = old.get("reset")
        # A cached probe can predate the reset even when this sweep runs after it.
        rolled = prior_reset is not None and (
            (reading.at is not None and reading.at >= prior_reset)
            or (reset is not None and reset > prior_reset + sprint.RESET_JITTER_S)
        )
        # Retaining a consumed reset would count the same spend again when
        # the probe resumes publishing reset times.
        if reset is None and not rolled:
            reset = prior_reset
        previous[name] = {"pct": pct, "reset": reset}
        if pct > 0 and (rolled or pct > old.get("pct", 0)):
            state["spent"] = True
            if pct >= getattr(policy, harness + "_pct"):
                trigger = {"kind": harness + " threshold", "pct": pct}
    if trigger:
        # A temporarily missing owner or tracker must not consume the crossing.
        state["crossing"] = trigger
    if now - state.get("last_start", now - WEEK) < WEEK:
        return None
    if not state.get("spent"):
        if now >= due and readings:
            state["due"] = now + WEEK
        return None
    if now >= due or state.get("crossing"):
        return {"key": f"weekly:{int(now)}", "end": now,
                **state.get("crossing", {"kind": "weekly fallback"})}
    return None


def _readings(cfg, governors, now, alert):
    readings = {}
    for name, gov in governors.items():
        account = cfg.accounts.get(name)
        harness = account.harness if account else ("claude" if name == "base" else name)
        if harness not in ("codex", "claude"):
            continue
        try:
            reading = gov.reader.read_all()["seven_day"]
            if (reading.lost(now, gov.policy.max_age_seconds)
                    or type(reading.pct) not in (int, float) or not 0 <= reading.pct <= 100
                    or (reading.reset_at is not None and
                        (not math.isfinite(reading.reset_at) or reading.reset_at <= now))):
                raise ValueError("unusable reading")
            readings[name] = harness, reading
        except Exception:
            # A broken sibling must not veto a valid crossing.
            alert(f"{name} seven_day usage UNKNOWN")
    if not readings:
        alert("no usable seven_day readings")
    return readings


def _follow_up(state, tracker, inbox, cards, panes, now, alert, save):
    for ident, report in list(state.get("reports", {}).items()):
        owner = report["owner"]
        try:
            item = exact(tracker, ident)
            if item.status == "closed":
                link = re.search(r"^Report URL:[ \t]+(https?://[^/\s]+\S*)[ \t]*$",
                                 item.notes or "", re.IGNORECASE | re.MULTILINE)
                if not link or any(
                        exact(tracker, lane).status != "closed"
                        for lane in report["lanes"].values()):
                    alert(f"{ident} closed without report URL or completed lanes")
                    continue
                inbox.deliver_once(report["podcast"],
                                   f"Weekly retro {ident} complete. Use {link[1]} "
                                   "and the ranked actions for the podcast.",
                                   f"retro-podcast:{ident}")
                del state["reports"][ident]
                save()
                continue
            if not report.get("notified"):
                inbox.deliver_once(owner, f"Start weekly retro {ident}. Collect the listed "
                                   "lane reports and rank the gaps for normal dispatch.",
                                   f"retro-start:{ident}")
                report["notified"] = True
                save()
            card = cards[owner]
            if not card.pane or not panes.exists(card.pane):
                alert(f"{ident} owner {owner} down after tend admission")
            if item.status not in ("open", "in_progress") or now >= report["started"] + 86400:
                alert(f"{ident} unfinished ({item.status})")
        except Exception as error:
            alert(f"{ident} follow-up UNKNOWN ({type(error).__name__})")


def sweep(root, cfg, reg, governors, tracker, inbox, panes, log, *, now=None):
    """Serialize overlapping passes including observation, creates and handoff."""
    now = time.time() if now is None else now
    path = Path(root) / sprint.STATE_FILE
    policy = cfg.dream.sprint
    cards = {card.name: card for card in reg.all().exact()}
    admin = next((c.name for c in cards.values() if c.role == "administrator"),
                 policy.podcast_to)
    with sprint._locked(path.with_name("weekly-retro.json")):
        alerts = []

        def alert(message):
            log(f"Weekly retro ALERT: {message}")
            alerts.append(message)

        def save():
            sprint._save(path, state)

        try:
            state = sprint._read(path)
            if now - state.get("checked", now) > WEEK:
                alert("missed weekly usage check, reconcile sprint history")
            state["checked"] = now
            event = observe(state, _readings(cfg, governors, now, alert), policy, now)
            save()
            if state.get("pending"):
                alert("pending tracker receipt, reconcile before another start")
            elif event:
                leads, owner = sprint.lanes(reg, policy)
                if not set([owner, policy.podcast_to, *leads]).issubset(cards):
                    raise ValueError("missing retro participant card")
                produced = sprint.produce(root, cfg, reg, tracker, event, now=now)
                log(f"Weekly retro queued {produced}")
                state = sprint._read(path)
            _follow_up(state, tracker, inbox, cards, panes, now, alert, save)
        except Exception as error:
            alert(f"check failed ({type(error).__name__}), inspect sprint receipts")
        # A stable key protects an interrupted send. Keep acknowledged keys
        # locally too so a persistent fault costs one write per day.
        receipts = path.with_name("weekly-retro-alerts.json")
        day = int(now // 86400)
        delivered = sprint._read(receipts) if alerts else {}
        if delivered.get("day") != day:
            delivered = {"day": day, "keys": []}
        for message in dict.fromkeys(alerts):
            key = hashlib.sha256(message.encode()).hexdigest()
            if key in delivered["keys"]:
                continue
            inbox.deliver_once(admin, f"Weekly retro ALERT: {message}",
                               f"retro-alert:{day}:{key}")
            delivered["keys"].append(key)
            sprint._save(receipts, delivered)
        return alerts
