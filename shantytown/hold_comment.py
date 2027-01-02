"""Public explanations for task pull request holds.

# arming: library -- called by spawn and pull request publication.
"""
from datetime import datetime, timedelta, timezone
import json
import re
import secrets
import sys
import time
from typing import NamedTuple
from urllib.parse import quote

from . import ephemeral as eph, publication_providers as providers, publication_text

DEFAULT = dict(kind="review", reason="waits for an independent review", until=None)
KINDS = {"order", "window", "review", "security", "permissions", "credentials", "workflow", "decision"}
PR = re.compile(r"[A-Za-z0-9_-]+/[A-Za-z0-9_-][A-Za-z0-9_.-]*#[1-9][0-9]*")
DAY = timedelta(days=1)
REMOVAL = "hold-removal-v1"

#: The time limit of one forge call of st, in seconds.
CALL = 60
#: How long a removal notice speaks, from its own time on the forge. Nine calls run one
#: after the other from the writing of a notice to the end of the removal, on the longer
#: of the two ways (ReviewRelease.perform). One more is a reserve for a forge that is
#: slow to carry the last one out.
WINDOW = 10 * CALL
#: The latest start of a removal: its own time limit and the reserve must still fit.
LATEST = WINDOW - 2 * CALL
#: A removal this much older than the notice still counts as covered. Forge times are
#: whole seconds, and two servers of one forge need not agree about them.
BEFORE = 5
#: The attempts of this process whose removal has returned. Nobody else can know that,
#: so for every other process the removal may be on its way until the window ends.
RETURNED: set[str] = set()


def arguments(parser):
    parser.add_argument("--hold-kind", help="order, window, review, security, permissions, credentials, workflow or decision")
    parser.add_argument("--hold-reason", help="one public sentence, up to 200 characters")
    parser.add_argument("--hold-until", help="UTC time within 24 hours, OWNER/REPO#N or decision")


def condition(kind, until, now):
    if until == "decision" and kind == "decision":
        return {"decision": True}
    if PR.fullmatch(until):
        return {"pr": until}
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}Z", until):
        try:
            if now < datetime.fromisoformat(until) <= now + DAY:
                return {"time": until}
        except ValueError:
            pass
    raise eph.Refused("--hold-until requires a future UTC minute within 24 hours, OWNER/REPO#N or decision with kind decision")


