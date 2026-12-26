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
        values = inherited or DEFAULT
    if values == DEFAULT:
        return DEFAULT.copy()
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
        if names.intersection(re.findall(r"[\w.-]+", reason.casefold().rstrip("."))):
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
