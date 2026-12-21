"""Weekly retrospective on the fleet owner's real tend pass."""
from __future__ import annotations

import hashlib
import ipaddress
import math
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import sprint_boundary as sprint
from .work_item import exact

WEEK = 7 * 86400


def _sample(previous, name, reading, now):
    """Return the balance timestamp and evidence of new spend for one account."""
    if reading is None:
        return None, False
    at = reading.at if reading.at is not None else now
    if reading.cache_age is not None:
        at = min(at, now - reading.cache_age)
    old = previous.get(name, {})
    if at < old.get("at", at):
        # A replay must not lower the baseline or resurrect a consumed reset.
        return None, False
    reset = reading.reset_at
    prior_reset = old.get("reset")
    rolled = prior_reset is not None and (
        at >= prior_reset
        or (reset is not None and reset > prior_reset + sprint.RESET_JITTER_S)
    )
    # Retain missing metadata only until a sample consumes the known reset.
    if reset is None and not rolled:
        reset = prior_reset
    pct = reading.pct
    previous[name] = {"pct": pct, "reset": reset, "at": at}
    return at, pct > 0 and (rolled or pct > old.get("pct", 0))


def observe(state, readings, policy, now):
    """Any account can prove spend. Only a complete sweep can prove an idle week."""
    due = state.setdefault("due", now + WEEK)
    previous = state.setdefault("usage", {})
    covered = bool(readings)
    for name, (harness, reading) in readings.items():
        at, spent = _sample(previous, name, reading, now)
        if at is None or at < due:
            covered = False
        if spent:
            state["spent"] = True
            if reading.pct >= getattr(policy, harness + "_pct"):
                state["crossing"] = {"kind": harness + " threshold", "pct": reading.pct}
    if now - state.get("last_start", now - WEEK) < WEEK:
        return None
    if not state.get("spent"):
        if now >= due and covered:
            state["due"] = now + WEEK
        return None
    if now >= due or state.get("crossing"):
        return {"key": f"weekly:{int(now)}", "end": now,
                **state.get("crossing", {"kind": "weekly fallback"})}
    return None


def _readings(cfg, governors, now, alert):
    readings = {}
    # Reader construction can fail before tend passes us the live governors.
    names = set(governors)
    policy = getattr(cfg, "governor", None)
    if policy and policy.active:
        names.update({"base", *policy.by_harness})
        for account in cfg.accounts.values():
            if account.default:
                names.discard("base" if account.harness == "claude" else account.harness)
    names.update(cfg.accounts)
    for name in sorted(names):
        account = cfg.accounts.get(name)
        harness = account.harness if account else ("claude" if name == "base" else name)
        if harness not in ("codex", "claude"):
            continue
        try:
            gov = governors[name]
            reading = gov.reader.read_all()["seven_day"]
            if (reading.lost(now, gov.policy.max_age_seconds)
                    or type(reading.pct) not in (int, float) or not 0 <= reading.pct <= 100
                    or (reading.reset_at is not None and
                        (not math.isfinite(reading.reset_at) or reading.reset_at <= now))):
                raise ValueError("unusable reading")
            readings[name] = harness, reading
        except Exception:
            # A broken sibling must not veto a valid crossing.
            readings[name] = harness, None
            alert(f"{name} seven_day usage UNKNOWN")
    if not any(reading is not None for _, reading in readings.values()):
        alert("no usable seven_day readings")
    return readings


def _report_url(notes):
    match = re.search(r"^Report URL:[ \t]+(https?://\S+)[ \t]*$",
                      notes or "", re.IGNORECASE | re.MULTILINE)
    if not match:
        return None
    try:
        url = urlsplit(match[1])
        host = url.hostname
        if not host or url.port == 0 or url.netloc.endswith(":") or "@" in url.netloc:
            return None
        if "[" in url.netloc:
            if not re.fullmatch(r"\[[^]]+\](?::[0-9]+)?", url.netloc):
                return None
            ipaddress.IPv6Address(host)
        elif re.fullmatch(r"[0-9.]+", host):
            ipaddress.IPv4Address(host)
        else:
            domain = host.encode("idna").decode("ascii").removesuffix(".")
            label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
            if len(domain) > 253 or not all(
                    re.fullmatch(label, part) for part in domain.split(".")):
                return None
    except ValueError:
        return None
    return match[1]


def _follow_up(state, tracker, inbox, cards, panes, now, alert, save):
    for ident, report in list(state.get("reports", {}).items()):
        owner = report["owner"]
        try:
            item = exact(tracker, ident)
            if item.status == "closed":
                link = _report_url(item.notes)
                if not link or any(
                        exact(tracker, lane).status != "closed"
                        for lane in report["lanes"].values()):
                    alert(f"{ident} closed without report URL or completed lanes")
                    continue
                inbox.deliver_once(report["podcast"],
                                   f"Weekly retro {ident} complete. Use {link} "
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
