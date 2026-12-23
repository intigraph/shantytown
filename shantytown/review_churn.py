"""Read-only PR diagnostics and one durable lead notice per forge and PR."""
from . import publication_providers as providers
from datetime import UTC, datetime
import json
import os
import re

from . import ephemeral as eph, pr_events as pe, pr_triage
from .inbox import MessageTooLong, OperationClaimRefused

TASK = ("Diagnose the repeated reviews or comments and coordinate correction. "
        "Respect holds and vetoes. Do not request another review or merge.")
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}")
VERDICT = re.compile(r"\s*(APPROVE|REQUEST[ _-]CHANGES)\s+at\s+head\s+([0-9a-f]{40})\b", re.I)
GITHUB_ASSOCIATIONS = {
    "OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR", "FIRST_TIMER",
    "FIRST_TIME_CONTRIBUTOR", "MANNEQUIN", "NONE",
}
REVIEW_STATES = {
    "github": {"APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED", "PENDING"},
    "forgejo": {"APPROVED", "REQUEST_CHANGES", "COMMENT", "PENDING", "REQUEST_REVIEW"},
}
FIELDS = set("event_id repo pr head job item reason observed_at lane lead change_rounds "
             "trusted_comments held changes_requested task".split())


def unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate review-churn field")
    return obj


