"""Forge adapters for job dispatch, events, publication and review.

# arming: library -- selected by publication guards and spawn preflight.
"""
import fnmatch
import os
import subprocess
from typing import Protocol

from . import publication_text


class PublicationProvider(Protocol):
    name: str
    page_size: int
    page_query: str
    commit_endpoint: str
    apply: bool
    associations: bool
    bound_links: bool
    bound_review: bool
    branch_refs: bool
    controller_hold: bool
    review_ci: bool
    check_runs: bool
    cli_transport: bool
    combined_status: bool
    comment_approvals: bool
    compare_merge_base: bool
    dismissed_flag: bool
    github_publication: bool
    green_landing: bool
    inline_protection: bool
    job_token: bool
    json_writes: bool
    legacy_origin: bool
    local_trust: bool
    mergeable_state: bool
    namespaced_events: bool
    native_landing: bool
    nested_comments: bool
    numeric_labels: bool
    timeline_labels: bool
    queue: bool
    result_urls: bool
    short_page_terminal: bool
    synthetic_node: bool
    title_drafts: bool
    title_recheck: bool
    whole_comments: bool
    review_states: frozenset[str]
    not_foreign: str

    def event_repo(self, repo): ...

    def workflow_state(self, row): ...

    def workflow_event(self, row): ...

    def required(self, name, contexts): ...

    def close_superseded(self, api, comments, path, reason): ...

    def branch_head(self, api, repo, branch): ...

    def accepts_client(self, api) -> bool: ...

    def repository_aliases(self, configured) -> tuple:
        """The configured renames, as (old, new) pairs, that apply on this forge."""
        ...

    def target_visibility(self, info, repo, configuration) -> bool: ...

    def writer_permission(self, req, info, *, root, cfg, checkout) -> tuple[str, str | None]:
        """Return a deterministic refusal and an optional uncertainty warning."""
        ...


def read_only(info, repo):
    return (isinstance(info, dict) and info.get("full_name") == repo
            and (info.get("archived") is True or info.get("mirror") is True))


class GitHub:
    apply = False
    associations = True
    bound_links = False
    bound_review = False
    branch_refs = False
    controller_hold = False
    review_ci = True
    check_runs = True
    cli_transport = True
    combined_status = False
    comment_approvals = True
    compare_merge_base = True
    dismissed_flag = False
    github_publication = True
    green_landing = False
    inline_protection = False
    job_token = False
    json_writes = False
    legacy_origin = True
    local_trust = False
    mergeable_state = True
    namespaced_events = False
    native_landing = False
    nested_comments = False
    numeric_labels = False
    timeline_labels = False
    queue = True
    result_urls = True
    short_page_terminal = True
    synthetic_node = False
    title_drafts = False
    title_recheck = True
    whole_comments = False
    review_states = frozenset({"APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED", "PENDING"})
    not_foreign = ""
    name = "github"
    page_size = 100
    page_query = "per_page=100"
    commit_endpoint = "commits"

    def event_repo(self, repo):
        return repo

    def workflow_event(self, row):
        return row.get("event")

    def workflow_state(self, row):
        return row.get("status"), row.get("conclusion")

    def required(self, name, contexts):
        return name in contexts

    def close_superseded(self, api, comments, path, reason):
        api(comments, '-X', 'POST', '--input', '-', payload={'body': reason})
        api(path, '-X', 'PATCH', '-f', 'state=closed')

    def branch_head(self, api, repo, branch):
        return (api(f"repos/{repo}/commits/{branch}") or {}).get("sha")

    def accepts_client(self, api):
        from .pr_preflight import ForgejoAPI
        return not isinstance(api, ForgejoAPI)

    def repository_aliases(self, configured):
        return tuple(configured)

    def target_visibility(self, info, repo, configuration):
        if isinstance(info, dict) and info.get("full_name", repo) != repo:
            raise publication_text.Refused("publication refused: target visibility unreadable")
        visibility = info.get("visibility") if isinstance(info, dict) else None
        if not isinstance(visibility, str) or visibility not in {"public", "private", "internal"}:
            raise publication_text.Refused("publication refused: target visibility unreadable")
        return visibility == "public"

    def writer_permission(self, req, info, *, root, cfg, checkout):
        # The metadata reader is already the writer. Only an explicit denial
        # on the exact repository is conclusive.
        if isinstance(info, dict) and info.get("full_name") == req.repo:
            permissions = info.get("permissions")
            if isinstance(permissions, dict) and permissions.get("push") is False:
                return "target repository denies push permission", None
        self.target_visibility(info, req.repo, cfg)
        return "", None


