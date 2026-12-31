"""The merge hold st puts on a job's pull request from the moment it opens.

# arming: library -- called by PR creation, task publication and job endings.

Two jobs were told to "label hold" in their brief. A job has no command that
sets a label, so both pull requests opened unheld and stayed so until a person
noticed. A third changed a provisioning guard, nobody had asked for a hold at
launch, and the scheduled merge pass armed it before any review. So st decides
for itself: a hold asked for at launch, words in the work item, or a changed
file on the repository's own list (LIST). It trusts only the forge's read-back.
A held pull request opens as a draft and stays one; a person lifts both.
Nothing here removes a label.
"""
from datetime import datetime, timezone
import os
import re
import subprocess
import tempfile
from pathlib import Path

from . import ephemeral as eph
from . import publication_providers as providers

LABEL = "hold"
#: Patterns with the rules of .gitignore, one per line. A repository without
#: this file on its base branch has no path rule.
LIST = ".github/hold-paths.txt"
#: "opens with hold", and the ways people wrote it that the first pattern missed:
#: "opens as a draft with hold", "open the pull request as a draft and add the label `hold`".
_ASKED = re.compile(
    r"\bopens?\s+(?:(?:the|this|your|its|a)\s+)?(?:(?:pull\s+request|PR)\s+)?(?:as\s+(?:a\s+)?draft\s+)?"
    r"(?:with|and\s+(?:add|set))\s+(?:(?:the|a)\s+)?(?:label\s+)?[`\"']?hold\b", re.IGNORECASE)


def wanted(rec):
    return bool(rec) and rec.get("hold") is True


def launch_source(explicit, details):
    if not explicit:
        return "review-policy"
    return "decision" if (details or {}).get("kind") == "decision" else "manual"


def policy(explicit, details, because):
    """Record independent vetoes. Ordinary review belongs to the merge gate.

    A review-labelled explanation is never proof of controller ownership.
    Even an unreadable path list must survive a simultaneous launch hold.
    """
    sources = []
    if explicit:
        sources.append(launch_source(explicit, details))
    if because:
        sources.append("protected")
    return {"sources": sources, "review_only": not sources,
            **({"because": because} if because else {})}


def explanation(details, because):
    from .hold_comment import DEFAULT
    if details and details != DEFAULT:
        return details
    if because:
        return dict(DEFAULT, kind="security", reason="protected path policy requires manual clearance")
    return dict(DEFAULT, reason="requires manual clearance after review")


def asks(text):
    """The words in this text that ask for a held pull request, as a match or None."""
    return _ASKED.search(text)


def asked(*texts):
    """Whether a work item or a brief says that its pull request opens with hold."""
    return any(isinstance(text, str) and asks(text) for text in texts)