def parse(ev):
    if set(ev) != FIELDS | ({"forge"} if providers.for_record(ev).namespaced_events else set()):
        raise ValueError("unexpected or missing review-churn fields")
    repo, pr = ev["repo"], ev["pr"]
    if (ev["job"] != "lead" or ev["reason"] != "review-churn" or ev["task"] != TASK
            or not isinstance(repo, str) or not pe._REPO.fullmatch(repo)
            or any(part in {".", ".."} for part in repo.split("/"))
            or type(pr) is not int or pr < 1
            or any(not isinstance(ev[k], str) or not pattern.fullmatch(ev[k])
                   for k, pattern in (("head", pe._SHA), ("lane", NAME), ("lead", NAME),
                                      ("observed_at", re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"))))
            or ev["item"] is not None and (not isinstance(ev["item"], str) or not pe._ITEM.fullmatch(ev["item"]))
            or any(type(ev[k]) is not bool for k in ("held", "changes_requested"))
            or any(type(ev[k]) is not int or ev[k] < 0 for k in ("change_rounds", "trusted_comments"))
            or ev["change_rounds"] < 3 and ev["trusted_comments"] < 6):
        raise ValueError("invalid review-churn event")
    datetime.fromisoformat(ev["observed_at"])
    identity = f"forgejo:{repo}" if "forge" in ev else repo
    if ev["event_id"] != pe.event_id(identity, pr, "", "lead"):
        raise ValueError("wrong review-churn event_id")
    return ev


def ownership(ev, config, registry):
    cfg = config[ev.get("forge", "github")]
    lane = cfg["repo_lanes"][ev["repo"]]
    lead = cfg["lane_leads"][lane]
    if (lane, lead) != (ev["lane"], ev["lead"]) or eph.is_ephemeral_name(lead):
        raise ValueError("ownership mismatch")
    card = registry.get(lead)
    if card.name != lead or card.role not in eph.JOB_MANAGERS:
        raise ValueError("lead unproved")
    policy = {}
    for key, default in (("trusted_logins", []), ("verdict_logins", []), ("churn_bot_logins", []),
                         ("trusted_associations", ["OWNER", "MEMBER", "COLLABORATOR"]),
                         ("hold_labels", []), ("skip_authors", []),
                         ("skip_branch_prefixes", ["release-please--"])):
        values = cfg.get(key, default)
        if not isinstance(values, list) or any(not isinstance(v, str) or not v for v in values):
            raise ValueError("invalid review-churn configuration")
        policy[key] = set(values)
    return lead, policy


def history(api, path, forge):
    seen = {}
    for page in range(1, 12):
        # Forgejo issue comments ignore pagination and return the whole thread.
        whole = providers.provider_for(forge).whole_comments and path.endswith("/comments")
        limit = providers.provider_for(forge).page_size
        rows = api(path if whole else f"{path}?per_page={limit}&page={page}")
        if not isinstance(rows, list):
            raise ValueError("unreadable history")
        for row in rows:
            key = row["id"]
            if type(key) is not int or key <= 0 or seen.setdefault(key, row) != row:
                raise ValueError("ambiguous history")
        # A Forgejo installation may cap pages below the requested size.
        if whole or not rows or (providers.provider_for(forge).short_page_terminal and len(rows) < limit):
            return seen.values()
    raise ValueError("incomplete history")


def verdict_time(stamp):
    # fromisoformat alone silently truncates sub-microsecond edits.
    if not isinstance(stamp, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
            r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", stamp):
        raise ValueError("verdict time unproved")
    try:
        return datetime.fromisoformat(stamp).astimezone(UTC)
    except OverflowError as exc:
        raise ValueError("verdict time out of range") from exc


def notice(ev, cfg, api):
    forge = ev.get("forge", "github")
    repo, number = ev["repo"], ev["pr"]
    path = f"repos/{repo}/pulls/{number}"
    info = api(path)
    if type(info["number"]) is not int or info["number"] != number or info["base"]["repo"]["full_name"] != repo:
        raise ValueError("PR identity mismatch")
    if info["state"] == "closed" or info["merged"] is True or info.get("draft") is True:
        return None
    if (info["state"] != "open" or info["merged"] is not False
            or info.get("draft", False if providers.provider_for(forge).title_drafts else None) is not False
            or info["head"]["repo"]["full_name"] != repo or not pe._SHA.fullmatch(info["head"]["sha"])
            or not isinstance(info["labels"], list)):
        raise ValueError("PR state unproved")
    head = info["head"]["sha"]
    labels = {label["name"] for label in info["labels"]}
    if any(not isinstance(name, str) or not name.strip() for name in labels):
        raise ValueError("labels unproved")
    held = bool(labels & (cfg["hold_labels"] | {"hold", "do-not-merge"}))

    def trusted(row):
        login = row["user"]["login"]
        if not isinstance(login, str) or not login or login != login.strip():
            raise ValueError("missing author")
        if login in cfg["trusted_logins"] or login in cfg["verdict_logins"]:
            return True
        if not providers.provider_for(forge).associations or not cfg["trusted_associations"]:
            return False
        association = row.get("author_association")
        if not isinstance(association, str) or association not in GITHUB_ASSOCIATIONS:
            raise ValueError("author association unknown")
        return association in cfg["trusted_associations"]

    branch = info["head"].get("ref")
    if not isinstance(branch, str) or not branch or branch != branch.strip():
        raise ValueError("branch unproved")
    author = info["user"]["login"]
    if (not trusted(info) or author in cfg["skip_authors"] or author.endswith("[bot]")
            or info["user"].get("type", "").lower() == "bot"
            or branch.startswith(tuple(cfg["skip_branch_prefixes"]))):
        raise ValueError("PR author or branch ineligible")
    rounds = comments = 0
    verdicts = []

    def record(word, commit, when):
        if not pe._SHA.fullmatch(commit):
            raise ValueError("verdict identity unproved")
        verdicts.append(dict(verdict=word, head=commit, source="discussion",
                             at=when.isoformat(timespec="microseconds")))

    for row in history(api, path + "/reviews", forge):
        state = row["state"]
        if not isinstance(state, str) or state not in REVIEW_STATES[forge]:
            raise ValueError("review state unknown")
        if providers.provider_for(forge).dismissed_flag:
            if type(row["dismissed"]) is not bool:
                raise ValueError("dismissal unknown")
            if row["dismissed"]:
                continue
        if state in ("REQUEST_CHANGES", "CHANGES_REQUESTED", "APPROVED"):
            eligible = trusted(row) and row["user"]["login"].casefold() != author.casefold()
            if state != "APPROVED":
                record("changes", row["commit_id"], verdict_time(row["submitted_at"]))
                if eligible:
                    rounds += 1
            elif eligible:
                record("approve", row["commit_id"], verdict_time(row["submitted_at"]))
    for row in history(api, f"repos/{repo}/issues/{number}/comments", forge):
        login = row["user"]["login"]
        if login in cfg["churn_bot_logins"] or trusted(row):
            comments += 1
        if login not in cfg["verdict_logins"]:
            continue
        match = VERDICT.match(row["body"])
        if not match:
            continue
        approval = match[1].upper() == "APPROVE"
        if approval and (not providers.provider_for(forge).comment_approvals or login.casefold() == author.casefold()):
            continue
        # Neither timestamp tells us when an edited body acquired its verdict.
        created = verdict_time(row["created_at"])
        if created != verdict_time(row["updated_at"]):
            raise ValueError("edited verdict comment")
        record("approve" if approval else "changes", match[2].lower(), created)
        if not approval:
            rounds += 1
    veto = bool(eph.outstanding_change_request(head, verdicts))
    if rounds < 3 and comments < 6:
        return None
    # A push may precede this drain, but must not split its evidence snapshot.
    final = api(path)
    if not trusted(final) or any(final.get(k) != info.get(k) for k in (
            "number", "state", "merged", "draft", "labels", "head", "base", "user", "updated_at")):
        raise ValueError("PR changed during read")
    if providers.provider_for(forge).queue and pr_triage.queue_state(repo, number, head, gh=api):
        return None
    return (f"Review churn {forge} {repo}#{number} at {head}: {rounds} change requests, "
            f"{comments} trusted comments. Held={held}. Outstanding change request={veto}. "
            f"No veto clearance implied. {TASK}")


def drain(root, ev, *, config, registry, api_for, inbox, dry_run):
    """Caller holds the drain lock. A missing acknowledgement requires reconciliation."""
    key = "review-churn-" + ev["event_id"]
    path = pe.ledger_path(root).parent / key
    try:
        records = path.read_text().splitlines()
    except FileNotFoundError:
        pass
    else:
        return records[-1] if records and records[-1] in ("delivered", "refused") else "unknown"
    lead, policy = ownership(ev, config, registry)
    body = notice(ev, policy, api_for(ev))
    if body is None:
        return "ineligible"
    if dry_run:
        return "would notify"
    # Inbox keys can be recipient-scoped. Even a changed owner must not cause
    # a second send after a crash or lost reply.
    with path.open("x") as log:
        log.write(json.dumps(dict(to=lead, body=body)) + "\n")
        log.flush()
        os.fsync(log.fileno())
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        try:
            msg = inbox().deliver_once(lead, body, key, frm="pr-events")
            result = "delivered" if msg.id and msg.to == lead and msg.body == body else "unknown"
        except (MessageTooLong, OperationClaimRefused, eph.Refused, PermissionError):
            result = "refused"
        except Exception:
            result = "unknown"
        log.write(result + "\n")
        log.flush()
        os.fsync(log.fileno())
        return result
