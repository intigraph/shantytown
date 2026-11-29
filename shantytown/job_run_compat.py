"""Frozen pre-cutover job definitions; explicit compatibility mode only.

Never used as fallback after a Quipu read failure. Remove only in a separately
admitted production cutover; this phase ships source without activating it.
"""

TASK = {
    "name": "st-ephemeral-task-v1",
    "initial": "spawned",
    "terminal": ["reported", "failed"],
    "transitions": [
        {"step": "claim", "from": "spawned", "to": "claimed"},
        {"step": "work", "from": "claimed", "to": "worked"},
        {"step": "open-pr", "from": "worked", "to": "pr-open"},
        {"step": "report", "from": "claimed", "to": "reported"},
        {"step": "report", "from": "worked", "to": "reported"},
        {"step": "report", "from": "pr-open", "to": "reported"},
        {"step": "fail", "from": "spawned", "to": "failed"},
        {"step": "fail", "from": "claimed", "to": "failed"},
        {"step": "fail", "from": "worked", "to": "failed"},
        {"step": "fail", "from": "pr-open", "to": "failed"},
    ],
}
REVIEW = {
    "name": "st-ephemeral-review-v1",
    "initial": "spawned",
    "terminal": ["enqueued", "reported", "changes-requested", "rejected", "failed"],
    "transitions": [
        {"step": "claim", "from": "spawned", "to": "claimed"},
        {"step": "approve", "from": "claimed", "to": "approved"},
        {"step": "request-changes", "from": "claimed", "to": "changes-requested"},
        {"step": "reject", "from": "claimed", "to": "rejected"},
        {"step": "enqueue", "from": "approved", "to": "enqueued"},
        # Approved but not enqueued by this job (no merge queue on the repo):
        # the run still ends, and says it ended short of the queue.
        {"step": "report", "from": "approved", "to": "reported"},
        {"step": "fail", "from": "spawned", "to": "failed"},
        {"step": "fail", "from": "claimed", "to": "failed"},
        {"step": "fail", "from": "approved", "to": "failed"},
    ],
}
DEFINITIONS = {d["name"]: d for d in (TASK, REVIEW)}
