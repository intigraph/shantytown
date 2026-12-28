"""The hold label a review's REQUEST CHANGES puts on its pull request.

A refused head still merged at green: the scheduled auto-merge pass arms every
in-repository PR without a hold label, and st's own disarm on a REQUEST CHANGES
only removed the arm that existed at that moment. The next pass armed the
refused head again, and a person had to switch auto-merge off by hand. The arm
path already refuses a held PR, so the controller sets the label and keeps a
record of having done so: an APPROVE later removes only a hold st set itself,
never one a person or anything else set. "Set itself" is the newest `labeled
hold` event, carrying the id st recorded and made by st's own login: an event
id alone let a hold that another account set count as st's. A task job launched with --hold takes
such a hold over: the person who asked for it wants the PR to wait past the
approve, so st gives up its claim on the label.

Every outcome is a line for the job result. A read or write that cannot be
proved says UNKNOWN; nothing here reports "held" without the label read back.
"""
from __future__ import annotations

import calendar
import json
import os
import re
import subprocess
import time
from pathlib import Path

LABEL = "hold"
#: The names the merge gate and the arm path both treat as a merge hold.
HOLD_NAMES = {"hold", "do-not-merge"}
_SHA = re.compile(r"[0-9a-f]{40}")
#: Issue events are read oldest first; past this many pages the latest
#: labelling is unread, and an unread labelling cannot prove st's ownership.
_EVENT_PAGES = 10


def _path(root, repo: str, pr: int) -> Path:
    return Path(root) / "ephemeral" / "review-holds" / f"{repo.replace('/', '__')}#{int(pr)}.json"


def read_record(root, repo: str, pr: int) -> dict | None:
    """st's record of a hold it set on repo#pr, or None. A damaged record is
    returned as {} so the caller leaves the label alone rather than guessing."""
    try:
        record = json.loads(_path(root, repo, pr).read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def _write_record(root, repo, pr, record):
    path = _path(root, repo, pr)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, sort_keys=True))
    os.replace(tmp, path)


def _drop_record(root, repo, pr):
    _path(root, repo, pr).unlink(missing_ok=True)


def take_over(root, repo: str, pr: int) -> str:
    """Give up st's claim on repo#pr's hold for a job launched with --hold.

    Without this an APPROVE removed the label a person had asked for, because a
    review had set it first, and then armed the merge. Returns a line for the
    job result, "" when no review holds the PR; the label itself is untouched."""
    record = read_record(root, repo, pr)
    if record is None:
        return ""
    try:
        _drop_record(root, repo, pr)
    except OSError as error:
        return (f"hold: st's record of a review hold on {repo}#{pr} could not be dropped "
                f"({type(error).__name__}); the hold stays, but delete {_path(root, repo, pr)} "
                "before the next approve")
    if not record.get("review"):
        return (f"hold: st's record of a review hold on {repo}#{pr} was unreadable and is dropped; "
                "the hold stays and no approve removes it")
    return (f"hold: --hold took over the hold that review {record['review']} set on {repo}#{pr}; "
            "no approve removes it")


def _held_job(root, repo, pr, since) -> str:
    """The --hold job that claims repo#pr since st labelled it, or "".

    take_over runs when the job ends, because the ledger is read-only inside a
    job's sandbox; an approve can come first. A job that ended before the
    labelling is no claim: st found no label then, so that hold was lifted."""
    from . import ephemeral as eph
    from .ephemeral_archive import _ended
    for job in eph.records(root):
        bound = job.get("pr") or (job.get("publication") or {}).get("pr")
        publication = job.get("publication") or {}
        if ((job.get("hold") is True or publication.get("hold")) and bound == pr
                and str(job.get("repo") or "").casefold() == repo.casefold()
                and ((ended := _ended(job)) is None or ended >= since)):
            return job["name"]
    return ""


def _labels(info) -> set[str]:
    """The PR's label names, casefolded; ValueError when the set is unproved."""
    raw = info.get("labels") if isinstance(info, dict) else None
    if (not isinstance(raw, list) or any(
            not isinstance(x, dict) or not isinstance(x.get("name"), str) or not x["name"].strip()
            for x in raw)):
        raise ValueError("the PR labels are unreadable")
    return {x["name"].casefold() for x in raw}


