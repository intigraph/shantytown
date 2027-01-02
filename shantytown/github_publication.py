"""Final GitHub text boundary. Yupana owns policy and rendering."""
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import asdict, dataclass, field

from . import ephemeral as eph, publication_providers as providers


class Refused(eph.Refused):
    """The proposed text must not be sent."""


class Explained(Refused):
    """A refusal whose text is fixed here, so it can be shown without private content."""


NO_POLICY = ("GitHub publication refused: Yupana is installed and needs a proven agent name, "
             "but this host has no identity policy. Nothing was sent. Install the identity policy "
             "or refer to operator")
TOO_OLD = ("GitHub publication refused: the installed Yupana is too old, it has no "
           "github-publication command. Nothing was sent. Install a release with that command")
NOT_CURRENT = ("GitHub publication refused: the verdict does not name the pull request's "
               "current head. Nothing was sent. Review the current head and report again")


@dataclass(frozen=True)
class Publication:
    repository_id: int
    repository: str
    operation: str
    target: str
    agent: str
    body: str = field(repr=False)


def _valid_repo(repo):
    return (type(repo) is str and re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo)
            and repo.split("/")[1] not in (".", ".."))


def checked_publication(
    *,
    repo: str,
    resolved: dict,
    operation: str,
    target: str,
    author: str,
    bound_name: str,
    body: str,
    evaluate: Callable[[Publication], bool],
) -> Publication:
    """Check one final payload and return the exact request evaluated.

    Target identifies the specific object or creation context (including
    head/base where applicable). Call afresh for each attempted write.
    Only a trusted Yupana client may supply evaluate. It must return True
    exclusively for an explicit allow of this request.
    """
    if (type(resolved) is not dict or type(resolved.get("id")) is not int
            or resolved["id"] <= 0 or not _valid_repo(repo)
            or type(resolved.get("full_name")) is not str
            or not resolved["full_name"].isascii() or resolved["full_name"].lower() != repo.lower()):
        raise Refused("unverified GitHub repository")
    if (type(author) is not str or type(bound_name) is not str
            or author != bound_name or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", author)):
        raise Refused("unverified agent identity")
    if (type(body) is not str or any(type(value) is not str or not value.strip()
                                     or not value.isprintable() or value != value.strip()
                                     for value in (operation, target))):
        raise Refused("incomplete GitHub publication")
    request = Publication(resolved["id"], resolved["full_name"], operation, target, author, body)
    try:
        allowed = evaluate(request)
    except Explained:
        raise
    except Exception:
        # Transport errors can include the entire private request.
        allowed = False
    if allowed is not True:
        raise Refused("GitHub publication not authorized by Yupana; refer to operator")
    return request


_MARKER = "-- 🤖🏠 Sent by [Shantytown](https://github.com/intigraph/shantytown) agent "
_MAX_BYTES = 512 * 1024


def installed():
    return shutil.which("yupana")


def without_footer(body, author):
    """Only strip the same job's terminal signature before composing new trailers."""
    # Spaces can be a Markdown hard break. An inline marker is never a footer.
    return body.rstrip("\r\n").removesuffix(f"\n\n{_MARKER}`{author}`").rstrip("\r\n")


def _proven_actor():
    """The authenticated name. A claimed one, such as SHANTY_AGENT, is never proof."""
    from .actor_identity import authenticated_actor
    if (name := authenticated_actor()) is None:
        raise Explained(NO_POLICY)
    return name


def require_policy(identity_mode):
    """Refuse a whole action early when its notice could never be sent from this host."""
    if identity_mode != "verified" and installed():
        raise Explained(NO_POLICY)


def _review_binding(api, root, saved, repo, number, head, body):
    """Prove that this review job may speak for this head of this pull request.

    An unattended review speaks only for its launch head. An attended one is told
    to review the current head, and its launcher may not have seen Yupana, so a
    head that GitHub names as current now counts too. The pull request itself
    always stays the one of the job record and of the launch binding."""
    name = saved["name"]
    try:
        target = eph.review_target(root, name, pinned=False)
    except eph.ReviewUnbound:
        target = None
    if target is not None:
        if (not providers.for_record(target).github_publication
                or (target["repo"], target["pr"]) != (repo, number)):
            raise Refused("review binding mismatch")
        if target["head"] is not None and target["head"] == head:
            return
    if (not eph.attended_review(saved) or type(saved.get("pr")) is not int
            or saved["pr"] != number):
        raise Refused("review binding mismatch")
    if type(head) is not str or not eph._SHA.fullmatch(head) or head not in body:
        raise Explained(NOT_CURRENT)
    info = api(f"repos/{repo}/pulls/{number}")
    if (info["number"] != number
            or info["base"]["repo"]["full_name"].lower() != repo.lower()):
        raise Refused("review pull request mismatch")
    if info["head"]["sha"] != head:
        raise Explained(NOT_CURRENT)
    if target is None or target["head"] is None:
        eph.bind_review_target(root, {**saved, "forge": providers.for_record(saved).name,
                                      "head": head})


def _identity(api, job, repo, number, head, claimed, body):
    if job is None:
        bound = _proven_actor()
        author = claimed if claimed is not None else os.environ.get("SHANTY_AGENT", bound)
        return author, bound
    root, rec = job
    if root is None or not eph.record_is_job(rec, "task", "triage", "review"):
        raise Refused("missing publication job")
    name = rec["name"]
    if claimed is not None and claimed != name:
        raise Refused("publication author mismatch")
    saved = eph._read_record(root, eph._path(root, name), trusted=True)
    if (saved.get("repo") != repo or not providers.for_record(saved).github_publication
            or any(saved.get(k) != rec.get(k) for k in ("name", "job", "repo", "item", "spawned_at"))
            or saved.get("pr") is not None and (type(saved["pr"]) is not int or saved["pr"] != number)):
        raise Refused("publication job mismatch")
    if rec["job"] == "review":
        _review_binding(api, root, saved, repo, number, head, body)
    return name, saved["name"]


def _response(pairs):
    if len(pairs) != 1 or pairs[0][0] != "body" or type(pairs[0][1]) is not str:
        raise ValueError
    return dict(pairs)


def approved(api, repo, operation, target, body, *, forge="github", job=None,
             number=None, head=None, repository_id=None, claimed=None):
    """Run once for this send, after existing guards and all generated trailers."""
    if not providers.provider_for(forge).github_publication:
        return body
    tool = installed()
    if not tool and operation != "issue.create":
        return body
    refusal = Refused("GitHub publication refused; verify identity and refer to operator")
    try:
        if not tool or not _valid_repo(repo):
            raise Refused("unverified publication")
        if not os.path.isabs(tool) or os.environ.get("GH_HOST", "github.com").lower() != "github.com":
            raise Refused("unverified executable or GitHub host")
        author, bound = _identity(api, job, repo, number, head, claimed, body)
        if operation not in ("pull.create", "issue.create") and (type(number) is not int or number <= 0):
            raise Refused("invalid target")
        if operation == "issue.create" and (number is not None or target != "issues"):
            raise Refused("invalid creation target")
        if operation == "issue.edit" and target != f"issues/{number}":
            raise Refused("invalid edit target")
        resolved = api(f"repos/{repo}") if repository_id is None else {
            "id": repository_id, "full_name": repo}

        def evaluate(request):
            nonlocal result
            if len(request.body) > 65536:
                return False
            data = json.dumps(asdict(request), ensure_ascii=False).encode()
            if len(data) > _MAX_BYTES:
                return False
            reply = subprocess.run([tool, "github-publication"], input=data, timeout=15,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd="/")
            # The argument parser's own exit code: this Yupana does not know the command.
            if reply.returncode == 2:
                raise Explained(TOO_OLD)
            if reply.returncode != 0 or len(reply.stdout) > _MAX_BYTES:
                return False
            result = json.loads(reply.stdout.decode("utf-8"), object_pairs_hook=_response)["body"]
            # Verify the wire contract without choosing owners or rendering a post.
            text = without_footer(body, author)
            return (bool(text) and result.count(_MARKER) == 1 and len(result) <= 65536
                    and result.rstrip("\r\n") == f"{text}\n\n{_MARKER}`{author}`")

        result = None
        checked_publication(repo=repo, resolved=resolved, operation=operation, target=target,
                            author=author, bound_name=bound, body=body, evaluate=evaluate)
        return result
    except Explained as error:
        refusal = Explained(str(error))
    except Exception:
        # Subprocess, API and decoder exceptions can all carry private text.
        pass
    raise refusal


def comment(api, repo, number, body, *, forge="github", job=None, head=None, claimed=None):
    return approved(api, repo, "comment.create", f"issues/{number}", body,
                    forge=forge, job=job, number=number, head=head, claimed=claimed)


def create_issue(repo, title, body):
    """Create a skill's issue once, pinning the resolved destination for the POST."""
    from .pr_binding import GitHubAdapter

    reason = "GitHub issue creation unconfirmed; refer to operator"
    try:
        if not repo:
            # Freeze gh's implicit repository before validation. A second implicit
            # lookup at write time could select a different remote.
            view = subprocess.run(["gh", "repo", "view", "--json", "url"],
                                  capture_output=True, timeout=30, check=True)
            url = json.loads(view.stdout)["url"]
            if not url.startswith("https://github.com/"):
                raise Refused("unverified GitHub host")
            repo = url.removeprefix("https://github.com/")
        api = GitHubAdapter().api
        # Dispatch supplies only a title. Give the signature a paragraph to follow.
        text = approved(api, repo, "issue.create", "issues", body or title)
        result = api(f"repos/{repo}/issues", {"title": title, "body": text})
        number = result["number"]
        if type(number) is int and number > 0:
            return f"#{number}"
    except Explained as error:
        reason = str(error)
    except Exception:
        # Neither a denial nor an unknown write permits a raw gh fallback.
        pass
    raise RuntimeError(reason)
