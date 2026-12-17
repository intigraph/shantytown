"""Claude API-error notification; never retries, types, or cycles a pane."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import time

from .safeguard import _save, _REQUEST

#: Clean Stops in the held launch that downgrade a safety hold to an alert.
#: The 2026-12 incident: a /cleared session worked normally for a day while the
#: hold, keyed on the launch, still swallowed every wake and escalation to it.
RECOVERY_STOPS = 3
#: A hold older than this pages the operator, and a page repeats at this pace.
#: The administrator's own hold pages at once: nobody above it reads its notice.
PAGE_AFTER = 30 * 60
RECOVERED = "safeguard-recovered"


def classify(payload):
    # A safety refusal always wins over a coincident limit/auth error.
    if "safeguards" in payload.get("last_assistant_message", "").lower():
        return "safeguard-blocked"
    return {"rate_limit": "limited", "authentication_failed": "auth-dead"}.get(
        payload.get("error"), "stop-failure")


def _launch(root, agent):
    try:
        return str((Path(root) / "launched" / f"{agent}.json").stat().st_mtime_ns)
    except FileNotFoundError:
        return "UNKNOWN"


def _path(root, agent):
    return Path(root) / "stop-failures" / (hashlib.sha256(agent.encode()).hexdigest() + ".json")


def state(root, agent):
    """Latest failure for this launch; a human relaunch retires its hold.

    Missing launch provenance does not clear a hold. Corrupt state holds loudly.
    This is not an after-turn stop: it never kills the process.
    """
    if root is None:
        return ""
    path = _path(root, agent)
    try:
        record = json.loads(path.read_text())
        launch = _launch(root, agent)
        if launch != "UNKNOWN" and record["launch"] != "UNKNOWN" and record["launch"] != launch:
            return ""
        return record["verdict"]
    except FileNotFoundError:
        return ""
    except (OSError, ValueError, KeyError):
        return "safeguard-blocked"


def pane_state(root, pane):
    if root is None or not (Path(root) / "stop-failures").exists():
        return ""
    from .files import FilesRegistry
    cards = FilesRegistry(Path(root) / "crew").all().exact()
    owners = [card for card in cards if card.pane == pane]
    return state(root, owners[0].name) if len(owners) == 1 else ""


def clear_recovered(root, agent, payload=None):
    """A successful Stop retires a transient API error and can downgrade a hold.

    A safety hold is never deleted here. It becomes an alert (RECOVERED, which
    holds no delivery) once the launch shows it works again: a fresh
    conversation (/clear mints a new session_id) or RECOVERY_STOPS clean Stops.
    Before that, the hold kept suppressing every delivery to a session that had
    already recovered. Returns the downgrade note, or "".
    """
    current = state(root, agent)
    path = _path(root, agent)
    if current != "safeguard-blocked":
        if current != RECOVERED:
            path.unlink(missing_ok=True)
        return ""
    try:
        record = json.loads(path.read_text())
        stops = int(record.get("stops_after", 0)) + 1
    except (OSError, ValueError, TypeError, AttributeError):
        return ""  # an unreadable hold stays a hold, loudly, via state()
    blocked = (record.get("payload") or {}).get("session_id")
    session = (payload or {}).get("session_id") if isinstance(payload, dict) else None
    if blocked and session and session != blocked:
        reason = "a fresh conversation in the held launch stopped cleanly"
    elif stops >= RECOVERY_STOPS:
        reason = f"{stops} clean Stops after the block"
    else:
        record["stops_after"] = stops
        _save(path, record)
        return ""
    record.update(stops_after=stops, verdict=RECOVERED,
                  downgraded={"at": _now_iso(), "reason": reason})
    _save(path, record)
    return (f"safeguard hold on {agent} downgraded to an alert ({reason}); "
            f"deliveries resume. Review, then: st agent failure --clear {agent} --reason ...")


def _now_iso(now=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if now is None else now))


def clear(root, agent, *, reason, by, now=None):
    """The reviewed end of a hold: retire the record and keep a receipt.

    There was no way to do this but a hand `mv`, so the administrator's own
    hold had no reviewer at all. The record moves to stop-failures.retired/
    with the receipt inside it, and the receipt is also appended to
    receipts.jsonl there. Raises LookupError when there is nothing to clear.
    """
    import fcntl
    if not str(reason or "").strip():
        raise ValueError("a clear needs a --reason")
    directory = Path(root) / "stop-failures"
    path = _path(root, agent)
    if not path.exists():
        raise LookupError(f"no stop-failure record for {agent}")
    retired = Path(root) / "stop-failures.retired"
    retired.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        raw = path.read_text()
        try:
            record = json.loads(raw)
            if not isinstance(record, dict):
                raise ValueError("not an object")
        except ValueError:
            record = {"agent": agent, "verdict": "safeguard-blocked", "unreadable": raw[:4096]}
        at = _now_iso(now)
        receipt = {"kind": "stop-failure-clear", "agent": agent, "verdict": record.get("verdict"),
                   "requests": record.get("requests", []), "cleared_by": by,
                   "reason": str(reason).strip(), "cleared_at": at}
        stamp = at.replace("-", "").replace(":", "")
        name = f"{hashlib.sha256(agent.encode()).hexdigest()[:16]}-{stamp}.json"
        target = retired / name
        _save(target, dict(record, cleared=receipt))
        with (retired / "receipts.jsonl").open("a") as out:
            out.write(json.dumps(dict(receipt, record=name), sort_keys=True) + "\n")
            out.flush()
            os.fsync(out.fileno())
        path.unlink()
        return dict(receipt, record=str(target))


def held_since(root, agent):
    """Epoch seconds the current safety hold began, or None without a hold."""
    if state(root, agent) != "safeguard-blocked":
        return None
    path = _path(root, agent)
    try:
        value = json.loads(path.read_text()).get("at")
        if isinstance(value, (int, float)):
            return float(value)
    except (OSError, ValueError, AttributeError):
        pass
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def page_operator(root, agent, *, administrator, deliver, now=None):
    """Page the operator about a safety hold nobody else can review.

    A hold suppresses every delivery to the held agent, and its notice goes to
    the administrator. When the administrator is the one held, that notice
    waits on itself: 33 hours of silence in the 2026-12 incident. So the
    administrator's hold pages at once, any other hold pages after PAGE_AFTER,
    and both re-page every PAGE_AFTER until the hold is cleared or downgraded.
    The page time is reserved before delivery, so an uncertain delivery is not
    retried before the next re-page. Returns True when a page was sent.
    """
    import fcntl
    now = time.time() if now is None else now
    since = held_since(root, agent)
    if since is None:
        return False
    if agent != administrator and now - since < PAGE_AFTER:
        return False
    path = _path(root, agent)
    with (Path(root) / "stop-failures" / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        record = json.loads(path.read_text())
        last = record.get("paged_at")
        if isinstance(last, (int, float)) and now - last < PAGE_AFTER:
            return False
        record.update(paged_at=now, pages=int(record.get("pages", 0)) + 1)
        _save(path, record)
    minutes = int((now - since) // 60)
    who = "the administrator" if agent == administrator else "a crew agent"
    text = (f"PAGE: {who} {agent} has been held safeguard-blocked for {minutes}m; every "
            f"wake, escalation and tend delivery to it is suppressed. requests="
            f"{','.join(record.get('requests', [])[:2]) or 'UNKNOWN'}. Review, then "
            f"`st agent failure --clear {agent} --reason ...` restores delivery.")
    receipt = deliver(text)
    if not receipt:
        raise RuntimeError(f"operator page for {agent}: durable receipt UNKNOWN")
    return True


def verify_wiring(root, agent, pane, cmdline_reader):
    """Require live --settings selection AND verified launch snapshot bytes."""
    from .launched import FilesLaunches
    from .runtime import settings_path_in_cmdline
    import shlex
    if not callable(cmdline_reader):
        return "unknown"
    try:
        cmdline = cmdline_reader(pane)
        if not cmdline:
            return "unknown"
        path = settings_path_in_cmdline(cmdline)
        if path is None:
            return "missing"
        launches = FilesLaunches(Path(root) / "launched")
        stamp = launches.get(agent)
        snapshot = launches.snapshot(agent)
        if stamp is None or snapshot is None or Path(stamp.settings).resolve() != Path(path).resolve():
            return "unknown"
        settings = json.loads(snapshot)
        for entry in settings.get("hooks", {}).get("StopFailure", []):
            if entry.get("matcher") not in (None, "", ".*"):
                continue
            for hook in entry.get("hooks", []):
                words = shlex.split(hook.get("command", ""))
                if (hook.get("type") == "command" and hook.get("async") is True
                        and "-m" in words):
                    i = words.index("-m")
                    if words[i + 1:i + 2] != ["shantytown.stop_failure"]:
                        continue
                    if "--root" in words and Path(words[words.index("--root") + 1]).resolve() == Path(root).resolve():
                        return "verified"
        return "missing"
    except (OSError, ValueError, TypeError, IndexError):
        return "unknown"


PLATE_TIMEOUT = 2.0


def _plate_snapshot(plate, agent):
    # This dependency is read-only. An unresponsive tracker must not consume
    # the async hook's entire lifetime before the durable notification exists.
    import queue
    import threading
    result = queue.Queue(maxsize=1)
    def read():
        try:
            result.put(plate(agent))
        except Exception:
            result.put((None, "?"))
    threading.Thread(target=read, daemon=True).start()
    try:
        return result.get(timeout=PLATE_TIMEOUT)
    except queue.Empty:
        return None, "?"


def capture(root, agent, payload, *, to, events, plate, deliver, rose=False, detail_note=None):
    """Persist payload before external reads/delivery; injected fixture seams.

    `to` is the stop recipient route_recipient chose (the card's lead, or the
    administrator when it rose); `deliver` must already target the same name.
    """
    import fcntl
    directory = Path(root) / "stop-failures"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    verdict = classify(payload)
    ids = sorted(set(_REQUEST.findall(payload.get("last_assistant_message", ""))))
    event_key = "stop-failure:" + hashlib.sha256(json.dumps(
        [agent, payload], sort_keys=True).encode()).hexdigest()
    with (directory / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = directory / (hashlib.sha256(agent.encode()).hexdigest() + ".json")
        # Never let a subsequent generic API error clear a safety hold.
        kept = {}
        if state(root, agent) == "safeguard-blocked":
            verdict = "safeguard-blocked"
            try:
                previous = json.loads(path.read_text())
                # A repeat failure must not restart the page clock or re-page.
                kept = {k: previous[k] for k in ("at", "paged_at", "pages") if k in previous}
            except (OSError, ValueError, TypeError, AttributeError):
                kept = {}
        record = {"kind": "stop-failure", "agent": agent, "launch": _launch(root, agent),
                  "at": time.time(), "payload": payload, "verdict": verdict, "requests": ids,
                  "plate": "UNKNOWN", **kept}
        _save(path, record)
        item, item_status = _plate_snapshot(plate, agent)
        record.update(plate=item, item_status=item_status)
        _save(path, record)
        detail = json.dumps({"kind": "stop-failure", "verdict": verdict, **payload,
                             **({"routing": detail_note} if detail_note else {})}, sort_keys=True)
        events.persist(to, agent, "stop-failure", rose, item=item,
                       item_status=item_status, detail=detail, key=event_key,
                       kind="stop-failure", error=payload.get("error", "unknown"),
                       error_details=payload.get("error_details"),
                       last_assistant_message=payload.get("last_assistant_message"))
        # Limit/auth paths are consumed by tend; all other failures also reach
        # the durable inbox, independent of the recipient's Stop hook.
        if verdict in ("limited", "auth-dead"):
            return record
        _notify_record(root, record, deliver)
        return record


def _notify_record(root, record, deliver, log=lambda text: None):
    """Use the same durable reservation for hook and scheduled reconciliation."""
    from .safeguard import notify
    agent, payload = record["agent"], record["payload"]
    ids = sorted(set(_REQUEST.findall(payload.get("last_assistant_message", ""))))
    event_key = "stop-failure:" + hashlib.sha256(json.dumps(
        [agent, payload], sort_keys=True).encode()).hexdigest()
    def clip(value, size):
        return str(value).encode("utf-8")[:size].decode("utf-8", errors="ignore")
    text = (f"{record['verdict']} agent={clip(agent, 32)}; error={clip(payload.get('error', 'unknown'), 40)}; "
            f"requests={','.join(ids[:2]) or 'UNKNOWN'}; plate={clip(record.get('plate') or 'UNKNOWN', 64)}. "
            "No automatic recovery; inspect saved stop-failure metadata.")
    return notify(root, agent, ids, event_key, text, record, deliver, log)


def reconcile(root, agent, deliver, log):
    """A hold is not a receipt: resume only an absent notification attempt.

    notify owns the shared reservation lock. Pending/UNKNOWN attempts stay loud
    without replay, including a lost reply after an inbox write. No pane needed.
    """
    if state(root, agent) != "safeguard-blocked":
        return False
    path = _path(root, agent)
    record = json.loads(path.read_text())
    if record["agent"] != agent or not isinstance(record["payload"], dict):
        raise ValueError("stop-failure notification provenance UNKNOWN")
    return _notify_record(root, record, deliver, log)


def _fall_back(reg, exc):
    """Route UNKNOWN: the administrator, loudly -- never a lost notice."""
    from .tier import find_administrator
    administrator = find_administrator(reg)
    if not administrator:
        raise ValueError(f"stop recipient UNKNOWN ({exc}) and administrator UNKNOWN") from None
    note = f"lead route UNKNOWN ({type(exc).__name__}: {exc}); fell back to administrator"
    print(f"stop-failure: {note}", file=sys.stderr)
    return administrator, True, note


def route_recipient(reg, agent, lead_is_up, catalog=None):
    """Who receives this StopFailure: the SAME answer an ordinary stop gets.

    This hook used to hard-code find_administrator, so franklin's safeguard
    stop reached sattler while every ordinary stop that evening reached its lead
    harding (aegis-rr3). Route through tier.route_stop with the same liveness
    predicate; the administrator is the recipient only when route_stop rises
    (lead down / unreachable), or when the route itself cannot be read. That
    last case catches ANY exception, not just the lookup family: the old
    recipient read was local-only find_administrator, and a tmux or graph error
    inside the liveness predicate must not now cost the safety hold and the
    notice (review of #762). Returns (to, rose, note).
    """
    from .tier import route_stop
    try:
        routing = route_stop(reg, agent, lead_is_up=lead_is_up, catalog=catalog)
    except Exception as exc:
        return _fall_back(reg, exc)
    note = None
    if routing.rose:
        reason = routing.reason.value if routing.reason else "rose"
        note = f"{reason}: {routing.detail}" if routing.detail else reason
    return routing.to, routing.rose, note


def resolve_recipient(reg, agent, root, panes):
    """main's route read, every external step inside the fallback.

    with_remote_lead reaches Quipu for an off-host lead and lets backend
    failures propagate by design; building the liveness predicate or reading
    the deployment catalog can fail too. Any of those used to escape to main's
    outer except before capture() ran, so no safeguard-blocked hold was written
    and nobody was told (review of #762). Here they fall back to the
    administrator like an unreadable route.
    """
    from . import stop_event
    from .routing_identity import with_remote_lead
    from .tier import deployment_catalog
    try:
        try:
            routed = with_remote_lead(reg, agent, root)
        except LookupError:
            routed = reg  # route_recipient reports the unresolved lead and falls back.
        lead_is_up = stop_event._lead_is_up(routed, panes)
        catalog = deployment_catalog(root)
    except Exception as exc:
        return _fall_back(reg, exc)
    return route_recipient(routed, agent, lead_is_up, catalog)


def main(argv=None):
    """Async, bounded notification hook. No model-facing output/continuation."""
    from types import SimpleNamespace
    from . import cli, stop_event
    from .events import FilesEvents
    from .files import FilesRegistry
    from .tmux import Tmux, declared_socket
    args = list(sys.argv[1:] if argv is None else argv)
    root = stop_event._root(args)
    try:
        raw = sys.stdin.read(65537)
        if len(raw) > 65536:
            raise ValueError("StopFailure payload exceeds 64KiB")
        payload = json.loads(raw)
        if not isinstance(payload, dict) or payload.get("hook_event_name") != "StopFailure":
            raise ValueError("not a StopFailure payload")
        for field in ("error", "error_details", "last_assistant_message", "session_id"):
            if field != "error" and payload.get(field) is None:
                payload.pop(field, None)
            if field in payload and not isinstance(payload[field], str):
                raise ValueError(f"invalid {field}")
        # Capture only documented error fields, never transcript content/files.
        payload = {k: payload[k] for k in ("error", "error_details", "last_assistant_message", "session_id") if k in payload}
        reg = FilesRegistry(root / "crew")
        panes = Tmux(socket=declared_socket(root), root=root)
        agent = stop_event._stop_identity(reg, panes, os.environ.get("SHANTY_AGENT", ""))
        if not agent:
            raise ValueError("agent identity unavailable")
        reg.get(agent)  # exact registry identity, including outside tmux
        to, rose, note = resolve_recipient(reg, agent, root, panes)
        options = SimpleNamespace(root=root, backend=None)
        inbox = cli._inbox(options, default="beads")
        def deliver(text):
            return inbox.deliver(to, text, frm="st-stop-failure").id
        capture(root, agent, payload, to=to, rose=rose, detail_note=note,
                events=FilesEvents(root / "events"),
                plate=lambda name: stop_event._plate_of(root, name)[:2], deliver=deliver)
    except Exception as exc:
        print(f"stop-failure UNKNOWN ({type(exc).__name__}): {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
