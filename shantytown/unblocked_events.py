"""Consume chaski's `workitem-unblocked` events (aegis-sfpfwf, epic aegis-c0awwp).

chaski's reaction `aegis:reaction-workitem-unblocked` records a
`aegis:ReactionFiring` in quipu when a WorkItem's LAST blocker resolves. Until
this module existed nothing read those firings: the two tend scanners
(BlockedMisstatusAlerter, DeferralAlerter) re-derived the same condition on
their own and only told the administrator.

This sweep reads each firing ONCE and re-checks the bead against LIVE br before
it acts. The event says "the graph believes the blockers resolved"; br is where
the status lives, so br decides:

  corrected   status is blocked, every `blocks` dependency is closed NOW, and no
              non-bead blocker label (external/human/access/parked) is on it.
              The status is set to open and the firing is cited in a comment,
              so the bead reaches `br ready` and the haul.
  held        a deferral, or a non-bead blocker label, still holds it. Nothing
              is changed (a deferral is lifted by its owner, never by a timer);
              the administrator is told the bead-blockers resolved.
  mismatch    br shows an open `blocks` dependency the event said was resolved
              (a re-block race, or a projection lag). Nothing is changed; it is
              reported, because an emitter that is wrong must be visible.
  noop        already open/in progress/closed with no block signal.

FAIL OPEN, like every tend sweep: an unreadable quipu or br is logged and the
firing is left unprocessed for the next pass. A correction is ledgered only
after the br write returned success.

The scanners stay as the BACKSTOP. A blocked bead they find that has no firing
here is the signature of an emitter that stopped, which is the one failure an
event consumer cannot see by itself (`seen_foci`).
"""
from __future__ import annotations

import json
import re
import sys
import urllib.request
from pathlib import Path

from . import config, operator_policy

REACTION = "reaction-workitem-unblocked"     # local name in the deployment ontology
# A label that says something OTHER than a bead dependency holds the bead: a
# human decision (decision-<operator>, needs-human), access, an external party, or a
# deliberate park. Matched by PATTERN, not a closed list, so a new label of the
# same family holds by default (dearing-rev-129). `blocked:bead` is the one
# exception: that is exactly the condition the event resolves.
HOLDING_LABEL = re.compile(r"^(blocked[:-]|decision|needs-|parked|waiting)")
BEAD_BLOCK_LABEL = "blocked:bead"
# Topic tags that merely NAME the blocked-by feature (every child of epic
# aegis-c0awwp carries `blocked-by`); they say nothing about what holds a bead.
# Observed on the first scheduled pass: aegis-sfpfwf reported as held on it.
TOPIC_LABELS = frozenset({"blocked-by"})
LEDGER_CAP = 2000   # firing IRIs remembered; far more than a week of events


QUIPU_DEFAULT_ROW_CAP = 10_000  # quipu src/config.rs max_sparql_rows default
FIRINGS_WARN_ROWS = QUIPU_DEFAULT_ROW_CAP // 2


def firings_queries(onto: str = "") -> dict[str, str]:
    """Three SINGLE-pattern queries; fetch_firings joins them client-side.

    NOT one joined query (aegis-mrv3tt, measured on quipu bc40aa3a 2026-10-01). The
    joined form (type + firedBy + focus + startedAt, with a STR() filter on the
    cursor) took 7.5-8.1 s for 22 rows, held on every tend tick, and was quipu's
    worst /query stall; a two-pattern join alone costs 3.6 s. Each single pattern
    answers in <=0.2 s over the same ~23 triples. The cost is quipu's join path,
    not data volume, so st does the join and the cursor filter itself."""
    pre = f"PREFIX a: <{onto}> "
    return {
        "fired": pre + f"SELECT ?f WHERE {{ ?f a:firedBy a:{REACTION} }}",
        "focus": pre + "SELECT ?f ?focus WHERE { ?f a:focus ?focus }",
        "at": pre + "SELECT ?f ?t WHERE { ?f a:startedAt ?t }",
    }


