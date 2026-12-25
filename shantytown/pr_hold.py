"""The merge hold st puts on the pull request of a job launched with --hold.

# arming: library -- called by PR creation, task publication and job endings.

Two jobs were told to "label hold" in their brief. A job has no command that
sets a label, so both pull requests opened unheld and stayed so until a person
noticed. st sets the label itself, and trusts only the forge's own read-back:
a new pull request opens as a draft and becomes ready only when the label shows.
Nothing here removes a label.
"""
from . import ephemeral as eph
from . import publication_providers as providers

LABEL = "hold"


def wanted(rec):
    return bool(rec) and rec.get("hold") is True


def refusal(job, *, no_pr=False, read_only=False, unattended=False):
    """Why --hold cannot be kept for this launch, or ""."""
    if job != "task":
        return "--hold applies only to --job task"
    if no_pr:
        return "--hold conflicts with --no-pr; that job opens no pull request to hold"
    if read_only:
        return "--hold conflicts with a read-only job; it opens no pull request to hold"
    if unattended:
        return ("--hold is not supported for a protected job: its publication does not "
                "go through st, so the label cannot be guaranteed")
    return ""


def labelled(info):
    """Whether this forge read shows the label. An absent label list proves nothing."""
    labels = info.get("labels") if isinstance(info, dict) else None
    return isinstance(labels, list) and any(
        isinstance(row, dict) and isinstance(row.get("name"), str)
        and row["name"].casefold() == LABEL for row in labels)


def _label_value(api, repo, forge):
    if not providers.provider_for(forge).numeric_labels:
        return LABEL
    # Forgejo adds a label by id, so the repository must already define it.
    from .pr_preflight import pages
    for row in pages(api, f"repos/{repo}/labels"):
        if row.get("name") == LABEL and type(row.get("id")) is int:
            return row["id"]
    raise eph.Refused(f"the repository has no {LABEL!r} label")


def _why(error):
    return f"{type(error).__name__}: {' '.join(str(error).split())}"[:200]


def ensure(api, repo, number, *, forge="github"):
    """Add the label if it is missing; refuse unless a fresh read shows it."""
    path = f"repos/{repo}/pulls/{number}"
    if labelled(api(path)):
        return
    failed = ""
    try:
        api(f"repos/{repo}/issues/{number}/labels", {"labels": [_label_value(api, repo, forge)]})
    except Exception as error:  # noqa: BLE001 - a lost reply may have committed; the read decides
        failed = _why(error)
    if not labelled(api(path)):
        raise eph.Refused(f"{LABEL} label read-back failed"
                          + (f" after the label call failed ({failed})" if failed else ""))


def _ready(api, patch_api, repo, number, title, forge):
    path = f"repos/{repo}/pulls/{number}"
    if providers.provider_for(forge).title_drafts:
        patch_api(path, {"title": title})  # the WIP: prefix is the draft flag there
    else:
        node = api(path).get("node_id")
        if not isinstance(node, str) or not node:
            raise eph.Refused("PR node identity missing")
        api("graphql", {"query": "mutation($id:ID!){markPullRequestReadyForReview("
                                 "input:{pullRequestId:$id}){pullRequest{id isDraft}}}",
                        "variables": {"id": node}})


def _state(api, repo, number):
    """(label shown, draft flag or None) from one fresh read."""
    try:
        info = api(f"repos/{repo}/pulls/{number}")
        draft = info.get("draft")
        return labelled(info), draft if type(draft) is bool else None
    except Exception:  # noqa: BLE001 - an unread state is UNKNOWN, never a pass
        return False, None


def settle_new(api, patch_api, repo, number, *, title, forge, draft):
    """Label a pull request that st just opened as a draft, then mark it ready.

    Never raises: the pull request exists, so its caller must keep the number
    and report this outcome. `draft` keeps a requested draft a draft."""
    why = ""
    try:
        ensure(api, repo, number, forge=forge)
        if not draft:
            _ready(api, patch_api, repo, number, title, forge)
    except Exception as error:  # noqa: BLE001 - reported, and the draft stays
        why = _why(error)
    held, is_draft = _state(api, repo, number)
    if not why and not held:
        why = "the label is not on the final read-back"
    if not why and is_draft is not draft:
        why = "the draft state is not the requested one on the final read-back"
    return {"set": held, "draft": is_draft, **({"reason": why} if why else {})}


def hold_existing(api, repo, number, *, forge="github", **disarm_options):
    """Label an existing pull request and withdraw any merge already armed.

    An armed merge does not look at labels again, so the label alone does not
    stop it. Never raises; for endings that publish nothing."""
    try:
        ensure(api, repo, number, forge=forge)
        if providers.provider_for(forge).queue:
            from .pr_auto_merge import disarm
            head = (api(f"repos/{repo}/pulls/{number}").get("head") or {}).get("sha")
            state, _ = disarm(repo, number, head, gh=api, reason="merge hold", **disarm_options)
            if state != "unarmed":
                return {"set": True, "reason": f"auto-merge is {state}, not withdrawn"}
    except Exception as error:  # noqa: BLE001 - an ending must still record its result
        return {"set": _state(api, repo, number)[0], "reason": _why(error)}
    return {"set": True}


def line(held):
    """One plain clause for the job's result; "" when no hold was asked for."""
    if not held:
        return ""
    why = f" ({held['reason']})" if held.get("reason") else ""
    if held.get("set"):
        if held.get("draft") and why:
            return f"{LABEL} label set; the PR stays a draft{why}"
        return f"{LABEL} label set and read back" + (f"; INCOMPLETE{why}" if why else "")
    left = {True: "the PR stays a draft", False: "the PR is OPEN AND NOT HELD"}.get(
        held.get("draft"), "treat the PR as NOT HELD")
    return f"{LABEL.upper()} LABEL NOT PROVEN{why}; {left}; set the label by hand"
