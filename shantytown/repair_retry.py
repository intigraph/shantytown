"""One extra repair for a PR head whose repair job ended and changed nothing.

A PR event's step runs once per head. When that job ends without moving the
head, the same red or conflicting PR was never offered again and sat with no
live job. This module decides, from the job and event ledgers only, whether the
drain may offer that step once more. The drain then proves the condition again
at the pinned head and applies every ordinary hold, cap and spawn check.

UNKNOWN never retries: each fact below must be recorded, not inferred from a
missing field. Jobs that ended before the teardown record existed have none.
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path
import subprocess
import time

from . import ephemeral as eph, pr_events as pe

# Teardown's own observation of a triage job's checkout, on its job record.
FIELD = "teardown_publication"
SKIPPED = "skipped"
# (job, reason) of the steps that may be offered again.
STEPS = {("task", "ci-red"), ("triage", "pr-dirty")}
# The initial triage and its three re-offers, shared by every reason at a head.
MAX_TRIAGES = 4
_NOT_RUN = ("launch refused", "launch failed", "launch requeued")


def observe(rec: dict, *, git, now: float | None = None) -> dict | None:
    """What teardown saw in a PR triage job's checkout, before disposing of it.

    `skipped` means only this: the checkout was clean and still at the leased
    launch head, so teardown published nothing. It does not say that the job
    never pushed; the retry reads the publication evidence for that."""
    if rec.get("job") != "triage" or not eph.source_job(rec):
        return None
    out = {"job": rec.get("name"), "forge": rec.get("forge") or "github", "repo": rec["repo"],
           "pr": rec["pr"], "head": rec.get("head"), "at": time.time() if now is None else now}

    def unproved(why):
        return dict(out, state="unproved", reason=why)
    lease, ws = rec.get("publication_binding"), rec.get("workspace")
    head = rec.get("head")
    if (not isinstance(lease, dict) or not eph._SHA.fullmatch(str(head or "")) or lease.get("head") != head
            or lease.get("repo", rec["repo"]) != rec["repo"] or lease.get("pr", rec["pr"]) != rec["pr"]):
        return unproved("the launch lease does not name this job's repository, PR and head")
    if not ws or Path(ws).is_symlink() or not Path(ws).is_dir():
        return unproved("checkout missing")
    try:
        read = git("-C", ws, "rev-parse", "--verify", "HEAD^{commit}")
        if read.returncode:
            return unproved("checkout HEAD unreadable")
        if read.stdout.strip() != head:
            return unproved("checkout HEAD differs from the launch head")
        if eph.worktree_holds_work(Path(ws), base=head, git=git):
            return unproved("checkout is not clean, or its status is unreadable")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return unproved(f"checkout unreadable ({type(error).__name__})")
    return dict(out, state=SKIPPED)


def _ran(job: dict) -> bool:
    """False for a record that never worked: a failed launch, or a job whose
    ticket was queued again for capacity and now owns the attempt."""
    return (job.get("result") or {}).get("cause") not in _NOT_RUN and not job.get("capacity_ticket")


def _ended(job: dict) -> bool:
    at = job.get("torn_down_at")
    return (job.get("state") == eph.DONE and isinstance(job.get("result"), dict)
            and isinstance(at, (int, float)) and not isinstance(at, bool))


def completed(job: dict) -> bool:
    result = job.get("result") or {}
    return (result.get("cause") == "report" and isinstance(result.get("verdict"), str)
            and result["verdict"] not in ("", "blocked", "failed"))


def unpushed(job: dict) -> bool:
    """Positive evidence that this ended job left the PR at its launch head.
    Any push, refusal, failed or uncertain publication says no."""
    head, name = job.get("head"), job.get("name")
    if (not eph._SHA.fullmatch(str(head or "")) or pe.terminal_triage(job)
            or any(job.get(key) for key in ("publication_receipt_error", "branch_checkpoint",
                                            "repair_bundle"))):
        return False
    end, published = job.get("end_publication"), job.get("publication")
    if job.get("job") == "triage":
        seen = job.get(FIELD)
        return (not end and not published and isinstance(seen, dict) and seen.get("state") == SKIPPED
                and (seen.get("job"), seen.get("forge"), seen.get("repo"), seen.get("pr"), seen.get("head"))
                == (name, job.get("forge") or "github", job.get("repo"), job.get("pr"), head))
    # A task's ending names the head it left. "published" at the launch head is
    # the forge's read-back of an unmoved PR; "local" kept nothing back only if
    # the checkout, too, still sits at the launch head.
    if not isinstance(end, dict) or end.get("uncommitted") or end.get("checkpoint"):
        return False
    same = (isinstance(published, dict) and published.get("verified") is True
            and (published.get("repo"), published.get("pr"), published.get("head"))
            == (job.get("repo"), job.get("pr"), head))
    return ((end.get("head"), end.get("pr")) == (head, job.get("pr"))
            and (end.get("state") == "published" and same
                 or end.get("state") == "local" and (published is None or same)))


def _dirty(job: dict) -> bool:
    return (job.get("recruit") or {}).get("source") == pe.RECRUIT_SOURCES["triage", "pr-dirty"]


def spent_conflict(job: dict) -> bool:
    """A conflict repair that completed and pushed nothing. It uses one of the
    head's triages, exactly like a blocked one."""
    return job.get("job") == "triage" and _dirty(job) and _ended(job) and completed(job) and unpushed(job)


