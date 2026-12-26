"""forgejo — a Tracker over a self-hosted Forgejo/Gitea forge's issues.

The proof-of-generality adapter (aegis-t6fv): the harness must not know what a
work item IS, only create/get/update — so a fleet whose tracker is its forge
plugs in here with zero changes anywhere else. Deliberately stdlib urllib over
the REST API: no `tea` CLI dependency, no SDK, and `gh` does not speak
Forgejo — the API is the stable surface.

Config, same source order as everything else here:
    SHANTY_FORGE_URL    the forge base (already in the README table; the
                          doctor uses it too). e.g. http://forge.example
    SHANTY_FORGE_TOKEN  an API token with issue read/write on the repo.
    repo                  "owner/name" — constructor arg; there is no sane
                          default for someone else's forge.

STATUS MAPPING, stated because it is lossy and must not be silently so:
Forgejo issues have exactly open/closed. WorkItem's richer states map:
    create            -> an open issue
    update(closed/done)   -> state=closed
    update(open)          -> state=open
    update(in_progress)   -> stays OPEN; the assignee (set in the same update)
                             is the in-progress signal. Forgejo cannot say
                             "in progress" and this adapter does not invent a
                             label scheme to fake it — the dispatcher's
                             send->verify->update flow only needs the
                             assignment recorded, and it is.
"""
from __future__ import annotations

from .deployment_values import forge_value
import json
import os
import re
import urllib.error
import urllib.request

from .protocols import WorkItem

TRACKER_BACKEND = "forgejo"

# `P1`, `p1`, `priority/P1`, `priority:1` — the shapes a forge label actually
# takes. Deliberately narrow: a label that does not match leaves the priority
# UNSTATED (None), which a governed dispatch refuses out loud, rather than a
# looser pattern that would read a number out of `milestone-2` and dispatch on it.
_PRIO_LABEL = re.compile(r"^(?:priority[/:-])?p?(\d)$", re.I)


def _label_priority(labels) -> int | None:
    """The LOWEST priority number any label states, or None if none does.

    Lowest wins because 0 is highest: an issue labelled both `P0` and `P2` is a
    P0 issue that someone also filed under a broader bucket, and rounding it
    down to the weaker label is the direction that loses urgent work.
    """
    found: list[int] = []
    for label in labels:
        name = label.get("name", "") if isinstance(label, dict) else str(label)
        m = _PRIO_LABEL.match(name.strip())
        if m:
            found.append(int(m.group(1)))
    return min(found) if found else None


