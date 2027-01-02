"""Public explanations for task pull request holds.

# arming: library -- called by spawn and pull request publication.
"""
from datetime import datetime, timedelta, timezone
import json
import re
from urllib.parse import quote

from . import ephemeral as eph, publication_providers as providers, publication_text

DEFAULT = dict(kind="review", reason="waits for an independent review", until=None)
KINDS = {"order", "window", "review", "security", "permissions", "credentials", "workflow", "decision"}
PR = re.compile(r"[A-Za-z0-9_-]+/[A-Za-z0-9_-][A-Za-z0-9_.-]*#[1-9][0-9]*")
DAY = timedelta(days=1)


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


def newest(api, path, login, forge, permissions=None):
    from .pr_preflight import pages
    candidates = []
    if permissions is None:
        permissions = {}
    for row in pages(api, path):
        if not row["body"].startswith("hold-v1"):
            continue
        if not _trusted(api, path, row, login, forge, permissions):
            continue
        candidates.append((datetime.fromisoformat(row["created_at"]), row["id"], row))
    return max(candidates, key=lambda entry: entry[:2])[2] if candidates else None


def matches(row, login, body):
    return (row is not None and row["user"]["login"].casefold() == login.casefold()
            and row["body"].splitlines()[0] == body)


def label_history(api, repo, number, forge):
    from .pr_preflight import pages
    endpoint = "timeline" if providers.provider_for(forge).timeline_labels else "events"
    changes = []
    for row in pages(api, f"repos/{repo}/issues/{number}/{endpoint}"):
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


def current(row, start):
    # Forge timestamps may truncate the label and its comment to the same second.
    return row is not None and datetime.fromisoformat(row["created_at"]) >= start.replace(microsecond=0)


def write(api, repo, number, body, *, forge, start, login, permissions=None, job=None):
    from .pr_hold import labelled
    path = f"repos/{repo}/issues/{number}/comments"
    from . import github_publication
    approved = github_publication.comment(api, repo, number, body, forge=forge, job=job)
    try:
        api(path, {"body": approved})
    except Exception:  # A lost reply can still leave a readable comment.
        pass
    row = newest(api, path, login, forge, permissions)
    if not matches(row, login, body) or not current(row, start):
        raise eph.Refused("hold-v1 comment missing or unverified")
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


def explain(api, repo, number, comment, *, forge, job=None):
    if "pending" not in comment:
        return comment
    rec = {"repo": repo, "forge": forge, "end_publication": {"pr": number}}
    try:
        evidence = {}
        result = retry_one(api, rec, comment["pending"], evidence=evidence, job=job)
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


def retry_one(api, rec, pending, job=None, *, evidence=None):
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
        write(api, repo, number, body, forge=forge, start=at, login=login, permissions=permissions, job=job)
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
                        result = retry_one(api, current, pending, (root, current), evidence=evidence)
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
