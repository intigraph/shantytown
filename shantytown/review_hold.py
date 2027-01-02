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

A pull request st opened as a held draft is the other case (ReviewRelease). When
the hold's record says that it waits only for an independent review, the approve
itself marks the draft ready and removes the hold, just before the arm. Approved
drafts otherwise waited for a person who had nothing left to decide.

Neither of the two removes a label that another hold of the PR still needs. The
forge's history shows st's removal like anybody else's, so a hold whose own label
was lost was "set and removed" by a refusal and its later approve, and the head
landed. `stands` is the question that every landing asks (required_review.state).
It comes before the removal and once more after it. Neither look helps when st dies
in between, or when another host looks at that moment. So a notice that no removal in
the next minutes releases anything is on the pull request first (hold_comment.announce).
Without it the label stays, and so it does when those minutes are nearly over, or when
the forge would land the head by itself once the label is gone (_remove). Putting the
label back is a help for people, and nothing rests on it.

Every outcome is a line for the job result. A read or write that cannot be
proved says UNKNOWN; nothing here reports "held" without the label read back.
"""
from __future__ import annotations

import calendar
from contextlib import contextmanager
import fcntl
import json
import os
import re
import subprocess
import time
from pathlib import Path

from . import hold_comment

LABEL = "hold"
#: The names the merge gate and the arm path both treat as a merge hold.
HOLD_NAMES = {"hold", "do-not-merge"}
_SHA = re.compile(r"[0-9a-f]{40}")
#: Issue events are read oldest first; past this many pages the latest
#: labelling is unread, and an unread labelling cannot prove st's ownership.
_EVENT_PAGES = 10
#: The issue events API's own name. The webhook action is spelled differently
#: (converted_to_draft), and matching that one here would never see anything.
_REDRAFTED = "convert_to_draft"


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
    labelling has no claim on st's label. The lost label does not say that its
    own hold is over; release asks that question separately."""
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


def _events(gh, repo, pr):
    """Every issue event, oldest first. Raises ValueError when the history
    cannot be read completely."""
    for page in range(1, _EVENT_PAGES + 1):
        events = gh(f"repos/{repo}/issues/{pr}/events?per_page=100&page={page}")
        if not isinstance(events, list):
            raise ValueError("the PR's label events are unreadable")
        for event in events:
            if not isinstance(event, dict) or not event.get("event"):
                raise ValueError("unreadable issue event")
            yield event
        if len(events) < 100:
            return
    raise ValueError("the PR's label events run past the pages st reads")


def _last_labelling(gh, repo, pr, *, events=None):
    """The newest `labeled hold` event as (id, actor login), None if there is
    none. Raises ValueError when the event history cannot be read completely."""
    newest = None
    last_id = 0
    for event in _events(gh, repo, pr) if events is None else events:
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
    return newest


def _api(run, method, path, payload=None):
    argv = ["gh", "api", "-X", method, path]
    kw = dict(capture_output=True, text=True, timeout=hold_comment.CALL)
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


def _announce(gh, run, info, repo, pr, head, event):
    """The notice that must be on the PR before st removes its label; raises without it."""
    from .pr_auto_merge import refuse_armed
    refuse_armed(info, repo, pr, head, run=run)     # no notice for a removal that _remove would refuse

    def api(path, body=None):
        # A refused or lost write is settled by the read back.
        return gh(path) if body is None else _api(run, "POST", path, body)
    return hold_comment.announce(api, repo, pr, head, event)


def _remove(run, info, repo, pr, head, announced) -> str:
    """Send the one removal that `announced` allows. Returns what was wrong with the
    reply, and raises when nothing was sent. Only an accepted reply proves that the
    removal is not on its way any more; a lost one can still arrive."""
    from .pr_auto_merge import refuse_armed
    attempt, started = announced
    refuse_armed(info, repo, pr, head, run=run)
    hold_comment.in_time(started)               # last, with nothing slow after it
    error = _api(run, "DELETE", f"repos/{repo}/issues/{pr}/labels/{LABEL}")
    if not error:
        hold_comment.RETURNED.add(attempt)
    return error


def place(root, rec: dict, refused: str, *, gh, run=subprocess.run, now=None, claim=True) -> tuple[str, str]:
    """Hold repo#pr after a REQUEST CHANGES at `refused`. Returns (note, problem).

    Only a refused head that is still the PR's head is held: a newer head is
    new work nobody has refused yet. A hold already present stays as it is and
    st writes no record for it, so no approve removes it. A record st already
    holds from an earlier refusal is kept untouched: release decides from the
    label events whether that hold is still st's. Without `claim` the label stands for
    somebody else, and st writes no record by which an approve could remove it."""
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
        if not claim:
            return f"hold: st set the {LABEL} label on {repo}#{pr} again; only a person lifts it", ""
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


