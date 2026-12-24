"""Revalidate the dependency and activity before admitting a chase task."""
from datetime import datetime, timedelta, timezone
from . import operator_policy

SOURCE = "chaski:stale-blocker"
EXCLUDED = {"hold", "held", "blocked", "parked", "decision", "external",
            "desk", "desk-card", "decision-needed", "gate", "human"}


def _stamp(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("missing timezone")
    return stamp


def _detail(adapter, item):
    row = adapter.show(item).exact()
    # JSON booleans compare equal to counts of zero or one in Python.
    if (row["id"] != item or row.get("unreadable_deps") or not isinstance(row["dependencies"], list)
            or type(row["dependency_count"]) is not int
            or len(row["dependencies"]) != row["dependency_count"]):
        raise ValueError("incomplete dependency read")
    return row


def _held(label):
    """Whole configured operator labels first: a prefix rule alone misses
    decision-<name> and blocked:needs-<name>."""
    value = operator_policy.normalize_label(label)
    policy = operator_policy.current()
    human = policy.ask_labels | policy.blocked_labels | policy.needs_decision_labels
    return value in human or value.split(":")[0] in EXCLUDED


def check(adapter, event, ready, now=None):
    """Return the drain's (disposition, reason), or None to continue."""
    now = now or datetime.now(timezone.utc)
    try:
        parent = _detail(adapter, event["dependent"])
        item = event["item"]
        if parent["status"] not in ("open", "blocked") or not any(
                d["dependency_type"] == "blocks" and d["id"] == item and d["status"] == "open"
                for d in parent["dependencies"]):
            return "superseded", "blocking edge no longer open"
        row = _detail(adapter, item)
        if (row["revision"] != event["revision"] or row["status"] != "open"
                or row["issue_type"] not in {"task", "bug", "feature", "chore"}
                or row["defer_until"] or row["lane"] in ("later", "icebox")
                or row["title"].strip().lower().startswith(operator_policy.current().ask_title_prefixes)
                or any(_held(v) for v in row["labels"])
                or any(d["dependency_type"] == "blocks" and d["status"] != "closed" for d in row["dependencies"])):
            return "superseded", "blocker no longer eligible"
        if row["assignee"] != ready["assignee"] or set(row["labels"]) != set(ready["labels"]):
            return "pending", "ownership or labels changed during read"
        for field, key in (("gates", "gates"), ("external_blockers", "blockers")):
            if row[field]["status"] != "exact":
                return "pending", "gate state UNKNOWN"
            if row[field][key] != []:
                return "superseded", "external or decision gate"
        comments = adapter.ruling_comments(item)
        if type(row["comments_total"]) is not int or len(comments) != row["comments_total"]:
            return "pending", "comment inventory changed during read"
        last = max([_stamp(row["updated_at"])] + [_stamp(c["created_at"]) for c in comments])
        if now - last <= timedelta(hours=24):
            return "superseded", "blocker active within 24 hours"
    except Exception as exc:  # A failed tracker read must never create work.
        return "pending", f"blocker state UNKNOWN ({type(exc).__name__})"
    return None
