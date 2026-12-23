"""Chaski's stale-draft finisher: the `draft_jobs` snapshot and the drain half.

Chaski's pr-lifecycle adapter can offer one `task` per stale draft (reason
`stale-draft`), but only while the role publishes a fresh, complete snapshot of
the jobs it already runs. Before this module st had neither half: no snapshot,
and `pr_events.parse` refused every stale-draft line as malformed, so the
producer could not be enabled at all.

The producer's admission is advisory. A snapshot can be up to five minutes old
and the emitter lags the forge, so the drain re-proves everything before a
launch: the PR is still an open draft at exactly the offered head, its author is
trusted, it carries no hold, no job already holds the PR or its item, and the
shared hourly and per-drain caps have room. Anything unread is UNKNOWN and
leaves the event pending; nothing here ever launches on a guess.
"""
from __future__ import annotations

from . import publication_providers as providers
import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

REASON = "stale-draft"
# Chaski's fixed instruction, byte for byte. Producer text is never forwarded to a
# job; a line whose text differs is malformed rather than a new instruction.
FINISH_TASK = ("Decide whether this draft is still wanted or superseded. If wanted, finish it and "
               "mark ready for normal review and auto-merge. If superseded, close with a one-line reason.")
SOURCE = "chaski:pr-stale-draft"
FIELDS = frozenset("event_id repo pr head job item reason observed_at task".split())
# The producer defaults. The drain enforces them itself: a snapshot that
# undercounted (a crash between spawn and settle) must not let a burst through.
MAX_PER_TICK = 2
MAX_PER_HOUR = 6
HOUR_S = 3600
FORGES = providers.SUPPORTED
DEFAULT_POLICY = {
    "trusted_logins": [],
    # GitHub's own associations; Forgejo reports none, so a Forgejo author is
    # trusted only by login, and an unconfigured Forgejo trusts nobody.
    "trusted_associations": ["OWNER", "MEMBER", "COLLABORATOR"],
    "hold_labels": ["hold"],
    "skip_authors": [],
    "skip_branch_prefixes": ["release-please--"],
}
# Chaski counts labels it could not read in full as held; so does the drain.
MAX_LABELS = 20

_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_SHA = re.compile(r"[0-9a-f]{40}")
_ITEM = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_ID = re.compile(r"[0-9a-f]{64}")
_STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


def producer_id(forge: str, repo: str, pr: int, head: str) -> str:
    """Chaski's id: the job component is the reason, so a later fix task at the
    same head keeps its own id."""
    identity = repo if providers.provider_for(forge).legacy_origin else f"{forge}:{repo}"
    return hashlib.sha256(f"{identity}|{pr}|{head}|{REASON}".encode()).hexdigest()


def consumer_id(producer: str) -> str:
    """The ledger key. A separate namespace, as for main-red and ready work, so a
    stale-draft id can never settle an ordinary PR event."""
    return hashlib.sha256(f"st.{REASON}/v1\n{producer}".encode()).hexdigest()


def is_stale_draft(ev: dict) -> bool:
    return ev.get("reason") == REASON


def parse(ev: dict) -> dict:
    """One validated stale-draft action, or ValueError. Exactly Chaski's fields:
    an unknown field is a producer this consumer was not reviewed against."""
    forge = ev.get("forge", "github")
    extra = {"forge"} if "forge" in ev else set()
    if not providers.provider_for(forge).namespaced_events and extra:
        raise ValueError("stale-draft forge is only ever spelled for forgejo")
    if set(ev) != FIELDS | extra:
        raise ValueError("unexpected or missing stale-draft fields")
    repo, pr, head, item = ev["repo"], ev["pr"], ev["head"], ev["item"]
    if ev["job"] != "task":
        raise ValueError("stale-draft recruits only a task job")
    if ev["task"] != FINISH_TASK:
        raise ValueError("stale-draft task text is not the fixed finisher instruction")
    if (not isinstance(repo, str) or not _REPO.fullmatch(repo)
            or any(part in (".", "..") or part.startswith("-") for part in repo.split("/"))):
        raise ValueError("stale-draft repo is not OWNER/NAME")
    if type(pr) is not int or pr < 1:
        raise ValueError("stale-draft pr is not a positive integer")
    if not isinstance(head, str) or not _SHA.fullmatch(head):
        raise ValueError("stale-draft head is not a 40-hex SHA")
    if item is not None and (not isinstance(item, str) or not _ITEM.fullmatch(item)):
        raise ValueError("stale-draft item is not a work item id")
    stamp = ev["observed_at"]
    if not isinstance(stamp, str) or not _STAMP.fullmatch(stamp):
        raise ValueError("stale-draft observed_at is not a UTC timestamp")
    datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    want = producer_id(forge, repo, pr, head)
    if ev["event_id"] != want:
        raise ValueError("stale-draft event_id is not sha256(repo|pr|head|stale-draft)")
    out = dict(event_id=consumer_id(want), producer_event_id=want, repo=repo, pr=pr,
               head=head, job="task", item=item, reason=REASON, observed_at=stamp)
    if providers.provider_for(forge).namespaced_events:
        out["forge"] = forge
    return out


