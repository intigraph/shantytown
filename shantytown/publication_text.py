"""Refuse private operational tokens before publishing GitHub metadata.

# arming: library -- called by PR creation and both guarded push paths.
"""
import re
import subprocess
from urllib.parse import quote


class Refused(ValueError):
    pass


# Item IDs include the older four-character, mixed letter/digit form.
_PATTERNS = {
    "item-id": re.compile(r"\b(?:aegis-[a-z0-9]+(?:\.[a-z0-9]+)*|(?=[a-z0-9]{4}\b)(?=[a-z0-9]*[a-z])(?=[a-z0-9]*[0-9])[a-z0-9]{4}(?:\.[a-z0-9]+)*)\b", re.I),
    "internal-host": re.compile(r"\b[a-z0-9_](?:[a-z0-9_.-]*[a-z0-9])?\.(?:svc|lan)\b", re.I),
    "internal-path": re.compile(r"/(?:srv/fleet|home/[^/\s]+/gt)(?=/|\b)"),
    "digest": re.compile(r"(?<![a-z0-9])[a-f0-9]{64}(?![a-z0-9])", re.I),
}


def public_target(api, repo):
    """Only a fresh explicit private/internal visibility exempts a target."""
    try:
        info = api(f"repos/{repo}")
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
        raise Refused("publication refused: target visibility unreadable") from None
    visibility = info.get("visibility") if isinstance(info, dict) else None
    if not isinstance(visibility, str) or visibility not in {"public", "private", "internal"}:
        raise Refused("publication refused: target visibility unreadable")
    return visibility == "public"


def scan(fields):
    findings = []
    for field, text in fields:
        if not isinstance(text, str):
            raise Refused("publication refused: text unreadable")
        for kind, pattern in _PATTERNS.items():
            for match in pattern.finditer(text):
                line = text.count("\n", 0, match.start()) + 1
                column = match.start() - text.rfind("\n", 0, match.start())
                findings.append(f"{field}: {kind} at {line}:{column}")
    if findings:
        raise Refused("public publication refused: " + "; ".join(findings))


def commits(read, base, head):
    """Git's NUL framing retains every subject and body, including merges."""
    if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", base or "") or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", head or ""):
        raise Refused("publication refused: commit range unproved")
    messages = read("log", "--format=%B%x00", base + ".." + head)
    scan((f"commit {i}", msg) for i, msg in enumerate(messages.split("\0"), 1))


def check_push(checkout, urls, src, dst, *, run):
    """Check effective GitHub push destinations before any peer receives work."""
    from .forgejo import parse_remote
    from .pr_preflight import github, GitHubError

    def read(*args):
        rc, out = run(checkout, *args)
        if rc:
            raise Refused("publication refused: Git range read failed")
        return out

    for url in urls:
        parsed = parse_remote(url)
        if not parsed or parsed[0].lower() not in ("github.com", "www.github.com"):
            continue
        repo = "/".join(parsed[1:])
        if not public_target(github, repo):
            continue
        head = read("rev-parse", "--verify", src + "^{commit}").strip()
        try:
            remote = github(f"repos/{repo}/commits/{quote(dst, safe='')}")
        except GitHubError as error:
            if error.status not in (404, 422):
                raise Refused("publication refused: destination history unreadable") from None
            info = github(f"repos/{repo}")
            default = info.get("default_branch")
            if not isinstance(default, str) or not default:
                raise Refused("publication refused: destination history unreadable")
            remote = github(f"repos/{repo}/commits/{quote(default, safe='')}")
        base = remote.get("sha") if isinstance(remote, dict) else None
        if not isinstance(base, str) or not re.fullmatch(r"[a-f0-9]{40}", base):
            raise Refused("publication refused: destination history unreadable")
        read("fetch", "--no-tags", url, base)
        commits(read, base, head)
