"""Directive compliance: is the operator's standing instruction being FOLLOWED?

WHY THIS EXISTS. Directives were recorded verbatim and then nothing checked
them. On 2026-12-13 "full speed ahead" and "fully utilize claude and codex" were
both in force while ONE ephemeral job ran against 303 ready items and 23 free
slots, with Claude at 43% and Codex at 15% of their seven-day allowances. Every
input needed to see that was already measured by the tend pass; nobody was
prompted until the operator noticed by hand.

THE SHAPE. A directive may carry a machine-checkable predicate:

    <builtin>[:k=v,k=v]   a named check below, with optional thresholds
    query:<stored query>  a stored Quipu query; any returned row is a violation

Every tend pass measures the facts ONCE, evaluates every directive and writes
the results to `<root>/directive-compliance/latest.json`. The administrator's
Stop policy reads that file (it never re-measures: a Stop hook fires every turn)
and blocks once per changed evidence, like the ready-P0 nag.

FOUR VERDICTS, never three. A directive with no predicate is UNCHECKED, not
PASS: "nobody wrote a check" and "the check passed" need different fixes. An
input that could not be read is UNKNOWN, not PASS: an unreadable tracker must
never look like a compliant fleet.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

PASS, FAIL, UNKNOWN, UNCHECKED = "PASS", "FAIL", "UNKNOWN", "UNCHECKED"

#: Deployment default naming the stored Quipu query that lists Directives.
LIST_QUERY_KEY = "SHANTY_DIRECTIVE_LIST_QUERY"
#: Rows the list and predicate queries may return; LIMIT rows means overflow.
LIMIT = 101
#: A tend evaluation older than this is UNKNOWN to the Stop policy. Four default
#: tend intervals: one late pass is not an outage, a stopped timer is.
STALE_AFTER_S = 20 * 60
#: Excerpts are verbatim but bounded; a block line is read every turn.
EXCERPT_CHARS = 80

BUILTIN_DEFAULTS: dict[str, dict[str, float]] = {
    # Live agents below this fraction of the governor cap is under-utilized.
    "utilization": {"min_live_ratio": 0.7},
    # Ready items with no rank or no lane, and ready items naming no repo.
    "backlog-ranked": {"max_unranked": 25, "max_no_repo": 25},
    # Minutes a live crew member may sit idle while ready work exists.
    "idle-with-ready": {"idle_minutes": 15},
    # Detectors allowed to hold launches and dispatch (not only builds).
    "hold-scope": {},
}

_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_QUERY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


@dataclass(frozen=True)
class Directive:
    key: str
    excerpt: str = ""
    check: str | None = None
    action: str = ""


@dataclass(frozen=True)
class Result:
    key: str
    excerpt: str
    status: str
    evidence: str = ""
    action: str = ""
    # Stable evidence for the block-once ledger. Drifting numbers (a ready
    # count, an ETA) stay out of it, or every tend pass would re-block.
    fingerprint: str = ""

    def line(self) -> str:
        quoted = f' "{self.excerpt}"' if self.excerpt else ""
        if self.status == FAIL:
            return (f"DIRECTIVE NOT FOLLOWED: {self.key}{quoted} | evidence: "
                    f"{self.evidence} | do: {self.action or 'follow it, or say why not'}")
        if self.status == UNKNOWN:
            return (f"DIRECTIVE COMPLIANCE UNKNOWN: {self.key}{quoted} | "
                    f"evidence: {self.evidence} | do: restore the input; "
                    f"UNKNOWN is not compliant")
        return f"{self.status}: {self.key}{quoted}" + (
            f" | {self.evidence}" if self.evidence else "")

    def as_dict(self) -> dict:
        return {"key": self.key, "excerpt": self.excerpt, "status": self.status,
                "evidence": self.evidence, "action": self.action,
                "fingerprint": self.fingerprint}


@dataclass(frozen=True)
class Lane:
    """One governor lane as the tend pass measured it. `under_pace` is None when
    no window could be rated, and `signal_lost` means the usage signal is gone:
    both are UNKNOWN, never compliant."""
    harness: str
    live: int
    cap: int | None
    under_pace: bool | None
    pace: str = ""
    signal_lost: bool = False


@dataclass
class Facts:
    """Everything the built-in checks read, measured once per tend pass. Each
    field is None when it could not be read, which every check reports UNKNOWN."""
    lanes: list[Lane] | None = None
    ready: int | None = None
    ready_rows: list[dict] | None = None
    idle_minutes: dict[str, float] | None = None
    launch_holds: tuple[str, ...] | None = None
    notes: dict[str, str] = field(default_factory=dict)


# --- parsing ----------------------------------------------------------------

def parse_check(spec: str) -> tuple[str, dict[str, float]]:
    """`name[:k=v,...]` -> (name, thresholds), or `query:<name>`. Raises
    ValueError on a malformed spec so a typo is refused rather than skipped."""
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError("check must be a non-empty string")
    name, _, rest = spec.strip().partition(":")
    if name == "query":
        if not _QUERY.fullmatch(rest):
            raise ValueError(f"query check needs a stored query name, got {spec!r}")
        return "query", {"query": rest}  # type: ignore[dict-item]
    if name not in BUILTIN_DEFAULTS:
        raise ValueError(f"unknown directive check {name!r}; expected one of: "
                         f"{', '.join(sorted(BUILTIN_DEFAULTS))} or query:<name>")
    values = dict(BUILTIN_DEFAULTS[name])
    for pair in filter(None, (p.strip() for p in rest.split(","))):
        k, eq, v = pair.partition("=")
        if not eq or k not in BUILTIN_DEFAULTS[name]:
            raise ValueError(f"{name}: unknown threshold {k!r}")
        try:
            values[k] = float(v)
        except ValueError:
            raise ValueError(f"{name}: threshold {k} must be a number") from None
        if values[k] < 0:
            raise ValueError(f"{name}: threshold {k} must not be negative")
    return name, values


def parse(tbl: dict) -> tuple[Directive, ...]:
    """`[directives.<key>]` tables -> Directives. Config owns validation."""
    out = []
    for key, spec in sorted(tbl.items()):
        if not _KEY.fullmatch(key) or not isinstance(spec, dict):
            raise ValueError(f"[directives.{key}] needs a simple key and a table")
        unknown = set(spec) - {"excerpt", "check", "action"}
        if unknown:
            raise ValueError(f"[directives.{key}]: unknown key {sorted(unknown)[0]}")
        for name in ("excerpt", "check", "action"):
            if name in spec and not isinstance(spec[name], str):
                raise ValueError(f"[directives.{key}].{name} must be a string")
        check = spec.get("check") or None
        if check is not None:
            parse_check(check)
        out.append(Directive(key=key, excerpt=spec.get("excerpt", ""),
                             check=check, action=spec.get("action", "")))
    return tuple(out)


def _local(value: str) -> str:
    return value.rstrip("/").rsplit("/", 1)[-1].rsplit("#", 1)[-1]


def from_rows(rows) -> list[Directive]:
    """Directives from the list query: `directive` (IRI) and optional `label`,
    `text`, `check`, `action`. Raises on a malformed or overflowing read."""
    rows = list(rows)
    if len(rows) >= LIMIT:
        raise ValueError("directive list overflowed")
    out = []
    for row in rows:
        iri = row.get("directive") if isinstance(row, dict) else None
        if not isinstance(iri, str) or not iri.strip():
            raise ValueError("malformed directive row")
        label = row.get("label") if isinstance(row.get("label"), str) else ""
        check = row.get("check") if isinstance(row.get("check"), str) else None
        out.append(Directive(key=label or _local(iri),
                             excerpt=str(row.get("text") or ""),
                             check=check or None,
                             action=str(row.get("action") or "")))
    return out


def merge(configured, listed) -> list[Directive]:
    """Config bindings override a listed directive of the same key; the graph
    still contributes every directive nobody bound, so it reports UNCHECKED."""
    by_key = {d.key: d for d in listed}
    for d in configured:
        prior = by_key.get(d.key)
        by_key[d.key] = Directive(key=d.key,
                                  excerpt=d.excerpt or (prior.excerpt if prior else ""),
                                  check=d.check or (prior.check if prior else None),
                                  action=d.action or (prior.action if prior else ""))
    return [by_key[k] for k in sorted(by_key)]


# --- the built-in checks: pure functions of Facts ----------------------------

def _utilization(facts: Facts, t: dict) -> tuple[str, str, str]:
    if facts.lanes is None:
        return UNKNOWN, "governor lanes unreadable", "lanes"
    if not facts.lanes:
        return UNKNOWN, "no governor lane configured", "no-lanes"
    ratio = t["min_live_ratio"]
    fails, unknown, fine = [], [], []
    for lane in sorted(facts.lanes, key=lambda x: x.harness):
        cap = "uncapped" if lane.cap is None else str(lane.cap)
        head = f"{lane.harness} live {lane.live}/{cap}"
        if lane.signal_lost:
            unknown.append(f"{head} usage signal lost")
        elif lane.cap is None or lane.cap <= 0 or lane.live >= ratio * lane.cap:
            fine.append(head)
        elif lane.under_pace is None:
            unknown.append(f"{head} pace unrated")
        elif not lane.under_pace:
            fine.append(f"{head} over pace")
        else:
            fails.append(lane)
    if fails and facts.ready is None:
        return UNKNOWN, "under cap and under pace, ready work unreadable", "ready"
    if fails and facts.ready > 0:
        parts = [f"{x.harness} live {x.live}/{x.cap} (<{ratio:.0%} of cap)"
                 + (f" {x.pace}" if x.pace else " under pace") for x in fails]
        free = sum(x.cap - x.live for x in fails)
        return (FAIL, "; ".join(parts) + f"; {free} free slot(s); "
                f"ready {facts.ready}",
                ",".join(f"{x.harness}={x.live}/{x.cap}" for x in fails))
    if unknown:
        return UNKNOWN, "; ".join(unknown + fine), "|".join(sorted(unknown))
    why = "; ".join(fine) or "no lane under cap"
    if fails:
        why += f"; under cap but ready {facts.ready}"
    return PASS, why, ""


def _backlog_ranked(facts: Facts, t: dict) -> tuple[str, str, str]:
    if facts.ready_rows is None:
        return UNKNOWN, "ready items unreadable", "rows"
    from .recruit import repo_of
    from .refill import lane
    unranked = sum(1 for r in facts.ready_rows
                   if r.get("rank") in (None, "") or not lane(r))
    no_repo = sum(1 for r in facts.ready_rows if repo_of(r) is None)
    evidence = (f"{len(facts.ready_rows)} ready: {unranked} unranked or unlaned "
                f"(max {t['max_unranked']:g}), {no_repo} with no repo "
                f"(max {t['max_no_repo']:g})")
    over = []
    for name, count, cap in (("unranked", unranked, t["max_unranked"]),
                             ("no-repo", no_repo, t["max_no_repo"])):
        if count > cap:
            # Bucketed by the threshold: drift re-raises only at each multiple.
            over.append(f"{name}x{int(count // cap) if cap else count}")
    return (FAIL if over else PASS), evidence, ",".join(over)


def _idle_with_ready(facts: Facts, t: dict) -> tuple[str, str, str]:
    if facts.idle_minutes is None:
        return UNKNOWN, "crew idleness unreadable", "idle"
    limit = t["idle_minutes"]
    long_idle = {n: m for n, m in facts.idle_minutes.items() if m >= limit}
    if not long_idle:
        return PASS, f"no crew idle >= {limit:g} min", ""
    if facts.ready is None:
        return UNKNOWN, f"{len(long_idle)} idle crew, ready work unreadable", "ready"
    names = ", ".join(f"{n} {m:.0f}m" for n, m in sorted(long_idle.items()))
    if facts.ready <= 0:
        return PASS, f"idle ({names}) but no ready work", ""
    return (FAIL, f"idle >= {limit:g} min: {names}; ready {facts.ready}",
            ",".join(sorted(long_idle)))


def _hold_scope(facts: Facts, t: dict) -> tuple[str, str, str]:
    if facts.launch_holds is None:
        return UNKNOWN, "quiet-time holds unreadable", "holds"
    holds = set(facts.launch_holds)
    if holds and holds == {"gaming"}:
        return (FAIL, "a launch/dispatch hold is active with only gaming "
                      "detected; gaming must hold heavy builds only", "gaming")
    if holds:
        return PASS, f"launch hold by {', '.join(sorted(holds))}", ""
    return PASS, "no launch/dispatch hold", ""


BUILTINS = {"utilization": _utilization, "backlog-ranked": _backlog_ranked,
            "idle-with-ready": _idle_with_ready, "hold-scope": _hold_scope}


def _excerpt(text: str) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= EXCERPT_CHARS else text[:EXCERPT_CHARS - 3] + "..."


def evaluate(directives, facts: Facts, *, root=None, query=None) -> list[Result]:
    """One Result per directive. Never raises: a check that crashes is UNKNOWN."""
    out = []
    for d in directives:
        excerpt = _excerpt(d.excerpt)

        def result(status, evidence="", fp=""):
            return Result(d.key, excerpt, status, evidence, d.action, fp)

        if not d.check:
            out.append(result(UNCHECKED, "no compliance predicate"))
            continue
        try:
            name, t = parse_check(d.check)
            if name == "query":
                rows = list((query or _ask)(root, t["query"], {}, limit=LIMIT))
                if len(rows) >= LIMIT:
                    raise ValueError("predicate query overflowed")
                if rows:
                    out.append(result(FAIL, f"stored query {t['query']} returned "
                                            f"{len(rows)} violating row(s)",
                                      f"rows={len(rows)}"))
                else:
                    out.append(result(PASS, f"stored query {t['query']}: no rows"))
                continue
            out.append(result(*BUILTINS[name](facts, t)))
        except Exception as exc:  # noqa: BLE001 — never PASS a check we could not run
            # The exception TYPE only: a remote message may carry an authority URL.
            out.append(result(UNKNOWN, f"check {d.check!r} could not run "
                                       f"({type(exc).__name__})", "error"))
    return out


def _ask(root, name, params, *, limit=LIMIT):
    from .crew_rules import named_rows
    return named_rows(root, name, params, limit=limit)


def load(root, configured=(), *, reader=None) -> tuple[list[Directive], Result | None]:
    """(directives, a problem Result or None). The graph list is optional; when
    declared and unreadable, configured directives are still evaluated and the
    list itself is reported UNKNOWN — the directives nobody bound are unseen."""
    from .deployment import deployment_default
    query = deployment_default(root, LIST_QUERY_KEY)
    if not query:
        return merge(configured, []), None
    try:
        listed = from_rows((reader or _ask)(root, query, {}, limit=LIMIT))
    except Exception as exc:  # noqa: BLE001
        return merge(configured, []), Result(
            "directive-list", "", UNKNOWN,
            f"stored query {query} unreadable ({type(exc).__name__}); "
            "unbound directives are unseen", "", "list")
    return merge(configured, listed), None


# --- persistence: tend writes, the Stop policy reads -------------------------

def _dir(root) -> Path:
    return Path(root) / "directive-compliance"


def record(root, results, *, now=None) -> None:
    from .files import write_json_atomic
    path = _dir(root) / "latest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, {"at": time.time() if now is None else now,
                             "results": [r.as_dict() for r in results]})


def latest(root, *, now=None, stale_after=STALE_AFTER_S) -> tuple[list[Result], float | None]:
    """(results, age in seconds) of the last tend evaluation. Missing or stale
    evaluation yields ONE UNKNOWN result; ([], None) only when nothing was ever
    evaluated AND no directive is declared anywhere — then there is nothing to
    check and silence is correct."""
    now = time.time() if now is None else now
    try:
        data = json.loads((_dir(root) / "latest.json").read_text())
        at = float(data["at"])
        rows = data["results"]
        results = [Result(**{k: str(r.get(k, "")) for k in
                             ("key", "excerpt", "status", "evidence", "action",
                              "fingerprint")}) for r in rows]
    except FileNotFoundError:
        if not _declared(root):
            return [], None
        return [Result("directive-compliance", "", UNKNOWN,
                       "no tend evaluation recorded", "", "missing")], None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return [Result("directive-compliance", "", UNKNOWN,
                       "evaluation record unreadable", "", "unreadable")], None
    age = now - at
    if age > stale_after:
        return [Result("directive-compliance", "", UNKNOWN,
                       f"last tend evaluation {age / 60:.0f} min old "
                       f"(> {stale_after / 60:.0f}); is the tend timer running?",
                       "", "stale")], age
    return results, age


def _declared(root) -> bool:
    from .deployment import deployment_default
    from . import config
    if deployment_default(root, LIST_QUERY_KEY):
        return True
    cfg, _err = config.load_or_default(root)
    return bool(cfg.directives)


def state(results) -> str:
    """The block-once fingerprint over the results that are not compliant."""
    bad = sorted(f"{r.key}:{r.status}:{r.fingerprint}" for r in results
                 if r.status in (FAIL, UNKNOWN))
    return "|".join(bad)


class Ledger:
    """`<root>/directive-compliance/<agent>.ledger.json`: the state the Stop
    policy last blocked on. Unreadable reads as None ("never judged"): a lost
    ledger costs one extra block, never a silent one."""

    def __init__(self, root):
        self._dir = _dir(root)

    def _path(self, me: str) -> Path:
        return self._dir / f"{me}.ledger.json"

    def last(self, me: str) -> str | None:
        try:
            value = json.loads(self._path(me).read_text()).get("state")
        except (OSError, ValueError, AttributeError):
            return None
        return value if isinstance(value, str) else None

    def record(self, me: str, value: str) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        tmp = self._path(me).with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"state": value}))
        os.replace(tmp, self._path(me))


# --- idleness: first-seen ledger the tend pass keeps --------------------------

def idle_minutes(root, idle_now, *, now=None, persist=True) -> dict[str, float]:
    """Minutes each currently-idle crew member has been idle, measured from the
    first tend pass that saw it idle. An agent that is not idle now is dropped,
    so a busy turn resets its clock."""
    from .files import write_json_atomic
    now = time.time() if now is None else now
    path = _dir(root) / "idle-since.json"
    try:
        seen = json.loads(path.read_text())
        if not isinstance(seen, dict):
            seen = {}
    except (OSError, ValueError):
        seen = {}
    since = {}
    for name in sorted(set(idle_now)):
        prior = seen.get(name)
        since[name] = float(prior) if isinstance(prior, (int, float)) and prior <= now else now
    if persist:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(path, since)
    return {name: (now - at) / 60 for name, at in since.items()}


def render(results, age: float | None = None) -> str:
    """The admin view: every directive with its verdict and evidence."""
    if not results:
        return "directive compliance: no directives declared"
    when = "" if age is None else f" (evaluated {age / 60:.0f} min ago)"
    lines = [f"directive compliance{when}:"]
    for r in results:
        quoted = f' "{r.excerpt}"' if r.excerpt else ""
        lines.append(f"  {r.status:<9} {r.key}{quoted}")
        if r.evidence:
            lines.append(f"            evidence: {r.evidence}")
        if r.status == FAIL and r.action:
            lines.append(f"            do: {r.action}")
    return "\n".join(lines)
