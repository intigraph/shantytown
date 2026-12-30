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


@dataclass(frozen=True)
class Publication:
    repository_id: int
    repository: str
    operation: str
    target: str
    agent: str
    body: str = field(repr=False)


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
            or resolved["id"] <= 0 or type(repo) is not str
            or type(resolved.get("full_name")) is not str
            or not resolved["full_name"].isascii() or resolved["full_name"].lower() != repo.lower()
            or not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo)
            or repo.split("/")[1] in (".", "..")):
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


def _identity(job, repo, number, head, claimed):
    if job is None:
        from .actor_identity import authenticated_actor
        bound = authenticated_actor()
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
            or any(saved.get(k) != rec.get(k) for k in ("job", "repo", "item", "spawned_at"))
            or saved.get("pr") is not None and (type(saved["pr"]) is not int or saved["pr"] != number)):
        raise Refused("publication job mismatch")
    if rec["job"] == "review":
        target = eph.review_target(root, name)
        if (not providers.for_record(target).github_publication
                or (target["repo"], target["pr"], target["head"]) != (repo, number, head)):
            raise Refused("review binding mismatch")
    return name, saved["name"]


def _response(pairs):
    if len(pairs) != 1 or pairs[0][0] != "body" or type(pairs[0][1]) is not str:
        raise ValueError
    return dict(pairs)


def approved(api, repo, operation, target, body, *, forge="github", job=None,
             number=None, head=None, repository_id=None, claimed=None):
    """Run once for this send, after existing guards and all generated trailers."""
    if not providers.provider_for(forge).github_publication or not (tool := installed()):
        return body
    try:
        if not os.path.isabs(tool) or os.environ.get("GH_HOST", "github.com").lower() != "github.com":
            raise Refused("unverified executable or GitHub host")
        author, bound = _identity(job, repo, number, head, claimed)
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
    except Exception:
        # Subprocess, API and decoder exceptions can all carry private text.
        pass
    raise Refused("GitHub publication refused; verify identity and refer to operator")


def comment(api, repo, number, body, *, forge="github", job=None, head=None, claimed=None):
    return approved(api, repo, "comment.create", f"issues/{number}", body,
                    forge=forge, job=job, number=number, head=head, claimed=claimed)