def _pr(gh, repo, pr):
    info = gh(f"repos/{repo}/pulls/{pr}")
    head = (info.get("head") or {}).get("sha") if isinstance(info, dict) else None
    if not isinstance(info, dict) or info.get("number") != pr or not _SHA.fullmatch(head or ""):
        raise ValueError("the PR identity or head is unproved")
    return info, head


def _own_login(gh) -> str:
    """The login st's forge credentials act as; ValueError when unproved."""
    me = gh("user")
    login = me.get("login") if isinstance(me, dict) else None
    if not isinstance(login, str) or not login.strip():
        raise ValueError("st's own forge login is unreadable")
    return login


def _actor(event) -> str:
    return str((event.get("actor") or {}).get("login") or "") if isinstance(event, dict) else ""


def _last_labelling(gh, repo, pr):
    """The newest `labeled hold` event as (id, actor login), None if there is
    none. Raises ValueError when the event history cannot be read completely."""
    newest = None
    last_id = 0
    for page in range(1, _EVENT_PAGES + 1):
        events = gh(f"repos/{repo}/issues/{pr}/events?per_page=100&page={page}")
        if not isinstance(events, list):
            raise ValueError("the PR's label events are unreadable")
        for event in events:
            if not isinstance(event, dict) or not event.get("event"):
                raise ValueError("unreadable issue event")
            if event["event"] not in ("labeled", "unlabeled"):
                continue
            name = (event.get("label") or {}).get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("unreadable label event")
            if name.casefold() != LABEL:
                continue
            # A removal with no visible replacement cannot prove the live
            # label still belongs to the actor of a previous addition.
            if type(event.get("id")) is not int or event["id"] <= last_id:
                raise ValueError("hold event order is unproved")
            last_id = event["id"]
            newest = (last_id, _actor(event)) if event["event"] == "labeled" else None
        if len(events) < 100:
            return newest
    raise ValueError("the PR's label events run past the pages st reads")


def _api(run, method, path, payload=None):
    argv = ["gh", "api", "-X", method, path]
    kw = dict(capture_output=True, text=True, timeout=60)
    if payload is not None:
        argv += ["--input", "-"]
        kw["input"] = json.dumps(payload)
    try:
        result = run(argv, **kw)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return type(error).__name__
    if result.returncode:
        return f"exited {result.returncode}: " + (result.stderr or result.stdout or "").strip()[:160]
    return ""


def place(root, rec: dict, refused: str, *, gh, run=subprocess.run, now=None) -> tuple[str, str]:
    """Hold repo#pr after a REQUEST CHANGES at `refused`. Returns (note, problem).

    Only a refused head that is still the PR's head is held: a newer head is
    new work nobody has refused yet. A hold already present stays as it is and
    st writes no record for it, so no approve removes it. A record st already
    holds from an earlier refusal is kept untouched: release decides from the
    label events whether that hold is still st's."""
    repo, pr, name = rec["repo"], int(rec["pr"]), rec.get("name")
    try:
        if not _SHA.fullmatch(refused or ""):
            raise ValueError("the refused head is not a full SHA")
        info, current = _pr(gh, repo, pr)
        if current != refused:
            return (f"hold not set: the refused head {refused[:12]} is no longer the head of "
                    f"{repo}#{pr} (now {current[:12]})"), ""
        if _labels(info) & HOLD_NAMES:
            # A second refusal while st's own hold stands used to report "a
            # hold st did not set", which was false: the record is st's.
            if (earlier := read_record(root, repo, pr)) is not None:
                by = f" by review {earlier['review']}" if earlier.get("review") else ""
                return (f"hold: {repo}#{pr} is already held; st's record of the hold set earlier"
                        f"{by} is kept and the label left as it is"), ""
            return f"hold: {repo}#{pr} already carries a hold st did not set; left as it is", ""
        if error := _api(run, "POST", f"repos/{repo}/issues/{pr}/labels", {"labels": [LABEL]}):
            raise ValueError(f"the label write was refused ({error})")
        back, head = _pr(gh, repo, pr)
        if LABEL not in _labels(back):
            raise ValueError("the hold label did not read back")
        try:
            own = _own_login(gh)
            newest = _last_labelling(gh, repo, pr)
            event = newest[0] if newest and newest[1].casefold() == own.casefold() else None
        except Exception:  # noqa: BLE001 - the hold stands; only st's claim is unproved
            own, event = None, None
        _write_record(root, repo, pr, {
            "repo": repo, "pr": pr, "review": name, "head": refused, "event": event, "actor": own,
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))})
        note = f"hold: st set the {LABEL} label on {repo}#{pr} at refused head {refused[:12]} (read back)"
        if head != refused:
            note += f"; the head moved to {head[:12]} meanwhile"
        if event is None:
            note += "; its label event is unread, so st will not remove this hold itself"
        return note, ""
    except Exception as error:  # noqa: BLE001 - reporting and the disarm still follow
        return "", (f"hold UNKNOWN on {repo}#{pr}: {type(error).__name__}: {str(error)[:200]}; "
                    f"the PR is NOT proved held, set the {LABEL} label by hand now")