def wire(ev: dict) -> dict:
    """The producer's line again, for a spawn boundary that re-parses it."""
    out = {k: ev[k] for k in ("repo", "pr", "head", "job", "item", "reason", "observed_at")}
    out.update(event_id=ev["producer_event_id"], task=FINISH_TASK)
    if providers.for_record(ev).namespaced_events:
        out["forge"] = "forgejo"
    return out


def policy(config: dict, forge: str) -> dict:
    """The forge's trust and hold lists, defaults filled. ValueError when the
    deployment value is malformed: a typo must not widen trust."""
    if not isinstance(config, dict) or set(config) - set(FORGES):
        raise ValueError("stale-draft configuration is keyed by forge")
    raw = config.get(forge, {})
    if not isinstance(raw, dict) or set(raw) - set(DEFAULT_POLICY):
        raise ValueError("invalid stale-draft configuration")
    out = {}
    for key, default in DEFAULT_POLICY.items():
        values = raw.get(key, default)
        if not isinstance(values, list) or any(not isinstance(v, str) or not v for v in values):
            raise ValueError(f"invalid stale-draft {key}")
        out[key] = set(values)
    return out


# ---------------------------------------------------------------- ledger views

def _when(row) -> float | None:
    at = row.get("at")
    return float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else None


def recent_admissions(ledger: list[dict], now: float) -> int:
    """Stale-draft events admitted in the rolling hour, across both forges: one
    shared budget, so the snapshot and the drain can never disagree on it."""
    return len({r["event_id"] for r in ledger
                if r.get("reason") == REASON and r.get("outcome") == "admitted"
                and (_when(r) or 0.0) > now - HOUR_S})


def offered(ledger: list[dict], outbox: list[dict], forge: str) -> list[str]:
    """Producer ids Chaski already offered on this forge: everything the drain
    recorded, plus lines still waiting in the outbox. A repeat keeps its id and
    must not take a fresh slot in the producer's count."""
    ids = {r["request_id"] for r in ledger
           if r.get("reason") == REASON and r.get("forge", "github") == forge
           and isinstance(r.get("request_id"), str) and _ID.fullmatch(r["request_id"])}
    ids |= {e["producer_event_id"] for e in outbox
            if is_stale_draft(e) and e.get("forge", "github") == forge}
    return sorted(ids)


def _job_row(rec: dict, state: str, forge: str) -> dict | None:
    """One live or queued job as Chaski reads it. A job on the other forge
    still holds its item, never this forge's PR of the same number."""
    row = {"state": state}
    repo, pr = rec.get("repo"), rec.get("pr")
    if (rec.get("forge", "github") == forge and isinstance(repo, str) and _REPO.fullmatch(repo)
            and type(pr) is int and pr >= 1):
        row.update(repo=repo, pr=pr)
    item = rec.get("item")
    if isinstance(item, str) and item and item.strip() == item:
        row["item"] = item
    return row if len(row) > 1 else None


def ended_author(rec: dict, forge: str) -> dict | None:
    """An ended task job's own verified publication on its PR: the head that
    job authored. Absence of a live job alone never says the author ended."""
    pub = rec.get("publication")
    repo, pr = rec.get("repo"), rec.get("pr")
    if (rec.get("state") != "done" or rec.get("job") != "task"
            or rec.get("forge", "github") != forge
            or not isinstance(repo, str) or not _REPO.fullmatch(repo)
            or type(pr) is not int or pr < 1
            or not isinstance(pub, dict) or pub.get("verified") is not True
            or pub.get("pr") != pr or not isinstance(pub.get("head"), str)
            or not _SHA.fullmatch(pub["head"])):
        return None
    return {"state": "author-ended", "repo": repo, "pr": pr, "head": pub["head"]}