class ForgejoTracker:
    def __init__(self, repo: str, base_url: str | None = None,
                 token: str | None = None, timeout: int = 30):
        if not repo or "/" not in repo:
            raise ValueError("ForgejoTracker needs repo='owner/name'")
        self.repo = repo
        self.base = (base_url or forge_value("URL", os.environ)
                     or "http://localhost:3000").rstrip("/")
        from .forgejo_auth import token as read_token
        self._token = token or read_token()
        self.timeout = timeout

    # One tiny transport seam so tests inject a fake without patching urllib.
    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        req = urllib.request.Request(
            f"{self.base}/api/v1/repos/{self.repo}{path}",
            data=json.dumps(body).encode() if body is not None else None,
            method=method,
            headers={"Content-Type": "application/json",
                     **({"Authorization": f"token {self._token}"}
                        if self._token else {})})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return json.loads(r.read().decode() or "{}")

    @staticmethod
    def _to_item(d: dict) -> WorkItem:
        assignee = (d.get("assignee") or {}).get("login") if d.get("assignee") else None
        # A forge issue has LABELS, not a priority field. `priority/P1` (or
        # `P1`) is the convention that maps; anything else leaves it None, which
        # a governed dispatch reads as "nobody stated how important this is"
        # rather than guessing a middle value.
        return WorkItem(id=str(d.get("number")), title=d.get("title", ""),
                        status=d.get("state", "open"), assignee=assignee,
                        priority=_label_priority(d.get("labels") or []),
                        labels=tuple(label.get('name', '') if isinstance(label, dict) else str(label)
                                     for label in (d.get('labels') or [])))

    def capacity_rows(self, owner):
        """Owner-filtered issues, paging until an observed empty page."""
        from dataclasses import asdict
        from urllib.parse import urlencode
        from .answer import Answer
        how = "Forgejo open issues assigned_by owner; complete pagination"
        found = {}
        try:
            for page in range(1, 101):
                query = urlencode(dict(state="open", type="issues",
                                       assigned_by=_bare(owner), page=page, limit=50))
                values = self._request("GET", "/issues?" + query)
                if not isinstance(values, list):
                    raise ValueError("owner issues response is not a page")
                if not values:
                    return Answer.complete_read(list(found.values()), how=how)
                for value in values:
                    if not isinstance(value, dict) or type(value.get("number")) is not int:
                        raise ValueError("invalid issue identity")
                    owners = value.get("assignees") or [value.get("assignee")]
                    if not any(isinstance(user, dict) and user.get("login") == _bare(owner)
                               for user in owners):
                        raise ValueError("owner filter not proven")
                    item = self._to_item(value)
                    if item.id in found or item.status != "open":
                        raise ValueError("duplicate or non-open owner issue")
                    found[item.id] = asdict(item) | {"assignee": owner,
                        "labels": [label["name"] for label in value.get("labels", [])]}
            raise ValueError("owner issue pagination budget reached")
        except (OSError, ValueError, TypeError, KeyError) as error:
            return Answer.capped(list(found.values()), how=how, caveat=str(error))

    def get(self, item_id: str) -> WorkItem:
        try:
            return self._to_item(self._request("GET", f"/issues/{item_id}"))
        except urllib.error.HTTPError as e:
            # 404 = does not exist; anything else = could not tell. Say which.
            if e.code == 404:
                raise LookupError(f"no issue #{item_id} in {self.repo}") from e
            raise LookupError(
                f"forge answered {e.code} for issue #{item_id} — could not tell") from e

    def create(self, title: str, **fields) -> WorkItem:
        body = {"title": title,
                "body": fields.get("body") or fields.get("description") or ""}
        if fields.get("assignee"):
            body["assignees"] = [_bare(fields["assignee"])]
        return self._to_item(self._request("POST", "/issues", body))

    def update(self, item_id: str, **fields) -> None:
        body: dict = {}
        status = fields.get("status")
        if status in ("closed", "done"):
            body["state"] = "closed"
        elif status == "open":
            body["state"] = "open"
        # in_progress: no state change — the assignment IS the signal (docstring).
        if fields.get("assignee"):
            body["assignees"] = [_bare(fields["assignee"])]
        if fields.get("title"):
            body["title"] = fields["title"]
        if not body:
            return
        self._request("PATCH", f"/issues/{item_id}", body)


def _bare(assignee: str) -> str:
    """Crew-path assignees ('rig/crew/name') become the bare forge login."""
    return assignee.split("/")[-1]


# --- OPEN PULL REQUESTS on a repo (aegis-ib65p decision 4) -------------------
#
# THE CASE THIS EXISTS FOR, and why branch-tip currency is not enough. The
# coordinator rebuilt a status-bar fix from scratch; PR #3 had already fixed the
# same bug and had been an open DRAFT for a week. Being perfectly current with
# main would NOT have prevented it — the duplicated work was never on main at
# all. So a dispatch that says only "your tree is current" is confidently
# answering the wrong question. Unmerged work is exactly the work you cannot see
# from your own tree, which is precisely why it must be carried TO you.
#
# The two forges the fleet actually uses are handled, and NEITHER is guessed at:
# a github host goes through `gh` (already authenticated for the operator), and
# anything else is treated as Forgejo over its REST API. When we cannot tell, we
# say we cannot tell — see the return contract.