def _matching(patterns, files):
    """The files that the patterns match, by git's own matcher.

    In an empty repository of its own: in the job's checkout, a `!` line in a
    .gitignore the job can edit would take a file off the list."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    with tempfile.TemporaryDirectory(prefix="st-hold-") as home:
        def git(*args, **kw):
            return subprocess.run(["git", "-C", home, "-c",
                                   f"core.excludesFile={os.devnull}", *args],
                                  capture_output=True, text=True, timeout=30, env=env, **kw)
        git("init", "-q", "--template=").check_returncode()
        info = Path(home, ".git", "info")
        info.mkdir(exist_ok=True)
        (info / "exclude").write_text(patterns)
        # `./` keeps a file named `:(top)x` a file name; git reads that as an option.
        done = git("check-ignore", "--no-index", "-z", "--stdin",
                   input="".join(f"./{name}\0" for name in files))
    if done.returncode not in (0, 1):       # 1 is git's "none of them"
        raise eph.Refused(f"git check-ignore exited {done.returncode}: {done.stderr.strip()[:120]}")
    return [name.removeprefix("./") for name in done.stdout.split("\0") if name]


def listed(read, base, files):
    """The changed files on the base commit's list. `read` runs git in the checkout.

    The list comes from the base commit, so a change cannot take itself off it.
    Raises when the list is there but cannot be used."""
    if not read("ls-tree", "--full-tree", "-z", "--name-only", base, "--", LIST).strip("\0\n"):
        return []
    patterns = read("show", f"{base}:{LIST}")
    if not any(line.strip() and not line.startswith("#") for line in patterns.splitlines()):
        raise eph.Refused("it has no pattern")
    return _matching(patterns, files)


def path_reason(read, base, files):
    """Why these changed files need a hold, or "". A list that cannot be used holds everything."""
    try:
        hits = listed(read, base, files)
    except Exception as error:  # noqa: BLE001 - an unread list must not read as "no match"
        return f"{LIST} could not be used ({_why(error)})"
    if not hits:
        return ""
    more = f" and {len(hits) - 1} more" if len(hits) > 1 else ""
    return f"it changes {hits[0]}{more}, listed in {LIST}"


def branch_reason(read, base_ref, head):
    """path_reason for a pull request that is already open, from a fresh base."""
    try:
        read("fetch", "--no-tags", "origin", f"refs/heads/{base_ref}")
        base = read("rev-parse", "FETCH_HEAD^{commit}")
        names = read("diff", "--no-renames", "--name-only", "-z", f"{base}...{head}")
    except Exception as error:  # noqa: BLE001 - unread paths are not "no match"
        return f"its changed paths could not be read ({_why(error)})"
    return path_reason(read, base, [name for name in names.split("\0") if name])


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
    """Return the label application interval, or None for an existing label."""
    path = f"repos/{repo}/pulls/{number}"
    info = api(path)
    if labelled(info):
        return None
    if not isinstance(info.get("labels"), list) or not all(
            isinstance(row, dict) and isinstance(row.get("name"), str) for row in info["labels"]):
        raise eph.Refused("current labels unreadable")
    now = datetime.now(timezone.utc)
    failed = ""
    try:
        api(f"repos/{repo}/issues/{number}/labels", {"labels": [_label_value(api, repo, forge)]})
    except Exception as error:  # noqa: BLE001 - a lost reply may have committed; the read decides
        failed = _why(error)
    if not labelled(api(path)):
        raise eph.Refused(f"{LABEL} label read-back failed"
                          + (f" after the label call failed ({failed})" if failed else ""))
    return now, datetime.now(timezone.utc)


def _state(api, repo, number, *, forge="github"):
    """(label shown, draft flag or None) from one fresh read."""
    try:
        info = api(f"repos/{repo}/pulls/{number}")
        draft = forgejo_draft(info) if providers.provider_for(forge).title_drafts else info.get("draft")
        return labelled(info), draft if type(draft) is bool else None
    except Exception:  # noqa: BLE001 - an unread state is UNKNOWN, never a pass
        return False, None


def settle_new(api, repo, number, *, forge, because="", details=None):
    """Label a pull request that st just opened as a draft, and leave it a draft.

    Never raises: the pull request exists, so its caller must keep the number
    and report this outcome."""
    why = ""
    comment = {}
    try:
        from .hold_comment import explain, prepare
        interval = ensure(api, repo, number, forge=forge)
        comment = explain(api, repo, number, prepare(details, interval), forge=forge)
    except Exception as error:  # noqa: BLE001 - reported, and the draft stays
        why = _why(error)
    held, is_draft = _state(api, repo, number, forge=forge)
    if not why and not held:
        why = "the label is not on the final read-back"
    if not why and is_draft is not True:
        why = "the draft state is not on the final read-back"
    return {"set": held, "draft": is_draft, **comment, **({"because": because} if because else {}),
            **({"reason": why} if why else {})}


def hold_existing(api, repo, number, *, forge="github", details=None, **disarm_options):
    """Label an existing pull request and withdraw any merge already armed.

    An armed merge does not look at labels again, so the label alone does not
    stop it. Never raises; for endings that publish nothing."""
    from .hold_comment import explain, prepare
    try:
        interval = ensure(api, repo, number, forge=forge)
    except Exception as error:
        return {"set": _state(api, repo, number)[0], "reason": _why(error)}
    held = {}
    comment = prepare(explanation(details, ""), interval)
    if providers.provider_for(forge).queue:
        try:
            from .pr_auto_merge import disarm
            head = (api(f"repos/{repo}/pulls/{number}").get("head") or {}).get("sha")
            state, _ = disarm(repo, number, head, gh=api, reason="merge hold", **disarm_options)
            if state != "unarmed":
                held["disarm"] = f"auto-merge is {state}, not withdrawn"
        except Exception as error:
            held["disarm"] = "auto-merge withdrawal unverified: " + _why(error)
    held.update(explain(api, repo, number, comment, forge=forge))
    held["set"], _ = _state(api, repo, number)
    if not held["set"]:
        held["reason"] = "the label is not on the final read-back"
    return held


def line(held):
    """One plain clause for the job's result; "" when no hold was asked for."""
    if not held:
        return ""
    problems = [held[key] for key in ("reason", "disarm", "comment_reason") if held.get(key)]
    why = f" ({'; '.join(problems)})" if problems else ""
    because = f"; held because {held['because']}" if held.get("because") else ""
    if held.get("controller") == "queued" and held.get("draft") is True:
        return "hold queued for the controller, PR stays a draft" + because
    if held.get("set"):
        text = f"{LABEL} label set and read back" + (f"; INCOMPLETE{why}" if why else "")
        if held.get("draft"):
            text += "; the PR is a draft until a person lifts the hold and marks it ready"
        return text + because
    left = {True: "the PR stays a draft", False: "the PR is OPEN AND NOT HELD"}.get(
        held.get("draft"), "treat the PR as NOT HELD")
    return f"{LABEL.upper()} LABEL NOT PROVEN{why}; {left}; set the label by hand" + because


