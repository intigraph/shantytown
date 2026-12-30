"""Isolated adapter for final GitHub agent text. No live policy or sender.

The caller supplies the canonical GitHub response and an independently
authenticated name (session or launch binding). Never use the sending
controller's session as the binding for a job. Yupana owns rendering and
policy, including any one-use authorization. This interface is in-process
only, pending a governed transport.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
import re


class Refused(Exception):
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
            or resolved["full_name"] != repo
            or not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo)
            or repo.split("/")[1] in (".", "..")):
        raise Refused("unverified GitHub repository")
    if (type(author) is not str or type(bound_name) is not str
            or author != bound_name or not re.fullmatch(r"[A-Za-z0-9_-]+", author)):
        raise Refused("unverified agent identity")
    if (type(body) is not str or any(type(value) is not str or not value.strip()
                                     or not value.isprintable() or value != value.strip()
                                     for value in (operation, target))):
        raise Refused("incomplete GitHub publication")
    request = Publication(resolved["id"], repo, operation, target, author, body)
    try:
        allowed = evaluate(request)
    except Exception:
        # Transport errors can include the entire private request.
        allowed = False
    if allowed is not True:
        raise Refused("GitHub publication not authorized by Yupana; refer to operator")
    return request