def _not_sts(record, approved, info, current, gh):
    """(why the label that `info` shows is not st's to remove or "", whether its record is over)."""
    repo, pr = record["repo"], record["pr"]
    if approved != current:
        return (f"hold kept on {repo}#{pr}: the approve at {str(approved)[:12]} is not the "
                f"current head {current[:12]}"), False
    labels = _labels(info)
    if info.get("draft") is not False or "do-not-merge" in labels:
        return f"hold kept on {repo}#{pr}: ready status or exclusive review hold unproved", False
    if LABEL not in labels:
        return f"hold: the {LABEL} label st set on {repo}#{pr} is already gone", True
    newest = _last_labelling(gh, repo, pr) if record.get("event") is not None else None
    if (newest is None or type(record["event"]) is not int or newest[0] != record["event"]
            or newest[1].casefold() != (record.get("actor") or "").casefold()
            or newest[1].casefold() != _own_login(gh).casefold()):
        return (f"hold kept on {repo}#{pr}: the {LABEL} label was set again after st's, "
                "by another login, or st's own labelling is unproved; it is not st's to remove"), True
    return "", False


def release(root, rec: dict, approved: str, *, gh, stands, run=subprocess.run) -> tuple[str, str]:
    """Remove the hold st set on repo#pr, after an APPROVE at the current head.
    Returns (note, problem). A hold st did not set, or cannot prove it set, stays.

    `stands(info)` says which other hold of this PR the approve does not release, as
    far as `info` shows it, or "". The forge removes no label on a condition, so the
    label is read again after that question, and the question is asked again after the
    removal. A hold that came in between gets the label back."""
    repo, pr = rec["repo"], int(rec["pr"])
    if read_record(root, repo, pr) is None:
        return "", ""
    try:
        with _release_lock(root, repo, pr):
            return _release(root, rec, repo, pr, approved, gh=gh, stands=stands, run=run)
    except Exception as error:  # noqa: BLE001 - the hold staying is the safe outcome
        return "", (f"hold release UNKNOWN on {repo}#{pr}: {type(error).__name__}: "
                    f"{str(error)[:200]}; the hold stays")


def _release(root, rec, repo, pr, approved, *, gh, stands, run):
    record = read_record(root, repo, pr)
    if record is None:
        return "", ""                           # another approve removed it while this one waited
    if not record or not _SHA.fullmatch(record.get("head") or ""):
        raise ValueError("st's hold record is damaged; the hold stays")
    since = calendar.timegm(time.strptime(record.get("at") or "", "%Y-%m-%dT%H:%M:%SZ"))
    if job := _held_job(root, repo, pr, since):
        _drop_record(root, repo, pr)
        return (f"hold kept on {repo}#{pr}: job {job} was launched with --hold and took it "
                "over; it is not st's to remove"), ""
    for asked in (False, True):
        info, current = _pr(gh, repo, pr)
        note, over = _not_sts({**record, "repo": repo, "pr": pr}, approved, info, current, gh)
        if over:
            _drop_record(root, repo, pr)
        if note:
            return note, ""
        # The record stays: once that hold is over, a later approve can go on.
        if not asked:
            if why := stands(info):
                return f"hold kept on {repo}#{pr}: another hold needs the {LABEL} label. {why}", ""
            # Not earlier: while the label stays for another hold, its removal is a release.
            announced = _announce(gh, run, info, repo, pr, current, record["event"])
    error = _remove(run, info, repo, pr, current, announced)
    try:
        gone = LABEL not in _labels(_pr(gh, repo, pr)[0])
        # As the PR was before: st's own removal releases no hold that came since.
        why = stands(info) if gone else ""
    except Exception as failure:  # noqa: BLE001 - an unproved PR must not stay unheld
        gone, why = True, f"{type(failure).__name__}: {str(failure)[:200]}"
    if not gone:
        raise ValueError(f"the {LABEL} label still reads back ({error or 'no error'})")
    if why:
        return "", (f"hold: st removed its {LABEL} label on {repo}#{pr}, which is not proved free of "
                    f"another hold; {_rehold(root, rec, getattr(why, 'used', False), gh=gh, run=run)}. {why}")
    _drop_record(root, repo, pr)
    return (f"hold: removed the {LABEL} label st set on {repo}#{pr} "
            f"(review {record.get('review')}, head {record['head'][:12]}) after an approve "
            f"at {approved[:12]} (read back)"
            + (f"; the reply was lost ({error}), so nothing lands before the time in the removal notice is over"
               if error else "")), ""


