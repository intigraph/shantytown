"""Intake for Chaski's PR state backstop: one action per stale open PR.

The producer (`condition: pr_state_backstop`) reports a PR that sat red,
conflicted, unreviewed or unarmed, and a daily notice for one that is held.
`pr_events.parse` used to refuse every such line, so enabling the producer
would have recruited nothing and marked each offer as made.

A backstop action is a second observation of a step the lifecycle already
knows, so it becomes that step's own event: the same ledger key, holds, caps,
governor and launch path. Nothing here can start work the lifecycle could not.
The producer's evidence is only a hint. The drain re-reads the PR and proves
the condition at the pinned head before a repair.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone

from . import publication_providers as providers

CONDITION = "pr_state_backstop"
REASON_PREFIX = "pr-state-"
HOLD_NOTICE = "hold-notice"
# class -> producer (job, action), then the lifecycle (job, reason) by forge.
# `draft-or-stale` is absent on purpose: the stale-draft action is the only
# finisher, so a second producer of the same work stays refused.
CLASSES = {
    "ci-red": ("task", "fix", {"github": ("task", "ci-red"), "forgejo": ("task", "ci-red")}),
    # The PR repair job is the one whose instructions cover a base conflict,
    # and its key is the one drain discovery uses for the same conflict.
    "conflict-or-behind": ("task", "rebase", {"github": ("triage", "pr-dirty"),
                                              "forgejo": ("triage", "pr-dirty")}),
    "unreviewed": ("review", "review", {"github": ("review", "new-head-unreviewed"),
                                        "forgejo": ("review", "new-head-unreviewed")}),
    "unarmed": ("arm", "arm", {"github": ("auto-merge", "review-satisfied"),
                               "forgejo": ("merge", "ci-green")}),
}
LANES = {"github": "pr-risk-arm", "forgejo": "pr-risk-merge"}
FIELDS = frozenset("event_id condition forge repo pr head class job action item reason mode "
                   "observed_at".split())
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_SHA = re.compile(r"[0-9a-f]{40}")
_ITEM = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


def matches(ev: dict) -> bool:
    return ev.get("condition") == CONDITION or str(ev.get("reason")).startswith(REASON_PREFIX)


def is_hold_notice(ev: dict) -> bool:
    return ev.get("backstop") == "held"


def unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate backstop field")
    return obj


def producer_id(forge: str, repo: str, pr: int, scope: str, cls: str) -> str:
    """The producer's id. `scope` is the head, or the UTC day for a hold notice."""
    return hashlib.sha256(
        f"chaski.pr-state-backstop/v1\n{forge}:{repo}|{pr}|{scope}|{cls}".encode()).hexdigest()


def consumer_id(producer: str) -> str:
    """The ledger key for what only the backstop said (a notice, or a condition
    that has cleared). A separate namespace, so settling it never settles the
    lifecycle step the same head may still need."""
    return hashlib.sha256(f"st.pr-state-backstop/v1\n{producer}".encode()).hexdigest()


