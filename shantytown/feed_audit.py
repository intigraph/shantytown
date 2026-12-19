"""Durable evidence for the natural haul-feed path (aegis-mxgzh.1).

One tend pass is a window.  Every row carries the same explicit booleans so an
operator can distinguish "eligible but never attempted" from "attempted and
refused" and from a delivery that actually landed.  The file is append-only:
the audit must survive the supervisor process that produced it.
"""
from __future__ import annotations

import json
import os
import re
import stat
import time
import uuid
from pathlib import Path


START_UNACKNOWLEDGED = "START_UNACKNOWLEDGED"


def card_sessions(root, card):
    """Mirror the launch home without rendering settings or touching login state."""
    from .harness import CodexHarness
    from .launched import FilesLaunches
    from .session_storage import configured

    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", card.name):
        raise ValueError("invalid card name")
    program = CodexHarness()
    if program._remote_control(root):
        storage = configured(root)
        state = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
        base = storage.root if storage else state / "shantytown/codex"
        return base / card.name / "sessions"
    base = root / "settings"
    agent = base / program.agent_settings_name(card.name)
    stamp = FilesLaunches(root / "launched").get(card.name)
    # A role launch may still be running after per-agent settings appeared.
    candidates = [agent]
    if re.fullmatch(r"[A-Za-z0-9_-]+", card.role):
        candidates.append(base / program.settings_name(card.role))
    if stamp:
        if card.role == "worker":
            candidates.append(base / program.settings_name("lead"))
        candidates = [p for p in candidates if p.absolute() == Path(stamp.settings).absolute()]
    for path in candidates:
        if path.is_file() or (path.parent / "sessions").is_dir():
            return path.parent / "sessions"
    return None


def card_turn_starts(root, cards):
    from .ephemeral import is_ephemeral_name
    found = set()
    for card in cards:
        if is_ephemeral_name(card.name):
            continue
        try:
            sessions = card_sessions(root, card)
            if sessions is None or sessions.resolve() != sessions.absolute():
                continue
            found.update(pair for pair in codex_turn_starts(sessions) if pair[1] == card.name)
        except (OSError, RuntimeError, TypeError, ValueError):
            continue
    return found


def codex_turn_starts(session_root: Path, *, max_age_s: float = 3600,
                      tail_bytes: int = 1_000_000) -> set[tuple[str, str]]:
    """Return (serve_id, worker) receipts backed by Codex task_started events.

    The marker alone is not a receipt: the same turn must have Codex's own
    task_started event and a UserMessage carrying the marker.
    """
    found: set[tuple[str, str]] = set()
    # A busy session store must not turn a single look into a wait loop.
    deadline = time.monotonic() + 0.25
    for path in Path(session_root).glob("**/*.jsonl"):
        if time.monotonic() >= deadline:
            break
        turns: set[str] = set()
        messages: list[tuple[str, str]] = []
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or time.time() - info.st_mtime > max_age_s:
                continue
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as f:
                if not os.path.samestat(info, os.fstat(fd)):
                    continue
                f.seek(max(0, info.st_size - tail_bytes))
                data = f.read(tail_bytes).decode("utf-8", errors="replace")
            lines = data.splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                row = json.loads(line)
            except (TypeError, ValueError):
                continue
            if not isinstance(row, dict) or not isinstance(row.get("payload"), dict):
                continue
            payload = row["payload"]
            if not isinstance(payload.get("turn_id"), str):
                continue
            if row.get("type") == "event_msg" and payload.get("type") == "task_started":
                if payload.get("turn_id"):
                    turns.add(payload["turn_id"])
            item = payload.get("item") or {}
            if (row.get("type") == "event_msg"
                    and payload.get("type") == "item_completed"
                    and isinstance(item, dict) and item.get("type") == "UserMessage"
                    and isinstance(item.get("content"), list)):
                text = "\n".join(c["text"] for c in item["content"]
                                 if isinstance(c, dict) and isinstance(c.get("text"), str))
                messages.append((payload.get("turn_id", ""), text))
        for turn_id, text in messages:
            if turn_id not in turns:
                continue
            for serve_id, worker in re.findall(
                    r"\[st serve:([0-9A-Za-z_.-]+) worker:([0-9A-Za-z_.-]+)\]", text):
                found.add((serve_id, worker))
    return found