def forgejo_draft(info):
    """Some Forgejo versions signal drafts only in the title."""
    from .task_checkpoint import _still_draft
    draft = info.get("draft")
    if type(draft) is bool:
        return draft
    if draft is None and _still_draft(info, "forgejo"):
        return True
    return None


def _controller_labels(api, repo, number, labels):
    """Each write adds a single repository label. A lost reply may have committed."""
    from .pr_preflight import pages
    inventory = pages(api, f"repos/{repo}/labels")
    path = f"repos/{repo}/issues/{number}/labels"
    resolved = {}
    problem = ""
    for name in labels:
        ids = [row.get("id") for row in inventory if row.get("name") == name]
        if len(ids) != 1 or type(ids[0]) is not int or ids[0] <= 0:
            problem = f"repository label {name!r} missing or ambiguous"
            if name == LABEL:
                return problem
            break
        resolved[name] = ids[0]

    required = {}
    for name, label_id in resolved.items():
        required[name] = label_id
        failure = ""
        try:
            api(path, {"labels": [label_id]}, method="POST")
        except Exception as error:
            failure = type(error).__name__
        seen = {row["name"]: row["id"] for row in api(path) if type(row.get("id")) is int}
        if any(seen.get(label) != value for label, value in required.items()):
            return f"{name} label read-back failed" + (f" after {failure}" if failure else "")
    return problem


def _apply_queued(rec, reader, sender, repositories):
    from .task_publication import pr_binding
    end = rec["end_publication"]
    repo, number = rec["repo"], end["pr"]
    receipt = rec["publication"]
    binding = dict(repo=repo, pr=number, branch=f"wt/{rec['name']}", head=end["head"])
    provider = providers.lookup(rec.get("forge"))
    if (rec.get("job") != "task" or not provider or not provider.controller_hold
            or not eph._REPO.fullmatch(repo) or type(number) is not int or number <= 0
            or end.get("state") != "published" or end.get("final") is not True
            or rec.get("publication_binding") != binding or rec.get("pr") != number
            or receipt.get("verified") is not True or type(receipt.get("pr")) is not int
            or any(receipt.get(key) != value for key, value in binding.items())):
        return "hold target unverified"
    if repo not in repositories:
        return "repository not configured for controller holds"
    info = reader(rec)(f"repos/{repo}/pulls/{number}")
    if forgejo_draft(info) is not True or pr_binding(repo, number, info, forge="forgejo") != binding:
        return "draft or head changed"
    return _controller_labels(sender(rec), repo, number, repositories[repo])


def settle_queued(root, name, reader, sender, repositories):
    """Claim before POST. A stopped controller may have sent it, so never replay it."""
    with eph.run_lock(root, name):
        with eph.lock(root):
            rec = eph.read(root, name)
            held = rec["end_publication"]["hold"]
            state = held.get("controller")
            if state == "settled" and held.get("notice_pending"):
                return rec
            if state not in ("queued", "posting") or not rec.get("result"):
                return
            held["controller"] = "posting"
            eph.write(root, rec)
        reason = "controller hold acknowledgement UNKNOWN"
        if state == "queued":
            try:
                reason = _apply_queued(rec, reader, sender, repositories)
            except Exception as error:  # Never copy credential or transport diagnostics to a job.
                reason = f"controller hold unverified ({type(error).__name__})"
        with eph.lock(root):
            current = eph.read(root, name)
            outcome = {"controller": "settled", "set": not reason}
            if reason:
                outcome["reason"] = "hold missing: " + reason
                outcome["notice_pending"] = True
            for field in ("end_publication", "publication"):
                current[field]["hold"].update(outcome)
            eph.write(root, current)
        return current