def details(args, inherited=None):
    values = {key: getattr(args, "hold_" + key, None) for key in DEFAULT}
    if all(value is None for value in values.values()):
        if not inherited or inherited == DEFAULT:
            return DEFAULT.copy()
        values = inherited
    kind, reason, until = (values.get(key) for key in DEFAULT)
    if kind not in KINDS or not reason or not until:
        raise eph.Refused("supply --hold-kind, --hold-reason and --hold-until together with a supported kind")
    condition(kind, until, datetime.now(timezone.utc))
    if (len(reason) > 200 or not reason.isprintable() or reason.strip() != reason
            or re.search(r"[.?!].*\s+\S|[\w-]+\.[\w-]+|://|@|\b[a-zA-Z]+-[\w]*\d", reason)):
        raise eph.Refused("--hold-reason must be one public sentence of at most 200 characters")
    try:
        from .cli import _registry
        names = {v.casefold() for card in _registry(args).all().exact()
                 for v in (card.name, card.host) if v}
        if any(re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", reason.casefold()) for name in names):
            raise eph.Refused("private hold reason")
        publication_text.scan([("hold reason", reason), ("hold condition", until)])
    except Exception as error:
        raise eph.Refused("hold details did not pass public metadata checks") from error
    return values


def render(values, now):
    values = values or DEFAULT
    until = values["until"] or (now + DAY).strftime("%Y-%m-%dT%H:%MZ")
    return "hold-v1 " + json.dumps(dict(owner="lead", kind=values["kind"], reason=values["reason"],
                                        until=condition(values["kind"], until, now)), separators=(",", ":"))


def _trusted(api, path, row, login, forge, permissions):
    author = row["user"]["login"]
    key = author.casefold()
    if key == login.casefold():
        return True
    if providers.provider_for(forge).associations:
        return row.get("author_association") in ("OWNER", "MEMBER", "COLLABORATOR")
    if key not in permissions:
        repo = path.partition("/issues/")[0]
        try:
            info = api(f"{repo}/collaborators/{quote(author, safe='')}/permission")
            permissions[key] = info.get("permission")
        except Exception:
            # An unreadable permission must never let us overwrite a security hold.
            permissions[key] = None
    return permissions[key] not in ("read", "none")


def newest(api, path, login, forge, permissions=None, mark="hold-v1"):
    from .pr_preflight import pages
    candidates = []
    if permissions is None:
        permissions = {}
    for row in pages(api, path):
        if not row["body"].startswith(mark):
            continue
        if not _trusted(api, path, row, login, forge, permissions):
            continue
        candidates.append((datetime.fromisoformat(row["created_at"]), row["id"], row))
    return max(candidates, key=lambda entry: entry[:2])[2] if candidates else None


def matches(row, login, body):
    return (row is not None and row["user"]["login"].casefold() == login.casefold()
            and row["body"].splitlines()[0] == body)


def _history(api, repo, number, forge):
    from .pr_preflight import pages
    endpoint = "timeline" if providers.provider_for(forge).timeline_labels else "events"
    return pages(api, f"repos/{repo}/issues/{number}/{endpoint}")


def label_history(api, repo, number, forge):
    changes = []
    for row in _history(api, repo, number, forge):
        if (row.get("label") or {}).get("name", "").casefold() != "hold":
            continue
        if providers.provider_for(forge).timeline_labels:
            if row.get("type") != "label":
                continue
            added = row.get("body", "1") == "1"
        else:
            if row.get("event") not in ("labeled", "unlabeled"):
                continue
            added = row["event"] == "labeled"
        changes.append((row["id"], datetime.fromisoformat(row["created_at"]), added, row))
    if not changes:
        raise eph.Refused("hold event unreadable")
    return sorted(changes, key=lambda change: change[0])


class Ambiguous(eph.Refused):
    """The history was read, and it does not say in which order things happened."""


def _pushed(row):
    """The head that a push in a Forgejo timeline left, or None when it names none."""
    try:
        commits = json.loads(row["body"])["commit_ids"]
    except (KeyError, TypeError, ValueError):
        return None
    # Oldest first; a forced push names the old head and the new one.
    return commits[-1] if isinstance(commits, list) and commits and isinstance(commits[-1], str) else None


def release_history(api, repo, number, forge):
    """(label changes, head moves) of one pull request, oldest first, as (id, time, value).

    The value is True for a hold label that was set and False for one that was
    removed; for a move it is the new head, or None when the forge does not name it.
    GitHub lists only forced pushes here. label_history skips a row that it cannot
    read, which is harmless for a comment. A release rests on the order of these
    rows, so here one odd row makes the whole history ambiguous."""
    timeline = providers.provider_for(forge).timeline_labels
    found = []
    for row in _history(api, repo, number, forge):
        what = row.get("type" if timeline else "event") if isinstance(row, dict) else None
        if not isinstance(what, str) or not what:
            raise Ambiguous("an event without a type")
        label = what == "label" if timeline else what in ("labeled", "unlabeled")
        if label:
            name = (row.get("label") or {}).get("name") if isinstance(row.get("label"), dict) else None
            if not isinstance(name, str) or not name.strip():
                raise Ambiguous("a label event without a label")
            if name.casefold() != "hold":
                continue
            if timeline and row.get("body") not in ("1", ""):
                raise Ambiguous("a label event that does not say set or removed")
            value = row["body"] == "1" if timeline else what == "labeled"
        elif what == ("pull_push" if timeline else "head_ref_force_pushed"):
            value = _pushed(row) if timeline else None
        else:
            continue
        where = row.get("pull_request_url")
        if where and str(where).rstrip("/").rsplit("/", 1)[-1] != str(number):
            raise Ambiguous("an event of another pull request")
        try:
            at = datetime.fromisoformat(row["created_at"])
            assert at.tzinfo is not None and type(row["id"]) is int and row["id"] > 0
        except (AssertionError, KeyError, TypeError, ValueError):
            raise Ambiguous("an event without a usable time or id") from None
        found.append((row["id"], at.timestamp(), value, label))
    found.sort(key=lambda event: event[0])
    if any(a[0] == b[0] or a[1] > b[1] for a, b in zip(found, found[1:])):
        raise Ambiguous("events whose ids and times disagree about the order")
    return ([event[:3] for event in found if event[3]], [event[:3] for event in found if not event[3]])


class Notice(NamedTuple):
    """A removal notice. `event` is None when it does not say which labelling it means."""
    attempt: str
    event: int | None
    at: float

    @property
    def end(self):
        return self.at + WINDOW

    def covers(self, at):
        return self.at - BEFORE <= at <= self.end


def notice(forge, repo, number, head, event, attempt):
    """One line that takes the value of a release from every removal in the next minutes."""
    return f"{REMOVAL} " + json.dumps(dict(
        forge=forge, repo=repo, pr=number, head=head, event=event, attempt=attempt,
        note=f"a removal of the hold label within {WINDOW // 60} minutes of this comment releases no hold"),
        separators=(",", ":"))


def _noticed(line):
    """(attempt, label event) of a notice, or ('', None) unless it is exactly what notice writes."""
    try:
        values = json.loads(line.removeprefix(REMOVAL))
        event, attempt = values["event"], values["attempt"]
        if (type(event) is int and event > 0 and isinstance(attempt, str) and attempt
                and line == notice(*(values[key] for key in ("forge", "repo", "pr", "head")), event, attempt)):
            return attempt, event
    except (KeyError, TypeError, ValueError):
        pass
    return "", None


def since_boot():
    """Seconds on a clock that goes on while the host sleeps, which time.monotonic does not."""
    clock = getattr(time, "CLOCK_BOOTTIME", None)
    if clock is None and sys.platform == "darwin":
        clock = time.CLOCK_MONOTONIC                # there, this one counts sleep
    if clock is None:
        raise eph.Refused("this host has no clock that counts sleep")
    return time.clock_gettime(clock)


def announce(api, repo, number, head, event, *, forge="github"):
    """Write the notice for a removal that is about to happen; Refused unless it reads back.

    Returns (attempt, started), and in_time takes the second. The label history shows
    such a removal like a person's. A process that died right after it could correct
    nothing, so what it means must be on the forge before. Every attempt writes its own
    notice: the window of an older one can end before the removal arrives."""
    attempt = secrets.token_hex(8)
    # Before the write, so that the notice is never older than this clock says.
    started = since_boot()
    try:
        api(f"repos/{repo}/issues/{number}/comments",
            {"body": notice(forge, repo, number, head, event, attempt)})
    except Exception:  # A lost reply can still leave a readable comment.
        pass
    if not any((row.attempt, row.event) == (attempt, event) for row in notices(api, repo, number, forge)):
        raise eph.Refused(f"{REMOVAL} comment missing or unverified")
    return attempt, started


def in_time(started):
    """Refused when a removal that is sent now could arrive after the window of its notice."""
    spent = since_boot() - started
    if not 0 <= spent <= LATEST:
        raise eph.Refused(f"{spent:.0f} seconds passed since the removal notice, and {LATEST} are the limit")


def notices(api, repo, number, forge):
    """Every removal notice on a pull request; raises unless all its comments were read.

    A reader of the label history calls this after it. A notice is older than its
    removal, so each removal in that history then has its notice in view; comments read
    before the history could miss it. Anybody can write one, because it can only hold."""
    from .pr_preflight import pages
    count = 0
    if providers.provider_for(forge).short_page_terminal:
        # A short page ends the list there, so a list cut short looks complete. Without
        # a number the comparison below fails, which is as unread as a short list.
        count = api(f"repos/{repo}/pulls/{number}").get("comments")
    rows = pages(api, f"repos/{repo}/issues/{number}/comments")
    if len(rows) < count:
        raise eph.Refused(f"only {len(rows)} of {count} comments")
    found = []
    for row in rows:
        if not isinstance(row.get("body"), str):
            raise eph.Refused("a comment without a text")
        for line in row["body"].splitlines():
            if not line.startswith(REMOVAL):
                continue
            try:
                at = datetime.fromisoformat(row["created_at"])
                assert at.tzinfo is not None
            except (AssertionError, KeyError, TypeError, ValueError):
                raise Ambiguous("one without a usable time") from None
            # An edit keeps the time of the comment, and hides what it named before.
            attempt, event = _noticed(line) if row.get("updated_at") == row["created_at"] else ("", None)
            found.append(Notice(attempt, event, at.timestamp()))
    return found


def current(row, start):
    # Forge timestamps may truncate the label and its comment to the same second.
    return row is not None and (
        start is None or datetime.fromisoformat(row["created_at"]) >= start.replace(microsecond=0))


def write(api, repo, number, body, *, forge, start, login, permissions=None):
    from .pr_hold import labelled
    path = f"repos/{repo}/issues/{number}/comments"
    try:
        api(path, {"body": body})
    except Exception:  # A lost reply can still leave a readable comment.
        pass
    mark = body.partition(" ")[0]
    row = newest(api, path, login, forge, permissions, mark)
    if not matches(row, login, body) or not current(row, start):
        raise eph.Refused(f"{mark} comment missing or unverified")
    if not labelled(api(f"repos/{repo}/pulls/{number}")):
        raise eph.Refused("hold label no longer verified")


def prepare(values, interval):
    if interval is None:
        return {}
    now, through = interval
    try:
        body = render(values, now)
    except eph.Refused:
        return {"comment_reason": "hold-v1 comment missing, deadline expired before publication"}
    return {"comment_reason": "hold-v1 comment missing or unverified, retry pending",
            "pending": {"body": body, "since": now.isoformat(),
                        "through": through.isoformat()}}


def explain(api, repo, number, comment, *, forge):
    if "pending" not in comment:
        return comment
    rec = {"repo": repo, "forge": forge, "end_publication": {"pr": number}}
    try:
        evidence = {}
        result = retry_one(api, rec, comment["pending"], evidence=evidence)
    except Exception:
        return comment
    if result == "verified":
        return evidence
    return {"comment": result, "comment_reason": "hold-v1 comment missing, " + result}


def renew(api, repo, number, values, *, forge="github", dry_run=False):
    from .pr_hold import labelled
    from .review_hold import _own_login
    if not PR.fullmatch(f"{repo}#{number}"):
        raise eph.Refused("expected OWNER/REPO and a positive PR number")
    if not labelled(api(f"repos/{repo}/pulls/{number}")):
        raise eph.Refused("renewal requires an existing hold label")
    _, start, added, _ = label_history(api, repo, number, forge)[-1]
    if not added:
        raise eph.Refused("hold history ends with a removal")
    login = _own_login(api)
    permissions = {}
    row = newest(api, f"repos/{repo}/issues/{number}/comments", login, forge, permissions)
    now = datetime.now(timezone.utc)
    body = render(values, now)
    skip = (matches(row, login, body) and current(row, start)
            and now < datetime.fromisoformat(row["created_at"]) + DAY)
    if dry_run:
        return body + ("\nwould skip" if skip else "\nwould post")
    if not skip:
        write(api, repo, number, body, forge=forge, start=start, login=login, permissions=permissions)
    return body


def expired(rec, pending):
    now = datetime.now(timezone.utc)
    if now >= datetime.fromisoformat(pending["through"]) + DAY:
        return True
    deadline = (rec.get("hold_details") or DEFAULT)["until"] or ""
    if pending.get("body"):
        deadline = json.loads(pending["body"].removeprefix("hold-v1 "))["until"].get("time", deadline)
    return deadline.endswith("Z") and datetime.fromisoformat(deadline) <= now


def retry_one(api, rec, pending, *, evidence=None):
    """Never replay a comment onto a replacement hold, even by the same login."""
    from .pr_hold import labelled
    from .review_hold import _own_login
    if expired(rec, pending):
        return "expired"
    repo, number = rec["repo"], rec["end_publication"]["pr"]
    info = api(f"repos/{repo}/pulls/{number}")
    if not isinstance(info.get("labels"), list):
        raise eph.Refused("labels unreadable")
    if not labelled(info) or info.get("state") == "closed" or info.get("merged"):
        return "superseded"
    forge = rec.get("forge", "github")
    changes = label_history(api, repo, number, forge)
    _, at, added, event = changes[-1]
    since = datetime.fromisoformat(pending["since"]).replace(microsecond=0)
    through = datetime.fromisoformat(pending["through"])
    # Concurrent jobs may share credentials, so the actor alone cannot identify the hold.
    if (not added or not since <= at <= through
            or any(set_label and since <= when <= through for _, when, set_label, _ in changes[:-1])):
        return "superseded"
    login = _own_login(api)
    if event["user" if providers.provider_for(forge).timeline_labels else "actor"]["login"].casefold() != login.casefold():
        return "superseded"
    if datetime.now(timezone.utc) >= at + DAY:
        return "expired"
    body = pending.get("body") or render(rec.get("hold_details"), at)
    permissions = {}
    row = newest(api, f"repos/{repo}/issues/{number}/comments", login, forge, permissions)
    if current(row, at):
        if not matches(row, login, body):
            return "superseded"
    else:
        write(api, repo, number, body, forge=forge, start=at, login=login, permissions=permissions)
    if evidence is not None and type(event["id"]) is int and event["id"] > 0:
        evidence.update(event=event["id"], actor=login)
    return "verified"


def retry(root, request):
    problems = []
    for rec in eph.records(root):
        held = (rec.get("end_publication") or {}).get("hold") or {}
        pending = held.get("pending")
        if not pending or not rec.get("result"):
            continue
        name = rec["name"]
        try:
            with eph.run_lock(root, name):
                current = eph.read(root, name)
                state = current["end_publication"]["hold"]
                if state.get("pending") != pending:
                    continue
                evidence = {}
                if expired(current, pending):
                    result = "expired"
                else:
                    with request(current) as api:
                        result = retry_one(api, current, pending, evidence=evidence)
                with eph.lock(root):
                    current = eph.read(root, name)
                    state = current["end_publication"]["hold"]
                    if state.get("pending") == pending:
                        del state["pending"]
                        state["comment"] = result
                        # Without the event no approve can prove that st owns the label.
                        state.update(evidence)
                        state.pop("comment_reason", None)
                        # Older records shared this field with label and disarm failures.
                        if state.get("reason", "").startswith("hold-v1 comment"):
                            del state["reason"]
                        if result != "verified":
                            state["comment_reason"] = "hold-v1 comment missing, " + result
                        eph.write(root, current)
        except Exception as error:  # Unproved reads must never stop other job endings.
            problems.append(f"{name}: hold-v1 comment missing or unverified ({type(error).__name__})")
    return problems