def _rehold(root, review, theirs=False, *, gh, run) -> str:
    """Put the label back as a review's own hold, which a later approve removes.

    `theirs`: the removal perhaps ended somebody's own label, so this one is not st's."""
    try:
        repo, pr = review["repo"], int(review["pr"])
        if theirs:
            _drop_record(root, repo, pr)
        _note, problem = place(root, review, _pr(gh, repo, pr)[1], gh=gh, run=run, claim=not theirs)
    except Exception as error:  # noqa: BLE001 - reported, never assumed held
        problem = type(error).__name__
    return (f"the hold is NOT proved restored ({problem[:120]}), set the {LABEL} label by hand now"
            if problem else f"the {LABEL} label is on the PR again")


def _publications(root, repo, pr):
    """The publication receipts of every job on repo#pr, archived ones included.

    Raises ValueError for the first one whose hold waits for more than a review:
    one such claim outlasts every approve, whichever job set the label first."""
    from . import ephemeral as eph
    from .pr_hold import INDEPENDENT_REVIEW

    def same(row):
        return str(row.get("repo") or "").casefold() == repo.casefold() and row.get("pr") == pr

    receipts = []
    for job in eph.records(root, include_archive=True, where=same):
        receipt = job.get("publication") or {}
        if not (same(job) or same({"repo": job.get("repo"), "pr": receipt.get("pr")})):
            continue
        if job.get("hold") is True:
            raise ValueError(f"job {job.get('name')} was launched with --hold, which only a person lifts")
        for found in (receipt, job.get("end_publication") or {}):
            policy = found.get("hold_policy") or {}
            if (found.get("hold") or policy.get("sources")) and policy.get("release") != INDEPENDENT_REVIEW:
                raise ValueError(f"the hold job {job.get('name')} recorded is not marked as waiting "
                                 "only for an independent review")
            receipts.append(found)
    return receipts