class _TargetMismatch(Exception):
    pass


def _writer_target(req, root, cfg, checkout):
    """Read as the job, without borrowing the controller's token or resolving unrelated secrets."""
    from tempfile import TemporaryDirectory
    from . import credentials, forge_lifecycle, job_forgejo_auth
    from .deployment_values import FORGE_KEYS
    from .forgejo import parse_remote
    from .pr_preflight import git

    if not checkout:
        raise ValueError("no checkout")
    # An ambient controller URL or alias must never redirect a job credential.
    env = {key: value for key, value in cfg.env.items()
           if key in (*FORGE_KEYS["URL"], *FORGE_KEYS["HOST_ALIASES"])}
    rec = dict(forge="forgejo", repo=req.repo, workspace=str(checkout))
    writer = forge_lifecycle.api(rec, None, environ=env)
    origin = parse_remote(git(checkout, "remote", "get-url", "origin"))
    urls = git(checkout, "remote", "get-url", "--push", "--all", "origin").splitlines()
    push = parse_remote(urls[0]) if len(urls) == 1 else None
    if (not origin or not push or origin[0].lower() in ("github.com", "www.github.com")
            or origin[0].lower() not in writer.origin_hosts
            or push[0].lower() != origin[0].lower()
            or origin[1:] != push[1:] or "/".join(origin[1:]) != req.repo):
        raise _TargetMismatch("publication origin or push URL does not match the Forgejo target")

    # Explicit job deliveries replace legacy auth at launch, even on failure.
    rows = [row for row in cfg.credentials if "jobs" in row["to"]
            and row["name"] in ("SHANTY_FORGE_TOKEN", "SHANTY_FORGE_TOKEN_FILE")]
    with TemporaryDirectory(prefix="shantytown-credentials-") as home:
        if rows:
            env.update(credentials.materialize(credentials.resolve_rows(rows, "jobs"), home))
        else:
            resolved = job_forgejo_auth.environment(root, rec, environ={**os.environ, **cfg.env})
            env.update({k: resolved[k] for k in job_forgejo_auth.AUTH_KEYS if k in resolved})
        return publication_text.read_target(writer, req.repo, forge=req.forge)