GITHUB_HOSTS = ("github.com", "www.github.com")


def parse_remote(url: str) -> "tuple[str, str, str] | None":
    """(host, owner, name) from a git remote URL, or None if it is not one we
    can address. Handles ssh://git@h/o/n.git, git@h:o/n.git, https://h/o/n."""
    u = (url or "").strip()
    if not u:
        return None
    m = re.match(r"^[a-z+]+://(?:[^@/]+@)?([^/:]+)(?::\d+)?/(.+)$", u)
    if not m:
        m = re.match(r"^(?:[^@]+@)?([^:/]+):(.+)$", u)      # scp-like
    if not m:
        return None
    host, path = m.group(1), m.group(2)
    path = path[:-4] if path.endswith(".git") else path
    parts = [p for p in path.strip("/").split("/") if p]
    if len(parts) < 2:
        return None
    return host, parts[-2], parts[-1]


def open_pulls(remote_url: str, gh_run=None, http_get=None,
               env=None) -> "tuple[list[str] | None, str | None]":
    """(summaries, error). EXACTLY ONE is None.

    `summaries` is a list like ["#3 status-bar/crew-identity (draft)"].
    An EMPTY LIST is a real answer — "we looked, there are none". `None` with an
    error is "we could not look", and the two must never be conflated: a dispatch
    that prints nothing because the forge was down looks identical to one where
    the repo genuinely has no open PRs, and the whole value here is knowing which.
    That is the same distinction `git_origin` keeps between MISMATCH and CANNOT
    TELL, for the same reason.
    """
    import os as _os
    import subprocess
    env = _os.environ if env is None else env
    parsed = parse_remote(remote_url)
    if not parsed:
        return None, f"could not parse a forge out of the remote {remote_url!r}"
    host, owner, name = parsed

    if host in GITHUB_HOSTS:
        run = gh_run or (lambda argv: subprocess.run(
            argv, capture_output=True, text=True, timeout=30))
        try:
            r = run(["gh", "pr", "list", "--repo", f"{owner}/{name}", "--state",
                     "open", "--json", "number,title,isDraft", "--limit", "20"])
        except Exception as e:                              # gh absent, timeout
            return None, f"could not reach github for {owner}/{name}: {e}"
        if getattr(r, "returncode", 1) != 0:
            first = ((r.stderr or r.stdout) or "").strip().splitlines()
            return None, (f"could not list PRs for {owner}/{name}: "
                          f"{first[0] if first else 'gh failed'}")
        try:
            rows = json.loads(r.stdout or "[]")
        except ValueError:
            return None, f"unreadable gh output for {owner}/{name}"
        return [f"#{x['number']} {x.get('title','')}"
                f"{' (draft)' if x.get('isDraft') else ''}" for x in rows], None

    base = (forge_value("URL", env) or f"http://{host}").rstrip("/")
    from .forgejo_auth import token as read_token
    try:
        token = read_token(env)
    except ValueError as error:
        return None, str(error)
    url = f"{base}/api/v1/repos/{owner}/{name}/pulls?state=open&limit=20"
    get = http_get or _http_get_json
    try:
        rows = get(url, token)
    except Exception as e:
        # NAME THE FIX. Anonymous Forgejo API access is refused by default
        # ("Only signed in user is allowed to call APIs"), which is a
        # configuration gap and not an outage — an operator reading "could not
        # reach" would go looking for a dead server.
        return None, (f"could not list PRs for {owner}/{name} at {base}: {e}"
                      f"{'' if token else ' (no SHANTY_FORGE_TOKEN set — the Forgejo API refuses anonymous callers)'}")
    if not isinstance(rows, list):
        return None, f"unexpected PR payload from {base}"
    return [f"#{x.get('number')} {x.get('title','')}"
            f"{' (draft)' if x.get('draft') else ''}" for x in rows], None


def _http_get_json(url: str, token: str | None):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    if token:
        req.add_header("Authorization", f"token {token}")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())
