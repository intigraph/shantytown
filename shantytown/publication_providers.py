"""Forge-specific client, visibility and writer checks for publication.

# arming: library -- selected by publication guards and spawn preflight.
"""
import os
import subprocess
from typing import Protocol

from . import publication_text
from .ephemeral import Refused


class PublicationProvider(Protocol):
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


class _TargetMismatch(Refused):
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


_PROVIDERS: dict[str, PublicationProvider] = {"github": GitHub(), "forgejo": Forgejo()}


def provider_for(forge: str) -> PublicationProvider:
    if isinstance(forge, str) and forge in _PROVIDERS:
        return _PROVIDERS[forge]
    raise publication_text.Refused("publication refused: target forge mismatch (unsupported forge)")