class FeedAudit:
    def __init__(self, root: Path, *, window_id=None):
        self.root = Path(root)
        self.path = self.root / "logs" / "feed-audit.jsonl"
        self._window_id = window_id

    def begin(self) -> str:
        if self._window_id is not None:
            return str(self._window_id()) if callable(self._window_id) else str(self._window_id)
        return f"{time.time_ns()}-{uuid.uuid4().hex[:8]}"

    def record(self, window_id: str, *, leg: str, backend: str = "",
               worker: str = "", item: str = "", eligible: bool = False,
               attempted: bool = False, acted_on: bool = False,
               refused: bool = False, reason: str = "", serve_id: str = "",
               state: str = "", retry_of: str = "") -> None:
        row = {
            "at": time.time(), "window_id": window_id, "leg": leg,
            "backend": backend, "worker": worker, "item": item,
            "eligible": bool(eligible), "attempted": bool(attempted),
            "acted_on": bool(acted_on), "refused": bool(refused),
            "reason": reason,
            "serve_id": serve_id, "state": state, "retry_of": retry_of,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = (json.dumps(row, sort_keys=True) + "\n").encode()
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)

    def acted_on(self, window_id: str, worker: str, item: str) -> bool:
        """True only for a matching landed delivery; malformed rows prove nothing."""
        try:
            for line in self.path.read_text(encoding="utf-8").splitlines():
                try:
                    row = json.loads(line)
                except (TypeError, ValueError):
                    continue
                if (row.get("window_id") == window_id
                        and row.get("worker") == worker
                        and row.get("item") == item
                        and row.get("acted_on") is True):
                    return True
        except OSError:
            return False
        return False

    def new_serve(self) -> str:
        return uuid.uuid4().hex

    def _current_lifecycle(self, row):
        from .stopped import FilesStops
        worker = row.get("worker", "")
        if FilesStops(self.root / "stopped").get(worker) is not None:
            return False
        # Launch stamps are rewritten atomically on every explicit relaunch.
        stamp = self.root / "launched" / f"{worker}.json"
        try:
            return float(row.get("at", 0)) >= stamp.stat().st_mtime
        except FileNotFoundError:
            return True

    def reconcile_turn_starts(self, receipts, *, now=None,
                              timeout_s: float = 30.0, receipt_workers=None) -> list[str]:
        """Advance input_sent serves from Codex evidence; name timed-out serves."""
        now = time.time() if now is None else now
        latest = {row["serve_id"]: row for row in self.rows() if row.get("serve_id")}
        pending = [row for row in latest.values()
                   if row.get("state") in ("input_sent", START_UNACKNOWLEDGED)
                   and (receipt_workers is None or row.get("worker") in receipt_workers)
                   and self._current_lifecycle(row)]
        if not pending:
            return []
        if callable(receipts):
            receipts = receipts({row["worker"] for row in pending})
        unacked = []
        for row in pending:
            serve_id = row["serve_id"]
            state = row.get("state")
            worker = row.get("worker", "")
            expired = now - float(row.get("at", now)) >= timeout_s
            if state == "input_sent" and not expired and (serve_id, worker) in receipts:
                self.record(row.get("window_id", ""), leg="receipt",
                            backend=row.get("backend", ""), worker=worker,
                            item=row.get("item", ""), acted_on=True,
                            serve_id=serve_id, state="turn_started",
                            retry_of=row.get("retry_of", ""),
                            reason="Codex task_started + matching UserMessage marker")
            elif state == "input_sent" and expired:
                self.record(row.get("window_id", ""), leg="receipt",
                            backend=row.get("backend", ""), worker=worker,
                            item=row.get("item", ""), refused=True,
                            serve_id=serve_id, state=START_UNACKNOWLEDGED,
                            retry_of=row.get("retry_of", ""),
                            reason="no matching Codex task_started receipt before deadline")
                unacked.append(serve_id)
                state = START_UNACKNOWLEDGED
            if state == START_UNACKNOWLEDGED and (serve_id, worker) in receipts:
                self.record(row.get("window_id", ""), leg="receipt",
                            backend=row.get("backend", ""), worker=worker,
                            item=row.get("item", ""), refused=True,
                            serve_id=serve_id, state="late_turn_started",
                            retry_of=row.get("retry_of", ""),
                            reason="late receipt cannot revive a terminal serve")
        return unacked

    def rows(self):
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        rows = []
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
        return rows

    def recoveries(self, window_id, *, page, threshold=2, receipt_workers=None,
                   item_current=None):
        """Retain failures until a matching turn, independent of idle census resets.

        A child delivery consumes its parent's retry exactly once. A failed child
        becomes a new recovery request; late starts clear the worker's episode
        without pretending the original terminal serve succeeded on time.
        item_current returns False for obsolete work, None for unreadable work;
        unreadable work retains failures and is explicitly marked in the page.
        """
        from .ephemeral import is_ephemeral_name
        failures = {}
        pending = {}
        unreadable = {}
        retried = set()
        paged = set()
        rows = self.rows()
        last_turn = {}
        for row in rows:
            if row.get("state") in ("turn_started", "late_turn_started"):
                worker = row.get("worker", "")
                last_turn[worker] = max(last_turn.get(worker, 0), row["at"])
        for row in rows:
            worker = row.get("worker", "")
            if (not worker or is_ephemeral_name(worker)
                    or not self._current_lifecycle(row)
                    or row.get("at", 0) < last_turn.get(worker, 0)
                    or (receipt_workers is not None and worker not in receipt_workers)):
                continue
            state = row.get("state")
            if state == "input_sent" and row.get("retry_of"):
                retried.add(row["retry_of"])
            elif state in ("turn_started", "late_turn_started"):
                failures.pop(worker, None)
                pending.pop(worker, None)
                paged.discard(worker)
            elif state == START_UNACKNOWLEDGED:
                if item_current is not None:
                    current = item_current(worker, row.get("item", ""))
                    if current is False:
                        continue
                    if current is None:
                        unreadable[worker] = row.get("item", "")
                failures.setdefault(worker, {})[row["serve_id"]] = row
                pending[worker] = row
            elif state == "unacked_paged":
                paged.add(worker)
        for worker, serves in failures.items():
            if len(serves) >= threshold and worker not in paged:
                latest = next(reversed(serves.values()))
                item = latest.get("item", "")
                first = min(row["at"] for row in serves.values())
                from datetime import datetime, timezone
                since = datetime.fromtimestamp(first, timezone.utc).isoformat()
                summary = (f"START_UNACKNOWLEDGED: {worker}: {len(serves)} serves "
                           f"since {since}; latest item {item} "
                           f"(serve {latest['serve_id']})")
                if worker in unreadable:
                    summary += f"; item {unreadable[worker]} UNREADABLE"
                if page(summary) is not None:
                    self.record(window_id, leg="recovery", worker=worker,
                                item=item, state="unacked_paged", acted_on=True,
                                reason=summary)
        return {w: row for w, row in pending.items()
                if row["serve_id"] not in retried}

    def metrics(self):
        from .stopped import FilesStops
        stops = FilesStops(self.root / "stopped")
        counts = {}
        for row in self.rows():
            if (row.get("state") == START_UNACKNOWLEDGED
                    and stops.get(row.get("worker", "")) is None):
                worker = row.get("worker", "")
                counts.setdefault(worker, set()).add(row["serve_id"])
        return ''.join('st_feed_start_unacknowledged_total{worker='
                       + json.dumps(worker) + '} ' + str(len(serves)) + '\n'
                       for worker, serves in sorted(counts.items()))