def join_firings(fired: list, focus: list, at: list, since: str, limit: int = 500) -> list[dict]:
    """[{firing, bead, at}] for firings of the reaction at or after `since`.

    `>=`, not `>`: two firings can share a second. The ledger dedupes, so the
    boundary firing is re-read, never lost. Ordered by (at, firing) and capped at
    `limit`, the paging the joined query used to do server-side."""
    want = {str(f) for f in fired if f}
    foci = {str(f): str(x) for f, x in focus if f and x}
    times = {str(f): str(t) for f, t in at if f and t}
    out = []
    for f in want:
        x, t = foci.get(f), times.get(f)
        if not (x and t) or (since and t < since):
            continue
        out.append({"firing": f, "bead": x.rsplit("/", 1)[-1].split(":")[-1], "at": t})
    out.sort(key=lambda r: (r["at"], r["firing"]))
    return out[:limit]


def fetch_firings(root, since: str, timeout: float = 10.0) -> list[dict]:
    """[{firing, bead, at}] from quipu. Raises on any failure (fail open upstream)."""
    from .quipu import request_headers, resolve_onto, resolve_server
    server = resolve_server(None, root).rstrip("/")
    onto = resolve_onto(None, root)
    cols = {}
    for name, sparql in firings_queries(onto).items():
        req = urllib.request.Request(
            server + "/query",
            data=json.dumps({"query": sparql, "verbose": True}).encode(),
            headers={**request_headers(), "X-Quipu-Client": "st-tend"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read())
        if body.get("truncated"):
            raise RuntimeError(f"firings {name} query truncated; refusing a partial page")
        rows = body.get("rows") or []
        # The focus/at queries are store-wide and uncursored (aegis-1pmo5r). At quipu's
        # row cap the page comes back truncated and the refusal above STOPS the
        # unblocked reaction. Warn at half the default cap, years before that at
        # today's rate, so a jump in the firing rate is seen while there is time.
        if len(rows) >= FIRINGS_WARN_ROWS:
            print(f"st tend: firings {name} query returned {len(rows)} rows, "
                  f">= {FIRINGS_WARN_ROWS} (half quipu's default {QUIPU_DEFAULT_ROW_CAP} "
                  f"row cap); the unblocked reaction stops at the cap", file=sys.stderr)
        value = lambda row, k: ((row.get(k) or {}).get("value")
                                if isinstance(row.get(k), dict) else row.get(k))
        if name == "fired":
            cols[name] = [value(r, "f") for r in rows]
        elif name == "focus":
            cols[name] = [(value(r, "f"), value(r, "focus")) for r in rows]
        else:
            cols[name] = [(value(r, "f"), value(r, "t")) for r in rows]
    return join_firings(cols["fired"], cols["focus"], cols["at"], since)


def _labels(detail: dict) -> set[str]:
    return {str(v.get("name", "") if isinstance(v, dict) else v)
            for v in (detail.get("labels") or [])}


def classify(detail: dict, *, policy: config.OperatorPolicy | None = None) -> tuple[str, str]:
    """(verdict, reason) for one bead as br shows it NOW."""
    status = (detail.get("status") or "").lower()
    deps = [d for d in (detail.get("dependencies") or [])
            if d.get("dependency_type") == "blocks"]
    still_open = [d.get("id", "?") for d in deps if (d.get("status") or "") != "closed"]
    if still_open:
        return "mismatch", f"br still shows open blocker(s) {', '.join(still_open)}"
    human = (policy or operator_policy.current()).ask_labels
    held = sorted(label for label in _labels(detail)
                  if label.strip().casefold() in human
                  or (label not in TOPIC_LABELS and label != BEAD_BLOCK_LABEL
                      and HOLDING_LABEL.match(label)))
    if status == "deferred" or detail.get("defer_until") or held:
        why = []
        if status == "deferred" or detail.get("defer_until"):
            why.append(f"deferred until {detail.get('defer_until') or '?'}")
        why.extend(held)
        return "held", "; ".join(why)
    if status == "blocked":
        return "corrected", "every blocks dependency is closed"
    return "noop", status or "unknown"


class UnblockedEventConsumer:
    def __init__(self, root, reg, panes, *, push=None, firings=None, show=None,
                 reopen=None, comment=None, now=None, log=None):
        self._root = root
        self.path = Path(root) / "notify" / "unblocked-events.json"
        self._reg, self._panes = reg, panes
        self._push = push
        self._firings = firings
        self._show = show
        self._reopen = reopen
        self._comment = comment
        self._now = now
        self._log = log or (lambda msg: None)

    def _load(self) -> dict:
        try:
            state = json.loads(self.path.read_text())
        except (OSError, ValueError):
            state = {}
        state.setdefault("since", "")
        state.setdefault("done", [])
        state.setdefault("foci", {})
        return state

    def _save(self, state: dict) -> None:
        from .files import write_json_atomic
        state["done"] = state["done"][-LEDGER_CAP:]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self.path, state)

    def _tracker(self):
        from .feed_check import _br_tracker
        tracker = _br_tracker(self._root, self._reg)
        if tracker is None:
            raise RuntimeError("no br tracker configured")
        return tracker

    def seen_foci(self) -> dict:
        """bead id -> newest firing time processed. The scanners' backstop key."""
        return dict(self._load()["foci"])

    def sweep(self) -> list[tuple[str, str]]:
        """Process new firings; return [(bead, verdict)] for the ones acted on."""
        from .notify import push_to_admin
        push = self._push or push_to_admin
        state = self._load()
        try:
            rows = (self._firings(state["since"]) if self._firings
                    else fetch_firings(self._root, state["since"]))
        except Exception as e:
            self._log(f"unblocked-events: could not read firings ({e!r})")
            return []
        try:
            policy = operator_policy.current(self._root, strict=True)
        except config.ConfigError as exc:
            self._log(f"unblocked-events: cannot verify human holds ({exc}); retry next pass")
            return []
        if self._show is None or self._reopen is None or self._comment is None:
            try:
                tracker = self._tracker()
            except Exception as e:
                self._log(f"unblocked-events: no tracker ({e!r})")
                return []
            from .br import append_comment, show
        show_fn = self._show or (lambda b: show(tracker, b))
        reopen_fn = self._reopen or (lambda b: tracker.update(b, status="open"))
        comment_fn = self._comment or (lambda b, body: append_comment(tracker, b, body))

        done = set(state["done"])
        acted = []
        for row in rows:
            firing, bead, at = row["firing"], row["bead"], row["at"]
            if firing in done:
                continue
            try:
                detail = show_fn(bead)
            except Exception as e:
                self._log(f"unblocked-events: could not show {bead} ({e!r}); retry next pass")
                break          # keep order: do not advance past an unprocessed firing
            verdict, reason = classify(detail, policy=policy)
            title = (detail.get("title") or "")[:80]
            if verdict == "corrected":
                try:
                    reopen_fn(bead)
                except Exception as e:
                    self._log(f"unblocked-events: reopen {bead} failed ({e!r}); retry next pass")
                    break
                try:
                    comment_fn(bead, f"st tend: status blocked -> open from chaski event "
                                     f"{firing} ({at}); br confirms {reason}. (aegis-sfpfwf)")
                except Exception as e:
                    self._log(f"unblocked-events: comment on {bead} failed ({e!r})")
                push(self._reg, self._panes,
                     f"✓ UNBLOCKED {bead}: status blocked -> open (every blocker closed; "
                     f"chaski event {at}). It is in br ready now. {title}")
            elif verdict in ("held", "mismatch"):
                msg = (f"⚠ {bead}: its item-blockers all resolved (chaski event {at}) but "
                       f"{reason} still holds it. Lift it, or record why it stays. {title}"
                       if verdict == "held" else
                       f"⚠ UNBLOCKED-EVENT MISMATCH {bead}: chaski fired at {at} but "
                       f"{reason}. Nothing changed. A re-block race or a projection lag; "
                       f"check the emitter.")
                if not push(self._reg, self._panes, msg):
                    # Same rule as the scanners: only a delivered report is ledgered.
                    self._log(f"unblocked-events: {bead} push did not land; retry next pass")
                    break
            done.add(firing)
            state["done"].append(firing)
            state["foci"][bead] = max(at, state["foci"].get(bead, ""))
            state["since"] = max(at, state["since"])
            if verdict != "noop":
                acted.append((bead, verdict))
        self._save(state)
        return acted