def _attempts(ev: dict, jobs: list[dict]) -> list[dict] | None:
    """This event's jobs, oldest first, or None when any is ambiguous."""
    want = (ev["job"], ev.get("forge", "github"), ev["repo"], ev["pr"], ev["head"])
    out = []
    for job in jobs:
        same = (job.get("job"), job.get("forge") or "github", job.get("repo"), job.get("pr"),
                job.get("head")) == want
        if job.get("request_id") != ev["event_id"]:
            if same and not job.get("request_id") and _ran(job):
                return None         # started by hand: whose result was it?
            continue
        if not _ran(job):
            continue
        if (not same or not isinstance(job.get("spawned_at"), (int, float))
                or (job.get("recruit") or {}).get("source") != pe.recruit_source(ev)):
            return None
        out.append(job)
    return sorted(out, key=lambda job: job["spawned_at"])


def _triages(ev: dict, jobs: list[dict]) -> int:
    scope = (ev.get("forge", "github"), ev["repo"], ev["pr"], ev["head"])
    return sum((job.get("forge") or "github", job.get("repo"), job.get("pr"), job.get("head")) == scope
               and (pe._retryable_triage(job) or spent_conflict(job)) for job in jobs)


def _judge(ev: dict, retried: dict | None, jobs: list[dict]) -> tuple[str, str] | None:
    attempts = _attempts(ev, jobs)
    if not attempts or not _ended(attempts[-1]):
        return None
    last = attempts[-1]
    if ev["job"] == "triage" and not completed(last):
        return None                 # blocked and failed triages have their own re-offers
    if retried is not None:
        # The extra attempt was started. Judge it, never its predecessor.
        if last["name"] == retried["retry_of"] or last["spawned_at"] < retried["at"]:
            return None
        return "exhausted", last["name"]
    if not unpushed(last):
        return None
    if ev["job"] == "task":
        if len(attempts) != 1 or not (completed(last) or pe.unsuccessful(last)):
            return None
        return "retry", last["name"]
    head = [job for job in jobs if job.get("job") == "triage"
            and (job.get("forge") or "github", job.get("repo"), job.get("pr"), job.get("head"))
            == (ev.get("forge", "github"), ev["repo"], ev["pr"], ev["head"])]
    if any(pe.terminal_triage(job) for job in head) or sum(map(completed, attempts)) != 1:
        return None
    return ("retry" if _triages(ev, jobs) < MAX_TRIAGES else "exhausted"), last["name"]


def decide(root, events: list[dict], settled: dict) -> dict[str, tuple[str, str]]:
    """event_id -> ("retry" | "exhausted", the ended job's name)."""
    wanted = {ev["event_id"]: ev for ev in events
              if (ev.get("job"), ev.get("reason")) in STEPS and ev.get("pr")
              and settled.get(ev["event_id"], {}).get("outcome") == "admitted"}
    if not wanted:
        return {}
    scopes = {(ev["repo"], ev["pr"]) for ev in wanted.values()}
    jobs = [job for job in eph.records(
                root, include_archive=True, where=lambda row: row.get("job") in ("task", "triage")
                and (row.get("repo"), row.get("pr")) in scopes)
            if (job.get("repo"), job.get("pr")) in scopes]
    # The first intent line of the extra attempt. It outlives a crash and any
    # number of duplicate events, so the allowance is spent once per head.
    retried = {}
    for row in pe._ledger(root):
        if row.get("retry_of") and row.get("outcome") == "admitted":
            retried.setdefault(row["event_id"], row)
    started = {row["event_id"]: row for row in pe._spawn_intents(root) if row.get("retry_of")}
    out = {}
    for eid, ev in wanted.items():
        row = retried.get(eid)
        if row is None and eid in started:
            # A crash can lose the admission line. The job itself then proves it.
            attempts = _attempts(ev, jobs) or []
            if attempts and attempts[-1]["name"] != started[eid]["retry_of"]:
                row = started[eid]
        if row is not None:
            row = {**row, "at": started.get(eid, row)["at"]}
        if verdict := _judge(ev, row, jobs):
            out[eid] = verdict
    return out


def spent_heads(jobs: list[dict]) -> Counter:
    return Counter((job.get("repo"), job.get("pr"), job.get("head")) for job in jobs if spent_conflict(job))