def release(root, rec: dict, approved: str, *, gh, run=subprocess.run) -> tuple[str, str]:
    """Remove the hold st set on repo#pr, after an APPROVE at the current head.
    Returns (note, problem). A hold st did not set, or cannot prove it set, stays."""
    repo, pr = rec["repo"], int(rec["pr"])
    record = read_record(root, repo, pr)
    if record is None:
        return "", ""
    try:
        if not record or not _SHA.fullmatch(record.get("head") or ""):
            raise ValueError("st's hold record is damaged; the hold stays")
        since = calendar.timegm(time.strptime(record.get("at") or "", "%Y-%m-%dT%H:%M:%SZ"))
        if job := _held_job(root, repo, pr, since):
            _drop_record(root, repo, pr)
            return (f"hold kept on {repo}#{pr}: job {job} was launched with --hold and took it "
                    "over; it is not st's to remove"), ""
        info, current = _pr(gh, repo, pr)
        if approved != current:
            return (f"hold kept on {repo}#{pr}: the approve at {str(approved)[:12]} is not the "
                    f"current head {current[:12]}"), ""
        labels = _labels(info)
        if info.get("draft") is not False or "do-not-merge" in labels:
            return f"hold kept on {repo}#{pr}: ready status or exclusive review hold unproved", ""
        if LABEL not in labels:
            _drop_record(root, repo, pr)
            return f"hold: the {LABEL} label st set on {repo}#{pr} is already gone", ""
        newest = _last_labelling(gh, repo, pr) if record.get("event") is not None else None
        if (newest is None or type(record["event"]) is not int or newest[0] != record["event"]
                or newest[1].casefold() != (record.get("actor") or "").casefold()
                or newest[1].casefold() != _own_login(gh).casefold()):
            _drop_record(root, repo, pr)
            return (f"hold kept on {repo}#{pr}: the {LABEL} label was set again after st's, "
                    "by another login, or st's own labelling is unproved; it is not st's to remove"), ""
        if error := _api(run, "DELETE", f"repos/{repo}/issues/{pr}/labels/{LABEL}"):
            raise ValueError(f"the label removal was refused ({error})")
        if LABEL in _labels(_pr(gh, repo, pr)[0]):
            raise ValueError("the hold label still reads back")
        _drop_record(root, repo, pr)
        return (f"hold: removed the {LABEL} label st set on {repo}#{pr} "
                f"(review {record.get('review')}, head {record['head'][:12]}) after an approve "
                f"at {approved[:12]} (read back)"), ""
    except Exception as error:  # noqa: BLE001 - the hold staying is the safe outcome
        return "", (f"hold release UNKNOWN on {repo}#{pr}: {type(error).__name__}: "
                    f"{str(error)[:200]}; the hold stays")
