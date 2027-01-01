"""What the forge itself says about a pull request whose review job never ran.

# arming: library; `lost_starts.evaluate` in the tend reap and `--list --stranded`.

Lost reviews were judged by st's own job records alone. A change that somebody had
approved on the pull request, at exactly the head that was merged, was still shown as
merged without review, and people had to look up and settle each one by hand.

This only decides whether st still says that a review is missing. It approves, arms and
merges nothing, and no gate reads it. Three rules keep it from hiding a real gap:

- Only the head the forge says was MERGED counts, never the head of a ticket.
- The reviewer must be proved independent. Another login is enough. Where author and
  reviewer share one login, only a trusted signed verdict of another agent is, so an
  approving comment alone leaves the reviewer UNKNOWN and the line stays.
- Two repository names are the same only when the forge gave the same repository id for
  both. An old name can be taken by somebody else, whose #7 is another change.

A read that fails proves nothing. It keeps the last answer the forge did give, and
without one the evidence is UNKNOWN and the lost review stays visible.
"""
from __future__ import annotations

import re
import time
from pathlib import Path

from . import ephemeral as eph, publication_providers as providers

#: Names read in one pass, those read longest ago first, and the seconds for all of them.
READS_PER_PASS = 10
READS_SECONDS = 20.0
#: How long an answer is used before it is read again. An approval can still be dismissed
#: after the merge, but that is rare, and every approved ticket is kept for good.
RECHECK_S = 3600
RECHECK_APPROVED_S = 24 * 3600

APPROVED, UNPROVED, NONE = "approved", "unproved", "none"

#: The first line of an approval comment. People write who they are behind the head, and
#: the merge gates' own pattern, which takes the bare line only, missed every one of those.
#: The note is never read: the head is the one in front of it, and a note proves no reviewer.
_APPROVE = re.compile(
    r"APPROVE at (?:head )?([0-9a-f]{40})(?: \((?:[^()]|\([^()]*\))*\))?\.?")
#: A change request only takes an approval back, so any line that starts as one is enough.
_CHANGES = re.compile(r"REQUEST CHANGES\b")


def _split(pull) -> tuple[str, int] | None:
    repo, mark, number = str(pull or "").rpartition("#")
    if not mark or not eph._REPO.fullmatch(repo) or not number.isdecimal() or int(number) < 1:
        return None
    return repo, int(number)


def _name(forge, thing) -> str:
    return f"{forge}:{thing}"


def _facts(known: dict, name: str) -> dict:
    return known.get(name, {}).get("facts", {})


# --- what the saved answers prove -----------------------------------------------------

def same_pull(known: dict, forge, one, other) -> bool:
    """Whether two names are proved to be one pull request of this forge."""
    a, b = _split(one), _split(other)
    if not a or not b or a[1] != b[1]:
        return False
    first, second = (_facts(known, _name(forge, repo)).get("id") for repo in (a[0], b[0]))
    return first is not None and first == second


def review(known: dict, row: dict) -> str | None:
    """APPROVED, UNPROVED or NONE for this lost review, or None when it is not known."""
    return _facts(known, _name(row.get("forge"), row.get("pull"))).get("review")


# --- one pull request -----------------------------------------------------------------

def _identity(api, repo: str) -> dict:
    info = api(f"repos/{repo}")
    if (type(info["id"]) is not int or info["id"] < 1
            or not eph._REPO.fullmatch(info["full_name"])):
        raise ValueError("repository identity unproved")
    return {"id": info["id"], "name": info["full_name"]}


def _login(row: dict) -> str:
    login = (row.get("user") or {}).get("login")
    if not isinstance(login, str) or not login.strip():
        raise ValueError("author unproved")
    return login.casefold()


def _opinions(api, provider, path: str, issue: str) -> list[tuple]:
    """(time, login, word, head) of every review of an inside account, oldest first."""
    from .review_churn import GITHUB_ASSOCIATIONS, history, verdict_time
    def inside(row):
        if not provider.associations:
            return True
        if row.get("author_association") not in GITHUB_ASSOCIATIONS:
            raise ValueError("author association unknown")
        return row["author_association"] in eph.INSIDE
    found = []
    for row in history(api, path + "/reviews", provider.name):
        if row["state"] not in provider.review_states:
            raise ValueError("review state unknown")
        dismissed = row["state"] == "DISMISSED"
        if provider.dismissed_flag:
            if type(row["dismissed"]) is not bool:
                raise ValueError("dismissal unknown")
            dismissed = row["dismissed"]
        word = {"APPROVED": "approve", "CHANGES_REQUESTED": "changes",
                "REQUEST_CHANGES": "changes"}.get(row["state"])
        if (word or dismissed) and inside(row):
            found.append((verdict_time(row["submitted_at"]), _login(row),
                          "dismissed" if dismissed else word, row["commit_id"]))
    if provider.comment_approvals:
        for row in history(api, issue + "/comments", provider.name):
            first = (row["body"] or "").split("\n", 1)[0].rstrip()
            said = _APPROVE.fullmatch(first)
            if not (said or _CHANGES.match(first)) or not inside(row):
                continue
            # An edited comment does not say when it became an approval, or of what.
            edited = row["created_at"] != row["updated_at"]
            found.append((verdict_time(row["updated_at"]), _login(row), "edited" if edited else
                          "approve" if said else "changes", said and said[1]))
    return sorted(found, key=lambda row: row[0])