class Forgejo:
    apply = True
    associations = False
    bound_links = True
    bound_review = True
    branch_refs = True
    controller_hold = True
    review_ci = False
    check_runs = False
    cli_transport = False
    combined_status = True
    comment_approvals = False
    compare_merge_base = False
    dismissed_flag = True
    github_publication = False
    green_landing = True
    inline_protection = True
    job_token = True
    json_writes = True
    legacy_origin = False
    local_trust = True
    mergeable_state = False
    namespaced_events = True
    native_landing = True
    nested_comments = True
    numeric_labels = True
    timeline_labels = True
    queue = False
    result_urls = False
    short_page_terminal = False
    synthetic_node = True
    title_drafts = True
    title_recheck = False
    whole_comments = True
    review_states = frozenset({"APPROVED", "REQUEST_CHANGES", "COMMENT", "PENDING", "REQUEST_REVIEW"})
    # Regex guard: the same owner/repo written as a GitHub URL is another PR.
    not_foreign = r"(?<!github\.com/)"
    name = "forgejo"
    page_size = 50
    page_query = "limit=50"
    commit_endpoint = "git/commits"

    def event_repo(self, repo):
        return f"{self.name}:{repo}"

    def workflow_event(self, row):
        # Legacy event can report push for a scheduled run. Fall back only
        # when the native field is absent, never when it is malformed.
        return row.get("trigger_event", row.get("event"))

    def workflow_state(self, row):
        state = row.get("status")
        if state in ("success", "failure", "cancelled", "skipped"):
            return "completed", state
        return ("in_progress" if state == "running" else state), row.get("conclusion")

    def required(self, name, contexts):
        return any(fnmatch.fnmatchcase(name, pattern) for pattern in contexts)

    def close_superseded(self, api, comments, path, reason):
        api(comments, {'body': reason}, method='POST')
        api(path, {'state': 'closed'}, method='PATCH')

    def branch_head(self, api, repo, branch):
        return ((api(f"repos/{repo}/branches/{branch}") or {}).get("commit") or {}).get("id")

    def accepts_client(self, api):
        from .pr_preflight import github
        return api is not github

    def repository_aliases(self, configured):
        # Configured renames name GitHub repositories. The same name here is another one.
        return ()

    def target_visibility(self, info, repo, configuration):
        if (not isinstance(info, dict) or info.get("full_name") != repo
                or type(info.get("private")) is not bool
                or type(info.get("internal")) is not bool):
            raise publication_text.Refused("publication refused: target visibility unreadable")
        if "visibility" in info and info["visibility"] != (
                "private" if info["private"] else "internal" if info["internal"] else "public"):
            raise publication_text.Refused("publication refused: target visibility unreadable")
        if info["private"] or info["internal"]:
            return False
        # A Forgejo instance is usually on a LAN host, where "public" means
        # visible inside the estate. Treating that flag as world-public refused
        # an internal repository's commit for carrying a tracker id. Only a
        # deployment declaration proves a Forgejo repository is world-public.
        cfg = configuration if configuration is not None else publication_text.policy()
        return repo.lower() in cfg.publication_public_forgejo_repos

    def writer_permission(self, req, info, *, root, cfg, checkout):
        from .ephemeral import Refused
        self.target_visibility(info, req.repo, cfg)
        try:
            target = _writer_target(req, root, cfg, checkout or req.checkout)
        except _TargetMismatch as error:
            return str(error), None
        except publication_text.Refused as error:
            return "", str(error).removeprefix("publication refused: ") + " (writer readiness UNKNOWN)"
        except (OSError, ValueError, RuntimeError, Refused, subprocess.SubprocessError):
            return "", "Forgejo writer readiness UNKNOWN"
        self.target_visibility(target, req.repo, cfg)
        if info.get("id") is not None and target.get("id") != info["id"]:
            return "", "publication target identity UNKNOWN"
        if read_only(target, req.repo):
            return "target repository is archived or a read-only mirror", None
        permissions = target.get("permissions")
        if not isinstance(permissions, dict) or type(permissions.get("push")) is not bool:
            return "", "publication writer push permission UNKNOWN"
        if not permissions["push"]:
            return "target repository denies push permission", None
        return "", None


_PROVIDERS: dict[str, PublicationProvider] = {p.name: p for p in (GitHub(), Forgejo())}
SUPPORTED = tuple(_PROVIDERS)
DEFAULT = GitHub.name
SELF_HOSTED = Forgejo.name


def lookup(forge) -> PublicationProvider | None:
    """Use at admission boundaries that own their refusal type or UNKNOWN result."""
    return _PROVIDERS.get(forge) if isinstance(forge, str) else None


def provider_for(forge: str) -> PublicationProvider:
    provider = lookup(forge)
    if provider is None:
        raise publication_text.Refused("publication refused: target forge mismatch (unsupported forge)")
    return provider


def for_record(record) -> PublicationProvider:
    """Only an omitted field gets the legacy default. Never coerce a bad value."""
    return provider_for(record.get("forge", DEFAULT))


def for_repo(repo, token_repos):
    return provider_for(Forgejo.name if repo in token_repos else DEFAULT)


def from_host(host):
    from .forgejo import GITHUB_HOSTS
    return provider_for(DEFAULT if host.lower() in GITHUB_HOSTS else Forgejo.name)


def for_client(api):
    from .pr_preflight import ForgejoAPI
    return provider_for(Forgejo.name if isinstance(api, ForgejoAPI) else DEFAULT)


def origin_client(host):
    from .pr_preflight import ForgejoAPI, github
    from .forgejo import GITHUB_HOSTS
    return github if host in GITHUB_HOSTS else ForgejoAPI(host)
