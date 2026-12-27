"""Tell the triage recipient about every NEW seed, batched, with its likely duplicates.

The operator 2026-11-27, verbatim: "I feel st should notify you when new seeds are
created so you can prioritize and also reject or modify or link to others".
Before this, a new seed reached the administrator only through a hand sweep or a
ranking check, so duplicates, unranked items and missing links piled up (the
backlog stood at 296 against a 200 cap).

The board's creation order is the change feed: each tend pass reads the items
created after the last cursor, so a seed is seen once whoever made it (`st task`,
a bare `sd create`, a scheduled seed). A hook on `st task` alone would miss every
other creator. The sweep then delivers ONE notice per burst:

  pending   new items wait until the burst has been quiet for WINDOW seconds,
            or until the oldest has waited MAX_WAIT, so five creates in a row
            are one notice, not five.
  flushed   one push to the triage recipient: id, title, priority, labels,
            creator, and the top RELATED_TOP likely duplicates or related open
            items, with the four dispositions spelled out.

Excluded: inbox pointer seeds (`inbox.is_board_message`, or the `inbox` label) and
ephemeral job reports. They are delivery mechanics, not work to rank.

Related items are scored here, from the listing already in hand, by title and
description word overlap. No second service is asked, so a down search index
cannot hide a duplicate or stall the notice; it is a hint, and the notice says so.

FAIL OPEN, like every tend sweep: an unreadable board is logged and retried. The
cursor advances and the pending batch clears ONLY after the push landed, so an
unreachable recipient pane leaves the batch for the next pass.

The first pass has no cursor. It records the newest creation time and notifies
nothing: announcing the whole existing backlog as "new" would be one useless wall.

The cursor is a FLOOR minus LOOKBACK, not a hard edge, and the seen set (not the
cursor) is what dedupes. The first version skipped every row stamped before the
cursor, so a seed whose created_at precedes the last flush but first reaches the
listing after it (clock skew between creating hosts, a slow commit, a store newly
added to tracker.repos, an imported item) was never announced. Only a row stamped
more than LOOKBACK before the cursor is still out of reach.

A notice lists at most LISTED_CAP seeds; the rest stay pending for the next pass,
so every seed is NAMED to the recipient, never just counted.

Burst timing (WINDOW, MAX_WAIT) runs on first_seen: the created_at stamp, clamped
to no later than the pass that first saw the seed. On the raw stamp, a seed
stamped in the future by a skewed host kept a burst "not quiet" and "not
overdue" until its stamp passed, so MAX_WAIT bounded nothing. Clamping (rather
than the bare first-seen time) keeps an ordinary seed flushing on the first pass
after its burst went quiet. For the same reason the cursor never moves past the
sweep's own clock.

State that is unreadable is not the same as state that is missing. Missing means
first run: baseline. Corrupt is moved aside, logged, and recovered with an empty
seen set at a cursor of now, so every seed inside LOOKBACK is announced again: a
duplicate notice is cheaper than a lost seed. (The first version re-announced
only the last day, which lost a pending late-listed seed stamped earlier.)

Every pass that changes anything logs ONE accounting line: rows listed, ids
first seen, ids passed over with their reason (once each), and for a notice that
landed each id's creation-to-notice lag. A field check found ids it could not
account for and could not tell a skipped board message from a lost seed; the
line makes the answer a count instead of an inference. A board read failure keeps
its own line, so lag and read failures are measured separately.

A stand-in host (owner unreachable) does NOT announce. Its notify state is its
own, so when the owner returned it re-announced every seed the stand-in had sent.
The owner's cursor already covers the outage, so it catches up on return, but
only for seeds stamped within LOOKBACK of that cursor: an owner outage longer
than LOOKBACK drops the seeds stamped before the floor.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

WINDOW = 120            # quiet seconds that close a burst
MAX_WAIT = 600          # a steady trickle still flushes at least this often
RELATED_TOP = 3
RELATED_MIN = 0.2       # Jaccard floor; below it a "match" is shared filler words
LISTED_CAP = 20         # items spelled out in one notice; the rest wait a pass
LOOKBACK = 7 * 86400    # how far before the cursor a late-listed seed still counts
_WORD = re.compile(r"[a-z0-9][a-z0-9_-]{2,}")
_STOP = frozenset(
    "the and for with from that this into when then than not are was were its "
    "has have but can all any each one new st via per use"
    .split())


def _time(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _labels(row: dict) -> list[str]:
    raw = row.get("labels") or []
    if isinstance(raw, str):
        raw = raw.split(",")
    return [str(label).strip() for label in raw if str(label).strip()]


def exclusion(row: dict) -> str | None:
    """Why `row` is mechanics rather than work to rank, or None when it is work.

    The reason is logged, so a seed the notice never named can be told apart
    from a lost one: a field check found board messages it could not account for."""
    from .inbox import is_board_message
    title = (row.get("title") or "").lstrip()
    labels = set(_labels(row))
    if is_board_message(title, labels):
        return "board message"
    if title.lower().startswith("[ephemeral"):
        return "job report"
    if any(label.startswith(("ephemeral-report", "job-report")) for label in labels):
        return "job report"
    return None


def excluded(row: dict) -> bool:
    """An inbox pointer or an ephemeral job report: mechanics, not work to rank."""
    return exclusion(row) is not None


def _lag(pending: dict, now: datetime) -> str:
    """Seconds from creation to this notice; the stamp may be skewed, so say so."""
    at = _time(pending.get("at"))
    return f"{int((now - at).total_seconds())}s" if at else "UNKNOWN"


def _words(row: dict) -> frozenset[str]:
    text = f"{row.get('title') or ''} {row.get('description') or ''}".lower()
    return frozenset(w for w in _WORD.findall(text) if w not in _STOP)


def related(row: dict, board: list[dict], top: int = RELATED_TOP) -> list[tuple[str, str, float]]:
    """The `top` open items most like `row`: [(id, title, score)], best first."""
    mine = _words(row)
    if not mine:
        return []
    scored = []
    for other in board:
        if other.get("id") == row.get("id") or other.get("status") == "closed":
            continue
        if excluded(other):
            continue
        theirs = _words(other)
        if not theirs:
            continue
        score = len(mine & theirs) / len(mine | theirs)
        if score >= RELATED_MIN:
            scored.append((score, str(other.get("id")), other.get("title") or ""))
    scored.sort(key=lambda s: (-s[0], s[1]))
    return [(i, t, round(s, 2)) for s, i, t in scored[:top]]


def _creator(row: dict) -> str:
    for key in ("created_by", "creator", "requester", "owner"):
        if row.get(key):
            return str(row[key])
    return "UNKNOWN"


def render(entries: list[dict], now: datetime, held: int = 0) -> str:
    count = len(entries)
    lines = [f"🌱 NEW SEEDS ({count}) — rank, reject (close with reason), modify, or link "
             f"each one this cycle:"]
    for entry in entries:
        priority = entry.get("priority")
        lines.append(
            f"• {entry['id']} P{priority if priority is not None else '?'} "
            f"[{', '.join(entry.get('labels') or []) or 'no labels'}] by {entry['creator']}: "
            f"{(entry.get('title') or '')[:100]}")
        from .directive_rank import details
        lines.append("    " + details(entry))
        for rid, rtitle, score in entry.get("related") or []:
            lines.append(f"    ≈ {rid} ({score}) {rtitle[:80]}")
        if not entry.get("related"):
            lines.append("    ≈ no likely duplicate on the board")
    if held:
        lines.append(f"… {held} more new seed(s) follow in the next notice.")
    lines.append("≈ is word overlap with open items: a lead to check, not a verdict. "
                 "Act with `st work item update <id> --rank/--priority`, "
                 "`st work item close <id>`, or a dependency link.")
    return "\n".join(lines)


class NewSeedNotifier:
    def __init__(self, root, reg, panes, *, push=None, rows=None, now=None, log=None,
                 stand_in=False, directive_reader=None, listed=None):
        self._root = root
        self._listed = listed       # called with each complete listing this sweep reads
        self.path = Path(root) / "notify" / "new-seeds.json"
        self._reg, self._panes = reg, panes
        self._push = push
        self._rows = rows
        self._now = now
        self._log = log or (lambda msg: None)
        self._stand_in = stand_in
        self._directive_reader = directive_reader

    def _clock(self) -> datetime:
        return self._now() if self._now else datetime.now(timezone.utc)

    def _load(self) -> dict | None:
        """The saved state; None when there is none yet (first run).

        Raises ValueError when a file exists but cannot be used, so the caller can
        say so instead of silently re-baselining over a pending batch."""
        try:
            text = self.path.read_text()
        except FileNotFoundError:
            return None
        except OSError as e:
            raise ValueError(f"unreadable: {e!r}") from e
        state = json.loads(text)        # a JSONDecodeError is a ValueError
        if not isinstance(state, dict) or not isinstance(state.get("cursor"), str) \
                or _time(state["cursor"]) is None:
            raise ValueError("no usable cursor")
        pending = state.get("pending") or []
        seen = state.get("seen") or {}
        if isinstance(seen, list):      # the first format kept bare ids
            seen = {str(i): state["cursor"] for i in seen}
        if not isinstance(pending, list) or not isinstance(seen, dict):
            raise ValueError("pending/seen malformed")
        state["pending"], state["seen"] = pending, seen
        return state

    def _save(self, state: dict) -> None:
        from .files import write_json_atomic
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self.path, state)

    @staticmethod
    def _baseline(created, at: datetime) -> dict:
        """State whose cursor is `at`: rows up to it (back to the floor) are known."""
        floor = at - timedelta(seconds=LOOKBACK)
        return {"cursor": at.isoformat(), "pending": [],
                "seen": {str(row["id"]): t.isoformat() for t, row in created
                         if floor <= t <= at}}

    def _board(self):
        if self._rows is not None:
            return self._rows(), None
        from .br import rows
        from .feed_check import _br_tracker
        tracker = _br_tracker(self._root, self._reg)
        if tracker is None:
            raise RuntimeError("no br-like tracker configured")
        return rows(tracker), tracker

    def sweep(self) -> list[str]:
        """Return the ids carried by a notice that landed on this pass, else []."""
        if self._stand_in:
            self._log("new-seeds: standing in for an unreachable owner; not announcing, "
                      "the owner's cursor catches up when it returns")
            return []
        now = self._clock()
        try:
            board, tracker = self._board()
        except Exception as e:
            self._log(f"new-seeds: could not read the board ({e!r}); retry next pass")
            return []
        if self._listed is not None:
            try:
                self._listed(board, tracker)
            except Exception as e:  # noqa: BLE001 — a side reader never costs the notice
                self._log(f"new-seeds: board copy NOT kept ({type(e).__name__})")
        from functools import partial
        from . import config
        from .notify import push_to_role
        from .directive_rank import load, details
        push = self._push or partial(push_to_role, role=config.load(self._root).triage_recipient_role,
                                     log=self._log)
        board = load(self._root, board, reader=self._directive_reader, log=self._log)
        unlaned = sorted((r for r in board if r.get('status') == 'open'
                          and not r.get('lane') and not excluded(r)),
                         key=lambda r: (_time(r.get('created_at')) or now, r['id']))
        def deliver(batch: str = "") -> bool:
            # A reminder can start a turn and leave the pane busy for the
            # batch on every pass. Give both sections one submission.
            if not unlaned:
                return bool(batch and push(self._reg, self._panes, batch))
            reminder = (f"UNRANKED SEEDS ({len(unlaned)}) — oldest {min(10, len(unlaned))}; "
                        "set a board lane this cycle:\n")
            reminder += "\n".join(
                f"• {r['id']} P{r.get('priority', '?')}: {r.get('title', '')[:100]}\n    {details(r)}"
                for r in unlaned[:10])
            text = f"{batch}\n\n{reminder}" if batch else reminder
            if push(self._reg, self._panes, text):
                return True
            self._log("unranked-seeds: notice did not land; retry next pass")
            return False

        created = [(t, row) for row in board
                   if isinstance(row, dict) and row.get("id")
                   and (t := _time(row.get("created_at"))) is not None]
        try:
            state = self._load()
        except ValueError as e:
            aside = self.path.with_name(self.path.name + ".corrupt")
            try:
                self.path.replace(aside)
            except OSError:
                pass
            floor = now - timedelta(seconds=LOOKBACK)
            self._log(f"new-seeds: state file {self.path} is UNUSABLE ({e}); kept as {aside}; "
                      f"re-announcing seeds since {floor.isoformat()} rather than lose any")
            state = {"cursor": now.isoformat(), "pending": [], "seen": {}}
        if state is None:
            deliver()
            newest = max((t for t, _ in created), default=now)
            self._save(self._baseline(created, newest))
            self._log(f"new-seeds: baseline at {newest.isoformat()}; existing items not announced")
            return []
        cursor = _time(state["cursor"]) or now
        floor = cursor - timedelta(seconds=LOOKBACK)
        known = set(state["seen"]) | {p["id"] for p in state["pending"]}
        skipped = state.get("skipped") if isinstance(state.get("skipped"), dict) else {}
        fresh, passed_over = [], []
        for at, row in sorted(created, key=lambda c: c[0]):
            if at < floor or str(row["id"]) in known:
                continue
            reason = exclusion(row)
            if reason:
                # Logged once per id: a skip that recurs every pass hides new ones.
                if str(row["id"]) not in skipped:
                    skipped[str(row["id"])] = at.isoformat()
                    passed_over.append(f"{row['id']}({reason})")
                continue
            known.add(str(row["id"]))
            fresh.append(str(row["id"]))
            state["pending"].append({
                "id": str(row["id"]), "at": at.isoformat(), "first_seen": min(at, now).isoformat(),
                "title": row.get("title") or "", "priority": row.get("priority"),
                "labels": _labels(row), "creator": _creator(row)})
        state["skipped"] = {i: t for i, t in skipped.items() if (_time(t) or cursor) >= floor}

        def account(outcome: str) -> None:
            # One line per pass that changed anything. A field check counts
            # these against the board instead of inferring loss from silence,
            # and keeps lag (here) apart from read failures (their own line).
            if not (fresh or passed_over or outcome):
                return
            self._log(f"new-seeds: pass listed={len(board)} "
                      f"new={','.join(fresh) or '-'} "
                      f"skipped={','.join(passed_over) or '-'} "
                      f"pending={len(state['pending'])}{outcome}")

        if not state["pending"]:
            deliver()
            account("")
            self._save(state)
            return []

        # Pending written before first_seen existed falls back to its stamp.
        times = [min(_time(p.get("first_seen")) or _time(p["at"]) or now, now)
                 for p in state["pending"]]
        quiet = (now - max(times)).total_seconds() >= WINDOW
        overdue = (now - min(times)).total_seconds() >= MAX_WAIT
        if not (quiet or overdue):
            deliver()
            account("")
            self._save(state)       # keep the burst open; nothing announced yet
            return []

        by_id = {str(row.get("id")): row for _, row in created}
        state["pending"].sort(key=lambda p: _time(p["at"]) or now)
        batch, held = state["pending"][:LISTED_CAP], state["pending"][LISTED_CAP:]
        entries = []
        for pending in batch:
            row = by_id.get(pending["id"], pending)
            entries.append({**pending, **row, "creator": _creator(row), "related": related(row, board)})
        if not deliver(render(entries, now, held=len(held))):
            self._log(f"new-seeds: notice for {len(entries)} seed(s) did not land; retry next pass")
            account(f" undelivered={','.join(p['id'] for p in batch)}")
            self._save(state)
            return []
        ids = [p["id"] for p in batch]
        account(" announced=" + ",".join(f"{p['id']}={_lag(p, now)}" for p in batch)
                + f" held={len(held)}")
        for p in batch:
            state["seen"][p["id"]] = p["at"]
        flushed = min(max(_time(p["at"]) or now for p in batch), now)
        cursor = max(cursor, flushed)
        state["cursor"] = cursor.isoformat()
        state["pending"] = held
        # A seen id older than the floor can never be a candidate again.
        floor = cursor - timedelta(seconds=LOOKBACK)
        state["seen"] = {i: t for i, t in state["seen"].items()
                         if (_time(t) or cursor) >= floor}
        self._save(state)
        return ids
