"""Public explanations for task pull request holds.

# arming: library -- called by spawn and pull request publication.
"""
from datetime import datetime, timedelta, timezone
import json
import re

from . import ephemeral as eph, publication_text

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


def newest(api, path):
    from .pr_preflight import pages
    candidates = []
    for row in pages(api, path):
        body = row["body"]
        if body.startswith("hold-v1"):
            candidates.append((datetime.fromisoformat(row["created_at"]), row["id"], row))
    return max(candidates, key=lambda entry: entry[:2])[2] if candidates else None


def matches(row, login, body):
    return (row is not None and row["user"]["login"].casefold() == login.casefold()
            and row["body"].splitlines()[0] == body)


def write(api, repo, number, body, *, fresh=None, retry=None):
    from .review_hold import _own_login
    from .pr_hold import labelled
    path = f"repos/{repo}/issues/{number}/comments"
    login = _own_login(api)
    # A newly applied label starts a new interval. An identical comment
    # from an earlier interval cannot explain it.
    if not fresh:
        row = newest(api, path)
        if matches(row, login, body) and (not retry or datetime.fromisoformat(row["created_at"]) >= retry):
            return
        if retry and row and datetime.fromisoformat(row["created_at"]) >= retry:
            raise eph.Refused("a newer hold comment needs inspection")
    try:
        api(path, {"body": body})
    except Exception:  # A lost reply can still leave a readable comment.
        pass
    row = newest(api, path)
    if not matches(row, login, body) or (fresh and datetime.fromisoformat(row["created_at"]) < fresh.replace(microsecond=0)):
        raise eph.Refused("hold-v1 comment missing or unverified")
    if not labelled(api(f"repos/{repo}/pulls/{number}")):
        raise eph.Refused("hold label no longer verified")


def explain(api, repo, number, values, now):
    try:
        body = render(values, now)
    except eph.Refused:
        return {"reason": "hold-v1 comment missing, deadline expired before publication"}
    through = datetime.now(timezone.utc)
    try:
        write(api, repo, number, body, fresh=now)
    except Exception:
        return {"reason": "hold-v1 comment missing or unverified, retry pending",
                "pending": {"body": body, "since": now.isoformat(),
                            "through": through.isoformat()}}
    return {}


def renew(api, repo, number, values, *, dry_run=False):
    from .pr_hold import labelled
    if not PR.fullmatch(f"{repo}#{number}"):
        raise eph.Refused("expected OWNER/REPO and a positive PR number")
    if not labelled(api(f"repos/{repo}/pulls/{number}")):
        raise eph.Refused("renewal requires an existing hold label")
    body = render(values, datetime.now(timezone.utc))
    if not dry_run:
        write(api, repo, number, body)
    return body


def retry_one(api, rec, pending):
    """Never replay a comment onto a replacement hold, even by the same login."""
    from .pr_hold import labelled
    from .pr_preflight import pages
    from .review_hold import _own_login
    repo, number = rec["repo"], rec["end_publication"]["pr"]
    info = api(f"repos/{repo}/pulls/{number}")
    if not isinstance(info.get("labels"), list):
        raise eph.Refused("labels unreadable")
    if not labelled(info) or info.get("state") == "closed":
        return "superseded"
    forgejo = rec.get("forge") == "forgejo"
    endpoint = "timeline" if forgejo else "events"
    events = pages(api, f"repos/{repo}/issues/{number}/{endpoint}")
    changes = [row for row in events if (row.get("label") or {}).get("name", "").casefold() == "hold"
               and (row.get("type") == "label" if forgejo else row.get("event") == "labeled")]
    if not changes:
        raise eph.Refused("hold event unreadable")
    event = max(changes, key=lambda row: row["id"])
    at = datetime.fromisoformat(event["created_at"])
    actor = event["user" if forgejo else "actor"]["login"]
    if (actor.casefold() != _own_login(api).casefold()
            or at < datetime.fromisoformat(pending["since"]).replace(microsecond=0)
            or at > datetime.fromisoformat(pending["through"])):
        return "superseded"
    now = datetime.now(timezone.utc)
    values = rec.get("hold_details") or DEFAULT
    deadline = values["until"] or ""
    if now >= at + DAY or (deadline.endswith("Z") and datetime.fromisoformat(deadline) <= now):
        return "expired"
    body = pending.get("body") or render(values, at)
    write(api, repo, number, body, retry=at)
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
                with request(current) as api:
                    result = retry_one(api, current, pending)
                with eph.lock(root):
                    current = eph.read(root, name)
                    state = current["end_publication"]["hold"]
                    if state.get("pending") == pending:
                        del state["pending"]
                        state["comment"] = result
                        state.pop("reason", None)
                        if result != "verified":
                            state["reason"] = "hold-v1 comment missing, " + result
                        eph.write(root, current)
        except Exception as error:  # Unproved reads must never stop other job endings.
            problems.append(f"{name}: hold-v1 comment missing or unverified ({type(error).__name__})")
    return problems