def stamp(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def snapshot(*, forge: str, now: float, live: list[dict], tickets: list[dict],
             ended: list[dict], ledger: list[dict], outbox: list[dict]) -> dict:
    """The `draft_jobs` document for one forge, every input already read."""
    if forge not in FORGES:
        raise ValueError("unknown forge")
    jobs = [row for rec in live if (row := _job_row(rec, "live", forge))]
    jobs += [row for rec in tickets if (row := _job_row(rec, "queued", forge))]
    seen = set()
    for rec in ended:
        row = ended_author(rec, forge)
        if row and (key := (row["repo"], row["pr"], row["head"])) not in seen:
            seen.add(key)
            jobs.append(row)
    return {"complete": True, "observed_at": stamp(now), "jobs": jobs,
            "recruits_last_hour": recent_admissions(ledger, now),
            "offered": offered(ledger, outbox, forge)}


def incomplete(now: float, why: str) -> dict:
    """What the command publishes when a read failed: Chaski disables draft
    offers for that tick instead of trusting the previous file."""
    return {"complete": False, "observed_at": stamp(now), "jobs": [],
            "recruits_last_hour": 0, "offered": [], "error": why[:200]}


def write_atomic(path: Path, doc: dict) -> None:
    """Replace `path` whole: the producer reads it on its own schedule and must
    never see half a file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(doc, fh, sort_keys=True, separators=(",", ":"))
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------- admission

def forge_state(ev: dict, info) -> tuple[str, str]:
    """("ok", "") while the PR is still an open draft at the offered head;
    ("superseded", why) when it is not; ("pending", why) when unread."""
    if not isinstance(info, dict) or not info:
        return "pending", "PR state UNKNOWN"
    if info.get("merged") is True or info.get("merged_at"):
        return "superseded", "pr-merged"
    if info.get("state") != "open":
        return ("superseded", "pr-closed") if info.get("state") == "closed" else (
            "pending", "PR open state UNKNOWN")
    if info.get("draft") is False:
        return "superseded", "no longer a draft"
    if info.get("draft") is not True:
        return "pending", "draft state UNKNOWN"
    sha = (info.get("head") or {}).get("sha") if isinstance(info.get("head"), dict) else None
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        return "pending", "PR head UNKNOWN"
    if sha != ev["head"]:
        return "superseded", f"head moved to {sha[:12]}"
    return "ok", ""


def trust_hold(ev: dict, info: dict, rules: dict) -> str:
    """Why this author or these labels forbid a finisher, or "". Every reason
    here leaves the event pending: a lifted hold or corrected trust list admits
    the same head again within the pending window."""
    user = info.get("user") if isinstance(info.get("user"), dict) else {}
    login = user.get("login")
    if not isinstance(login, str) or not login:
        return "PR author UNKNOWN"
    # GitHub spells the type "Bot", Forgejo "bot".
    if str(user.get("type")).lower() == "bot" or login.endswith("[bot]") or login in rules["skip_authors"]:
        return f"author {login} is not finished automatically"
    head = info.get("head") if isinstance(info.get("head"), dict) else {}
    ref = head.get("ref")
    if not isinstance(ref, str) or any(ref.startswith(p) for p in rules["skip_branch_prefixes"]):
        return "head branch is skipped or UNKNOWN"
    base_repo = (info.get("base") or {}).get("repo") if isinstance(info.get("base"), dict) else None
    head_repo = head.get("repo")
    if (not isinstance(head_repo, dict) or not isinstance(base_repo, dict)
            or head_repo.get("full_name") != base_repo.get("full_name")
            or head_repo.get("full_name") != ev["repo"]):
        return "head is not proved to live in the base repository"
    association = info.get("author_association")
    if not (login in rules["trusted_logins"]
            or providers.for_record(ev).associations and association in rules["trusted_associations"]):
        return f"author {login} is not trusted"
    labels = info.get("labels")
    if not isinstance(labels, list) or len(labels) > MAX_LABELS:
        return "labels unreadable; counted as held"
    names = set()
    for label in labels:
        name = label.get("name") if isinstance(label, dict) else None
        if not isinstance(name, str):
            return "labels unreadable; counted as held"
        names.add(name)
    held = sorted(names & rules["hold_labels"])
    return f"hold label {held[0]}" if held else ""


def busy(ev: dict, live: list[dict], tickets: list[dict]) -> str | None:
    """The live job or queued ticket already on this PR or item, of any kind.
    One finisher only: a review, a fix, a backstop recruit or another finisher
    each mean the draft is not abandoned."""
    forge = ev.get("forge", "github")
    for rec in [*live, *tickets]:
        same_pr = (rec.get("forge", "github") == forge and rec.get("repo") == ev["repo"]
                   and rec.get("pr") is not None and str(rec.get("pr")) == str(ev["pr"]))
        if same_pr or (ev.get("item") and rec.get("item") == ev["item"]):
            return rec.get("name") or rec.get("id") or "?"
    return None


def recruited(ev: dict, records: list[dict]) -> str | None:
    """The job or ticket this exact event already created, live or ended. A
    drain that crashed after a spawn must not recruit a second finisher once
    the first one ends."""
    for rec in records:
        if rec.get("request_id") == ev["event_id"]:
            return rec.get("name") or rec.get("id") or "?"
    return None


def prompt_addendum() -> str:
    """The fixed finisher instruction, with the limits of a task job's tools."""
    return ("\n\nSTALE DRAFT: " + FINISH_TASK + " Marking the PR ready or closing it is a forge "
            "write this job cannot make: report done with the finished head when it is ready "
            "for review, or blocked with the one-line close reason when it is superseded. "
            "Respect holds and other owners; do not take other work.")