def parse(ev: dict) -> dict:
    """One validated backstop action, or ValueError. Exactly the producer's
    fields: an unknown one is a contract this consumer was not reviewed against."""
    cls, forge = ev.get("class"), ev.get("forge")
    # Type first: an unhashable value would raise past the drain's per-line
    # handling and stop every later event.
    if not isinstance(forge, str) or forge not in LANES:
        raise ValueError("backstop forge is unknown")
    if not isinstance(cls, str) or cls != "held" and cls not in CLASSES:
        raise ValueError(f"backstop class {cls!r} is not admitted")
    extra = {"held_by", "day"} if cls == "held" else {"lane", "diff_bound"} if cls == "unarmed" else set()
    if set(ev) != FIELDS | extra:
        raise ValueError("unexpected or missing backstop fields")
    job, action = (None, HOLD_NOTICE) if cls == "held" else CLASSES[cls][:2]
    if (ev["condition"], ev["reason"], ev["job"], ev["action"]) != (
            CONDITION, REASON_PREFIX + cls, job, action):
        raise ValueError("backstop condition, reason, job and action do not match the class")
    if ev["mode"] not in ("tick", "backlog"):
        raise ValueError("backstop mode is unknown")
    repo, pr, head, item, stamp = (ev[k] for k in ("repo", "pr", "head", "item", "observed_at"))
    if (not isinstance(repo, str) or not _REPO.fullmatch(repo)
            or any(part in (".", "..") or part.startswith("-") for part in repo.split("/"))):
        raise ValueError("backstop repo is not OWNER/NAME")
    if type(pr) is not int or pr < 1:
        raise ValueError("backstop pr is not a positive integer")
    if not isinstance(head, str) or not _SHA.fullmatch(head):
        raise ValueError("backstop head is not a 40-hex SHA")
    if item is not None and (not isinstance(item, str) or not _ITEM.fullmatch(item)):
        raise ValueError("backstop item is not a work item id")
    if not isinstance(stamp, str) or not _STAMP.fullmatch(stamp):
        raise ValueError("backstop observed_at is not a UTC timestamp")
    datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if cls == "unarmed" and (ev["lane"] != LANES[forge] or type(ev["diff_bound"]) is not bool):
        raise ValueError("backstop landing lane does not match the forge")
    if cls == "held":
        holder = ev["held_by"]
        if not isinstance(holder, str) or not 1 <= len(holder) <= 128 or not holder.isprintable():
            raise ValueError("backstop hold names no readable holder")
        if ev["day"] != stamp[:10]:
            raise ValueError("backstop hold day is not its observation day")
    want = producer_id(forge, repo, pr, ev["day"] if cls == "held" else head, cls)
    if ev["event_id"] != want:
        raise ValueError("backstop event_id does not match its forge, PR, scope and class")
    own = consumer_id(want)
    provider = providers.provider_for(forge)
    if cls == "held":
        out = dict(event_id=own, repo=repo, pr=pr, head=head, job=None, item=item,
                   reason=ev["reason"], observed_at=stamp, held_by=holder, day=ev["day"])
        if provider.namespaced_events:
            out["forge"] = forge
    else:
        from . import pr_events as pe
        step, reason = CLASSES[cls][2][forge]
        identity = provider.event_repo(repo)
        wire = dict(event_id=pe.event_id(identity, pr, head, step), repo=repo, pr=pr, head=head,
                    job=step, item=item, reason=reason, observed_at=stamp)
        if provider.namespaced_events:
            wire["forge"] = forge
        out = pe.parse(json.dumps(wire))
    out.update(backstop=cls, backstop_id=own, producer_event_id=want)
    return out


def own(ev: dict) -> dict:
    """This event under the backstop's own ledger key."""
    return {**ev, "event_id": ev["backstop_id"]}


def today(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).date().isoformat()


def held_today(events: list[dict], ledger: list[dict], scope, now: float) -> dict:
    """scope -> holder for each PR whose newest backstop line is a hold notice
    from today. The producer knows holds the forge does not show (a listed PR
    or item), so its notice also parks this PR's repairs. The ledger carries it
    to a drain of another event file. The two labels the drain reads live on
    the PR need no parking, and lifting one must not wait for the day to end."""
    out, day = {}, today(now)
    for ev in [*ledger, *events]:
        if ev.get("held_by") in ("label:hold", "label:do-not-merge"):
            continue
        if is_hold_notice(ev) and ev["day"] == day and ev.get("outcome", "notified") == "notified":
            out[scope(ev)] = ev["held_by"]
        elif ev.get("backstop") and "outcome" not in ev:
            out.pop(scope(ev), None)
    return out


def hold_lifted(ev: dict, info: dict) -> bool:
    """True only when the notice names a label the PR provably no longer has."""
    kind, _, name = ev["held_by"].partition(":")
    labels = info.get("labels")
    if (kind != "label" or not name or not isinstance(labels, list)
            or any(not isinstance(x, dict) or not isinstance(x.get("name"), str) for x in labels)):
        return False
    return name not in {x["name"] for x in labels}


def notice(ev: dict) -> tuple[str, str]:
    """(delivery key, text). No clock in either, so a retry binds one receipt."""
    text = (f"HELD PR {ev.get('forge', 'github')} {ev['repo']}#{ev['pr']}: idle and held by "
            f"{ev['held_by']} ({ev['day']}). Informational: the hold stands and no job was "
            "started. Lift it or keep it.")
    return "pr-hold:" + ev["event_id"][:40], text