class ReviewRelease:
    """The end of a held draft that waits for nothing but an independent review.

    st marks the draft ready and removes the hold only when its own records say
    that it opened this PR, set this very label, and that a review is all the
    hold waits for. pr_auto_merge.arm calls it after every other gate has passed.
    A stopped release is safe to repeat: the PR is ready first and unheld last,
    and a repeat does only what is still missing."""

    def __init__(self, root, review, head, *, gh, approved, stands, run=subprocess.run):
        self.root, self.review, self.head = root, review, head
        self.repo, self.pr = review["repo"], int(review["pr"])
        self.gh, self.run, self.approved, self.stands = gh, run, approved, stands
        #: Until perform, the gates before it expect the label that it will remove.
        self.planned = False

    def _check(self, info):
        """The event that set the hold; ValueError unless it is st's own and waits only for a review."""
        repo, pr = self.repo, self.pr
        if not self.approved:
            raise ValueError("the approve is not proved to come from an agent other than the author")
        head, base = info.get("head") or {}, info.get("base") or {}
        if (info.get("number") != pr or info.get("state") != "open" or info.get("merged") is True
                or not _SHA.fullmatch(self.head or "") or head.get("sha") != self.head
                or any((side.get("repo") or {}).get("full_name") != repo for side in (head, base))):
            raise ValueError(f"{self.head!s:.12} is not proved to be the current head of the open PR")
        if type(info.get("draft")) is not bool:
            raise ValueError("the draft state is unreadable")
        if _labels(info) & HOLD_NAMES != {LABEL}:
            raise ValueError(f"it does not carry exactly the {LABEL} label that st sets")
        receipts = _publications(self.root, repo, pr)
        node = info.get("node_id")
        opened = [r for r in receipts if isinstance(node, str) and node and r.get("verified") is True
                  and (r.get("hold_policy") or {}).get("node_id") == node
                  and r["hold_policy"].get("base_ref") == base.get("ref")
                  and r.get("branch") == head.get("ref")]
        if not opened:
            raise ValueError("no job record proves that st opened this PR against this base")
        if info["draft"] and not any((r.get("hold") or {}).get("draft") is True for r in opened):
            raise ValueError("st did not open it as a draft for this hold")
        events = list(_events(self.gh, repo, pr))
        if any(event["event"] == _REDRAFTED for event in events):
            raise ValueError("somebody made it a draft again after st opened it")
        newest, own = _last_labelling(self.gh, repo, pr, events=events), _own_login(self.gh)
        if (newest is None or newest[1].casefold() != own.casefold()
                or str((info.get("user") or {}).get("login") or "").casefold() != own.casefold()
                or not any((r.get("hold") or {}).get("event") == newest[0]
                           and str(r["hold"].get("actor") or "").casefold() == own.casefold()
                           for r in receipts)):
            raise ValueError(f"the {LABEL} label is not proved to be the one st set")
        # A lead can explain the same label anew without setting it again.
        said = hold_comment.newest(self.gh, f"repos/{repo}/issues/{pr}/comments", own, "github")
        words = json.loads(said["body"].splitlines()[0].removeprefix("hold-v1 ")) if said else {}
        if any(words.get(key) != hold_comment.DEFAULT[key] for key in ("kind", "reason")):
            raise ValueError("its newest hold-v1 comment gives another reason, or none can be read")
        return newest[0]

    def plan(self, info):
        """(the PR as it reads once released, "") or (None, why draft and hold stay)."""
        try:
            self._check(info)
        except Exception as error:  # noqa: BLE001 - an unproved hold is never released
            return None, ("st keeps the draft and hold for a person: "
                          f"{str(error)[:200] or type(error).__name__}")
        self.planned = True
        return {**info, "draft": False, "labels": [
            row for row in info["labels"] if row["name"].casefold() != LABEL]}, ""

    def _fresh(self):
        info, head = _pr(self.gh, self.repo, self.pr)
        if head != self.head:
            raise ValueError(f"the head moved to {head[:12]}")
        return info

    def perform(self) -> str:
        """Mark ready, then remove the hold, each read back. Returns the receipt."""
        from .ephemeral import Refused
        where, theirs = f"{self.repo}#{self.pr}", False
        self.planned = False
        with _release_lock(self.root, self.repo, self.pr):
            try:
                info = self._fresh()
                event = self._check(info)
                was_draft = info["draft"]
                if was_draft:
                    error = self._mark_ready(info["node_id"])
                    info = self._fresh()
                    if info.get("draft") is not False:
                        raise ValueError(f"the PR did not read back as ready ({error or 'no error'})")
                    # The label may have become somebody else's in the meantime.
                    event = self._check(info)
                if why := self.stands(info):
                    raise ValueError(why)
                announced = _announce(self.gh, self.run, info, self.repo, self.pr, self.head, event)
                info = self._fresh()
                if self._check(info) != event:
                    raise ValueError(f"the {LABEL} label was set again")
                error = _remove(self.run, info, self.repo, self.pr, self.head, announced)
            except Exception as error:  # noqa: BLE001 - the label is still on the PR
                raise Refused(f"review hold release stopped on {where}: {type(error).__name__}: "
                              f"{str(error)[:200]}; the hold label was not removed") from error
            try:
                after = self._fresh()
                if LABEL in _labels(after):
                    raise ValueError(f"the {LABEL} label still reads back ({error or 'no error'})")
                if after.get("draft") is not False or "do-not-merge" in _labels(after):
                    raise ValueError("the PR became a draft or got another hold")
                # As the PR was before: st's own removal releases no hold that came since.
                if why := self.stands(info):
                    theirs = getattr(why, "used", False)
                    raise ValueError(why)
            except Exception as failure:  # noqa: BLE001 - an unproved PR must not stay unheld
                raise Refused(f"review hold release unproved on {where}: {type(failure).__name__}: "
                              f"{str(failure)[:400]}; {self.rehold(theirs)}") from failure
        return (("marked the draft ready and " if was_draft else "")
                + f"removed the review hold st set on {where} after the approve at "
                f"{self.head[:12]} (read back)")

    def _mark_ready(self, node) -> str:
        try:
            done = self.run(["gh", "api", "graphql", "-f",
                             "query=mutation($id:ID!){markPullRequestReadyForReview("
                             "input:{pullRequestId:$id}){pullRequest{id isDraft}}}",
                             "-f", f"id={node}"], capture_output=True, text=True, timeout=60)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            return type(error).__name__      # a lost reply may have committed; the read decides
        return (done.stderr or done.stdout or "").strip()[:160] if done.returncode else ""

    def rehold(self, theirs=False) -> str:
        return _rehold(self.root, self.review, theirs, gh=self.gh, run=self.run)


@contextmanager
def _release_lock(root, repo, pr):
    """Two approves at once must not remove a hold set between their reads."""
    path = _path(root, repo, pr).with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield
