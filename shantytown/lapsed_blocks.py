"""Project pending Seeds events onto re-check duties under the reminder lock.

An inbox receipt retires delivery only. A verified re-check or a subsequent
ready event retires the duty. Displays never query the board.
"""
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import time

from .files import write_json_atomic


# Only rotate when the batch cannot prove which items changed.
HELD_REREADS = 5


class NotCurrent(ValueError):
    """An exact read answered, and the item does not match its pending unlock."""


def _path(root):
    return Path(root) / "notify" / "lapsed-blocks.json"


def _read(root):
    try:
        rows = json.loads(_path(root).read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(rows, dict):
        raise ValueError("invalid lapse ledger")
    return rows


def _time(value):
    date = datetime.fromisoformat(value)
    if date.tzinfo is None:
        raise ValueError("timestamp requires a zone")
    return date.astimezone(timezone.utc)


def _state(tracker, identifier):
    tracker._unlock_target(identifier)
    result = tracker._bd("show", identifier, "--json")
    if result.returncode:
        raise RuntimeError("gate read UNKNOWN")
    row, = json.loads(result.stdout)
    gates = row["gates"]
    if row["id"] != identifier or gates["status"] != "exact" or not isinstance(gates["gates"], list):
        raise ValueError("gate identity or completeness UNKNOWN")
    return row, gates["gates"]


def _lapse(row, gates):
    if gates and all(g["state"] == "lapsed" for g in gates):
        return max(_time(g["recheck_at"]) for g in gates)
    return None


def _held(root):
    """Retained verdicts. An unreadable file holds nothing: exact reads resume."""
    if os.environ.get("ST_UNLOCK_READ_HOLD", "1").strip() == "0":
        return None
    try:
        rows = json.loads(_path(root).with_name("unlock-held.json").read_text())
        return {key: row for key, row in rows.items()
                if type(row["revision"]) is int and isinstance(row["episode"], str)
                and isinstance(row["reason"], str) and type(row["read_at"]) is float
                # Earlier readers held ready events indefinitely. Revalidate
                # those once before allowing receipt-backed acknowledgement.
                and row["reason"] != "open item with lapsed gates"
                and 0 <= row["read_at"] <= time.time()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def _unchanged(tracker, latest, held, log):
    """Held items that need no exact read this sweep. The rest are read afresh."""
    same = [key for key, (_, event) in latest.items()
            if key in held and held[key]["episode"] == event["episode"]]
    if not same:
        return set()
    try:
        # Without a batch projection there is no cheap proof of "unchanged".
        if not tracker._use_remote_projection():
            return set()
        from .seeds_plate import item_revisions
        current = item_revisions(tracker.prove_store(), same, timeout=tracker.timeout)
    except Exception as exc:
        # Not a proof of change either. The rotation below still reads some.
        log(f"unlock revisions UNKNOWN ({type(exc).__name__}); rotating exact reads only")
        same.sort(key=lambda key: (held[key]["read_at"], key))
        return set(same[HELD_REREADS:])
    return {key for key in same if current.get(key) == held[key]["revision"]}


def project(root, tracker, events, reg, panes, log, *, target=None):
    # Only the newest pending generation can describe the current gate set.
    latest = {}
    for event in events:
        key = event["id"]
        generation = int(event["episode"].rsplit(":", 1)[1])
        if key not in latest or generation > latest[key][0]:
            latest[key] = generation, event
    if not latest:
        return []
    duties = _read(root)
    routed = []
    held = _held(root)
    if held and target is None:
        # A targeted reaction cannot prove other events have disappeared.
        held = {key: row for key, row in held.items() if key in latest}
    skip = _unchanged(tracker, latest, held, log) if held else set()
    if skip:
        reasons = sorted({held[key]["reason"] for key in skip})
        log(f"unlock UNKNOWN for {len(skip)} unchanged items ({'; '.join(reasons)}), "
            f"ACK held, exact read deferred: {', '.join(sorted(skip))}")
    for key, (_, event) in latest.items():
        if key in skip:
            continue
        row = None
        if held:
            held.pop(key, None)
        try:
            row, gates = _state(tracker, key)
            at = _lapse(row, gates)
            if at and row["status"] in ("blocked", "open"):
                if at > _time(event["observed_at"]) or type(row["priority"]) is not int:
                    raise NotCurrent("lapse does not match its event")
                owner = row["assignee"]
                card = None
                if owner:
                    try:
                        card = reg.get(owner)
                    except LookupError:
                        pass
                recipient = owner if card and card.pane and panes.exists(card.pane) else None
                if row["status"] == "open":
                    # Reopening preserves gate history. Deliver the unlock so
                    # the producer can retire it against a real inbox receipt.
                    duties.pop(key, None)
                    routed.append(dict(event, recipient=recipient))
                else:
                    duties[key] = dict(episode=event["episode"], owner=owner,
                                       priority=row["priority"], at=at.isoformat())
                    routed.append(dict(event, recipient=recipient, lapsed=True))
            elif row["status"] == "open" and not gates:
                duties.pop(key, None)
                routed.append(event)
            else:
                states = "/".join(sorted({str(g["state"]) for g in gates})) or "no"
                raise NotCurrent(f"{row['status']} item with {states} gates")
        except NotCurrent as exc:
            log(f"unlock {key} UNKNOWN (ValueError: {exc}), ACK held")
            # An active gate lapses by time alone, with no new revision to see.
            if (held is not None and type(row.get("revision")) is int
                    and all(g["state"] == "lapsed" for g in gates)):
                held[key] = dict(episode=event["episode"], revision=row["revision"],
                                 reason=str(exc), read_at=time.time())
        except Exception as exc:
            log(f"unlock {key} UNKNOWN ({type(exc).__name__}), ACK held")
    write_json_atomic(_path(root), duties)
    if held is not None:
        write_json_atomic(_path(root).with_name("unlock-held.json"), held)
    return routed


def digest(root, *, owner=None, live=None, stop=False):
    """Return oldest first, with a separate priority list for ranking."""
    if root is None:
        return "", False
    try:
        rows = _read(root)
        keys = sorted((k for k, d in rows.items() if owner is None or d["owner"] == owner),
                      key=lambda k: (rows[k]["at"], k))
        if not keys:
            return "", False
        urgent = [k for k in keys if rows[k]["priority"] <= 1]
        scope = "board-wide" if owner is None else "on your plate"
        text = f"{len(keys)} lapsed blocks {scope} — re-check blocker " + ", ".join(keys[:5])
        if live is not None:
            down = [k for k in keys if rows[k]["owner"] not in live]
            if down:
                text += "\nNeeds live owner — " + ", ".join(down[:5])
            if urgent:
                text += "\nP0/P1 re-check blocker — " + ", ".join(urgent[:5])
        if stop:
            # Do not block every subsequent Stop for the same set of episodes.
            identity = hashlib.sha256(str(owner).encode()).hexdigest()
            path = _path(root).with_name(f"lapse-stop-{identity}.json")
            episodes = [rows[k]["episode"] for k in keys]
            with path.with_suffix(".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                if path.exists() and set(episodes).issubset(json.loads(path.read_text())):
                    return "", False
                write_json_atomic(path, episodes)
        return text, bool(urgent)
    except (OSError, ValueError, KeyError, TypeError):
        return ("" if stop else "Lapsed blocks UNKNOWN"), False


def recheck(root, tracker, identifier, outcome, *, who=None, reason=None, recheck_at=None):
    if outcome == "still-blocked":
        if not (who and who.strip() and reason and reason.strip() and recheck_at
                and _time(recheck_at) > datetime.now(timezone.utc)):
            raise ValueError("supply --who, --reason and a future --recheck-at")
        args = ("gate", identifier, "--who", who, "--reason", reason, "--recheck-at", recheck_at)
    elif outcome == "unblocked" and all(v is None for v in (who, reason, recheck_at)):
        args = ("ungate", identifier)
    else:
        raise ValueError("unexpected re-check arguments")
    path = _path(root)
    with path.with_name("overdue.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        duties = _read(root)
        row, gates = _state(tracker, identifier)
        at = _lapse(row, gates)
        if row["status"] != "blocked" or not at or duties.get(identifier, {}).get("at") != at.isoformat():
            raise ValueError("no matching current lapse")
        tracker._blocker_result(*args)
        after, current = _state(tracker, identifier)
        if outcome == "unblocked":
            verified = after["status"] == "open" and not current
        else:
            verified = after["status"] == "blocked" and any(
                g["state"] == "active" and g["who"] == who and g["reason"] == reason
                and _time(g["recheck_at"]) == _time(recheck_at) for g in current)
        if not verified:
            raise RuntimeError("re-check outcome UNKNOWN, inspect before retry")
        del duties[identifier]
        write_json_atomic(path, duties)
