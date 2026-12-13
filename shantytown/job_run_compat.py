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
#: The per-PR lifecycle (shantytown.code_change). Same content as the published
#: registry definition, so a compatibility-mode run folds on the same edges.
CODE_CHANGE = {
    "name": "st-code-change-v1",
    "version": "1",
    "initial": "authored",
    "terminal": ["verified", "rejected"],
    "parameters": {"change": "https://w3id.org/intigraph/quechua/ns#PullRequest", "repo": "https://w3id.org/intigraph/quechua/ns#GitRepo", "item": "https://w3id.org/intigraph/quechua/ns#WorkItem"},
    "policy_query": {"name": "repo_review_mode", "params": {"repo": "run.repo"}, "unknown": "refuse"},
    "transitions": [
        {"step": "open-pr", "from": "authored", "to": "pr-open"},
        {"step": "ci-passed", "from": "pr-open", "to": "ci-green"},
        {"step": "classify-risk", "from": "ci-green", "to": "risk-classified"},
        {"step": "require-review", "from": "risk-classified", "to": "review-required"},
        {"step": "no-review", "from": "risk-classified", "to": "no-review"},
        {"step": "review", "from": "review-required", "to": "reviewed"},
        {"step": "approve", "from": "reviewed", "to": "enqueued"},
        {"step": "modify", "from": "reviewed", "to": "ci-green"},
        {"step": "reject", "from": "reviewed", "to": "rejected"},
        {"step": "enqueue", "from": "no-review", "to": "enqueued"},
        {"step": "merge", "from": "enqueued", "to": "merged"},
        {"step": "deploy", "from": "merged", "to": "deployed"},
        {"step": "verify", "from": "deployed", "to": "verified"},
    ],
}
DEFINITIONS = {d["name"]: d for d in (TASK, REVIEW, CODE_CHANGE)}