def _read_pull(api, signed, forge: str, repo: str, number: int, identity: dict) -> dict:
    """The facts of one pull request. Raises when any of them is missing or odd."""
    provider = providers.provider_for(forge)
    path = f"repos/{identity['name']}/pulls/{number}"
    info = api(path)
    base, head = info["base"]["repo"], info["head"]["sha"]
    if (info["number"] != number or type(info["merged"]) is not bool
            or (base["id"], base["full_name"]) != (identity["id"], identity["name"])
            or not eph._SHA.fullmatch(head)):
        raise ValueError("pull request unproved")
    facts = {"repository": identity["id"], "head": head, "review": NONE}
    if not info["merged"]:
        return facts                     # its head can still move: nothing was merged
    author, latest = _login(info), {}
    for _at, login, word, read in _opinions(api, provider, path,
                                            f"repos/{identity['name']}/issues/{number}"):
        latest[login] = (word, read)
    approvers = {login for login, said in latest.items() if said == ("approve", head)}
    if approvers - {author}:
        facts["review"] = APPROVED
    elif approvers:
        try:
            proved = signed(forge, identity["name"], number, info, head)
        except Exception:  # noqa: BLE001 - an unread signature leaves the reviewer UNKNOWN
            proved = False
        facts["review"] = APPROVED if proved else UNPROVED
    return facts


# --- the reads of one pass --------------------------------------------------------------

def _api_for(root, forge: str):
    from . import cli, config
    return cli._spawn_api({"forge": forge}, config.load_or_default(Path(root))[0])


def _signed_for(root):
    """Whether a trusted signed verdict of an agent other than the author approves a head."""
    def signed(forge, repo, number, info, head) -> bool:
        from . import config, gate_verdict as gv
        from .quipu import resolve_server
        graph = config.load_or_default(Path(root))[0].ephemeral.verdict_graph
        node = gv.review_node(info, forge=forge, repo=repo, number=number)
        if not graph or not node:
            return False
        quipu = gv.Quipu(resolve_server(None, Path(root)), timeout=READS_SECONDS)
        return gv.approval(quipu, repo=repo, pr=number, node_id=node, head=head, graph=graph,
                           signers=gv.trusted_signers())["approved"] is True
    return signed


def _read(root, order: list, known: dict) -> dict[str, dict]:
    """name -> its facts, {} when its read failed. A name without an answer had no turn.

    One name takes several requests, each with a time limit of its own, so the limit of
    the pass is kept by a thread that is left behind, as for the items of lost starts."""
    from contextvars import copy_context
    from threading import Thread
    deadline = time.monotonic() + READS_SECONDS
    answers: dict[str, dict] = {}
    apis, signed = {}, _signed_for(root)

    def request(forge):
        def get(path):
            if time.monotonic() >= deadline:
                raise TimeoutError("no time left in this pass")
            if forge not in apis:
                apis[forge] = _api_for(root, forge)
            return apis[forge](path)
        return get

    def read():
        for name, forge, repo, number in order:
            if time.monotonic() >= deadline:
                return
            answers.setdefault(name, {})         # it had its turn, also when it never answers
            try:
                place, api = _name(forge, repo), request(forge)
                if not answers.get(place):
                    answers[place] = _identity(api, repo)
                if number is None:
                    continue
                before = _facts(known, name).get("repository")
                if before not in (None, answers[place]["id"]):
                    raise ValueError("the name now belongs to another repository")
                answers[name] = _read_pull(api, signed, forge, repo, number, answers[place])
            except Exception:  # noqa: BLE001 - whatever went wrong, this answer is UNKNOWN
                continue
    worker = Thread(target=copy_context().run, args=(read,), daemon=True)
    worker.start()
    worker.join(READS_SECONDS)
    return answers.copy()


def refresh(root, path: Path, rows, others, keep, *, now: float) -> dict:
    """Read what is due for these lost reviews, save it, and return all saved answers.

    `others`: (forge, pull request) of every review st knows of. One with the same number
    under another name may be the same pull request after a rename, so its repository is
    read too. `keep`: the lost reviews whose answers still matter."""
    from . import lost_starts as ls
    def places(found):
        return {(forge, *parts) for forge, pull in found if providers.lookup(forge)
                and (parts := _split(pull))}
    known = ls.turns(path, [])
    lost = places((row.get("forge"), row.get("pull")) for row in rows)
    numbers = {(forge, number) for forge, _repo, number in lost}
    others, kept = places(others), places(keep)
    def sharing(numbers):
        return {(forge, repo) for forge, repo, number in others if (forge, number) in numbers}
    wanted = {_name(forge, f"{repo}#{number}"): (forge, repo, number) for forge, repo, number in lost}
    # The repository of a lost review is read with it. Alone it is read only for a rename.
    wanted |= {_name(forge, repo): (forge, repo, None) for forge, repo in sharing(numbers)}

    def due(name):
        facts = _facts(known, name)
        wait = RECHECK_APPROVED_S if facts.get("review") == APPROVED else RECHECK_S if facts else 0
        return name not in known or not 0 <= now - known[name]["at"] < wait
    order = ls.longest_ago(sorted(filter(due, wanted)), known)[:READS_PER_PASS]
    if not order:
        return known
    answers = _read(root, [(name, *wanted[name]) for name in order], known)
    # A review matched through a rename is not lost now. Without both identities it would
    # be lost again in the next evaluation.
    stay = ({_name(forge, f"{repo}#{number}") for forge, repo, number in kept}
            | {_name(forge, repo) for forge, repo, _number in kept}
            | {_name(*place) for place in sharing({(forge, number) for forge, _r, number in kept})})
    with ls._item_cache_lock(root):
        known = ls.turns(path, [])               # another pass may have read meanwhile
        for name, facts in answers.items():
            before = known.get(name, {"at": now, "facts": {}})
            if before["at"] <= now:
                known[name] = {"at": now, "facts": facts or before["facts"]}
        ls.save_turns(root, path, known, stay)
    return known
