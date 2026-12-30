"""Isolated client contract for Yupana's github_publication::Policies::check.

Only a protected dispatcher may construct evidence and supply the client.
No production transport, renderer, consent consumer or sender is installed.
"""

from dataclasses import dataclass
from enum import Enum
import re
from typing import Protocol


class Refused(Exception):
    """The proposed text must not be sent."""


@dataclass(frozen=True, repr=False)
class Session:
    """Authenticated live crew session."""

    name: str


@dataclass(frozen=True, repr=False)
class BoundJob:
    """Original author from the launch binding, even for controller sends."""

    name: str


@dataclass(frozen=True, repr=False)
class Publication:
    destination: tuple[str, str]
    body: str
    author: str


class Decision(Enum):
    """Map Rust Ok(()) to ALLOW and Err to its corresponding refusal."""

    ALLOW = "Allow"
    DESTINATION = "Destination"
    IDENTITY = "Identity"
    ATTRIBUTION = "Attribution"
    OPERATOR_CONSENT = "OperatorConsent"
    EXTERNAL_ATTRIBUTION = "ExternalAttribution"


class Policies(Protocol):
    def check(self, request: Publication, evidence: Session | BoundJob) -> Decision: ...


def checked_publication(
    *,
    repo: str,
    resolved: dict,
    author: str,
    evidence: Session | BoundJob,
    body: str,
    policies: Policies,
) -> Publication:
    """Return exactly the checked payload for one GitHub send attempt.

    Supply the canonical github.com response, independently authenticated
    author evidence and the final rendered body. Recheck on every attempt.
    """
    if (type(resolved) is not dict or type(resolved.get("id")) is not int
            or resolved["id"] <= 0 or type(repo) is not str
            or type(resolved.get("full_name")) is not str
            or resolved["full_name"] != repo
            or not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo)
            or repo.split("/")[1] in (".", "..")):
        raise Refused("unverified GitHub repository")
    if (type(evidence) not in (Session, BoundJob) or type(evidence.name) is not str
            or type(author) is not str or author != evidence.name
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", author)):
        raise Refused("unverified agent identity")
    if type(body) is not str:
        raise Refused("missing GitHub publication text")
    owner, name = repo.split("/")
    request = Publication((owner, name), body, author)
    try:
        decision = policies.check(request, evidence)
    except Exception:
        # Transport errors can include the entire private request.
        decision = None
    if decision is not Decision.ALLOW:
        raise Refused("GitHub publication not authorized by Yupana; refer to operator")
    return request
