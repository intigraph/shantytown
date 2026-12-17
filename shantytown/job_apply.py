"""Run the manual dispatcher for one frozen, protected deployment request."""
from __future__ import annotations

import os
from pathlib import Path
import re
import stat
import subprocess
from urllib.parse import urlsplit

from . import ephemeral as eph, job_launch
from .actor_identity import IdentityError

_TOKEN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_STOP = re.compile(r"DEPLOY_HELD|\bREFUSED\b|operator hold|policy denied|UNSIGNED|shuttle .* failed", re.I)


def validate_scope(req):
    if (not req.repo or req.pr is not None or req.checkout is not None
            or not re.fullmatch("[0-9a-f]{40}", req.head or "") or req.head == "0" * 40):
        raise eph.Refused("apply needs --repo and --ref <merged main SHA>, without --pr or --checkout")
    tags = (req.tags or "").split(",")
    if (not _TOKEN.fullmatch(req.limit or "") or req.limit in ("all", "ungrouped")
            or len(tags) > 32 or any(not _TOKEN.fullmatch(t) or t in ("all", "always", "tagged", "untagged")
                                     for t in tags)):
        raise eph.Refused("apply needs one --limit group and explicit --tags")


def require_merged(req, api):
    if req.forge != "forgejo":
        raise eph.Refused("the apply dispatcher requires Forgejo")
    try:
        branch = api(f"repos/{req.repo}/branches/main")
        if branch["name"] == "main" and branch["commit"]["id"] == req.head:
            return
    except Exception:
        raise eph.Refused("merged main ref UNKNOWN") from None
    raise eph.Refused("--ref must be the current merged main SHA")


def validate_policy(spec):
    if spec["request"].get("job") != "apply" or not spec["environment"].get("PATH"):
        raise IdentityError("invalid apply job or missing deployment PATH")
    policy = spec["apply"]
    paths = {"dispatcher", "lock_dir", "preflight_repo"}
    required = paths | {"identity", "forge_url", "guard", "verify"}
    if (not isinstance(policy, dict) or set(policy) not in (required, required | {"stage"})
            or policy["identity"] != "scoped" or spec["review"] is not None):
        raise IdentityError("apply requires a scoped policy; return legacy/bootstrap plays to the lead")
    for field in paths:
        value = policy[field]
        if not isinstance(value, str) or not Path(value).is_absolute() or ".." in Path(value).parts:
            raise IdentityError("invalid apply path")
    if Path(policy["dispatcher"]).parts[-2:] != ("scripts", "ansible-apply-dispatch.sh"):
        raise IdentityError("expected the manual apply dispatcher")
    try:
        url = urlsplit(policy["forge_url"])
    except (TypeError, ValueError, AttributeError) as error:
        raise IdentityError("invalid apply forge") from error
    if url.scheme not in ("http", "https") or not url.hostname or url.username or url.query or url.fragment:
        raise IdentityError("invalid apply forge")
    for field in ("guard", "verify", "stage"):
        if field not in policy:
            continue
        argv = policy[field]
        if (not isinstance(argv, list) or not argv or len(argv) > 64
                or any(not isinstance(a, str) or not a or "\0" in a for a in argv)
                or not Path(argv[0]).is_absolute()):
            raise IdentityError("invalid apply command")
    try:
        eph.validate(eph.Request(**spec["request"]))
    except (eph.Refused, TypeError, AttributeError) as error:
        raise IdentityError("invalid frozen apply request") from error


def run(spec, invoke=subprocess.run):
    validate_policy(spec)
    policy, req = spec["apply"], spec["request"]
    home = Path(spec["home"])
    key = home / ".config/shuttle/keys" / (spec["principal"] + ".pk8")
    job_launch.protected(policy["dispatcher"])
    for field in ("guard", "stage", "verify"):
        if field in policy:
            job_launch.protected(policy[field][0])
    if not Path(policy["lock_dir"]).is_dir():
        raise eph.Refused("shared dispatcher locks unavailable")
    # Inherited dispatcher overrides could switch the repo, lock namespace or agent.
    env = dict(HOME=str(home), PATH=spec["environment"]["PATH"], ST_AGENT=spec["principal"],
               APPLY_REPO=req["repo"], FORGE_URL=policy["forge_url"],
               APPLY_LOCK_DIR=policy["lock_dir"], APPLY_PREFLIGHT_REPO=policy["preflight_repo"])
    scope = ["--limit", req["limit"], "--tags", req["tags"], "--ref", req["head"], "--identity", "scoped"]

    def call(label, argv, timeout=120):
        try:
            result = invoke(argv, env=env, cwd=home, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError, UnicodeError) as error:
            raise eph.Refused(f"{label} outcome UNKNOWN ({type(error).__name__})") from None
        stop = _STOP.search(result.stdout + "\n" + result.stderr)
        if result.returncode or stop:
            reason = stop.group() if stop else f"exit {result.returncode}"
            raise eph.Refused(f"{label} stopped ({reason})")
        return result.stdout.strip()

    def guard():
        try:
            info = key.lstat()
        except OSError:
            raise eph.Refused("MISSING per-job Shuttle key") from None
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != spec["uid"] or not info.st_size
                or info.st_mode & 0o077 or not os.access(key, os.R_OK)):
            raise eph.Refused("per-job Shuttle key unproved")
        call("scope and hold check", policy["guard"] + scope)

    # An interrupted dispatch may already have changed the target. Never resume it.
    with (home / ".apply-started").open("x"):
        pass
    guard()
    before = call("before probe", policy["verify"])
    if not before:
        raise eph.Refused("before probe returned no evidence")
    print(f"before: {before[:300]}", flush=True)
    if "stage" in policy:
        call("stage", policy["stage"], 3600)
        guard()
    for label, flag in (("rehearsal", "--dry-run"), ("apply", "--confirm")):
        if label == "apply":
            guard()
        call(label, [policy["dispatcher"], *scope, flag], 10800)
        print(f"{label} succeeded", flush=True)
    after = call("verify", policy["verify"])
    if not after:
        raise eph.Refused("verify returned no evidence")
    return (f"{req['repo']} {req['head']} {req['limit']}/{req['tags']} "
            f"scoped rehearsal and apply passed, verified {before[:300]} -> {after[:300]}")


def execute():
    try:
        bound = job_launch.local_job()
        if not bound or bound[0]["request"]["job"] != "apply":
            raise IdentityError("protected apply job required")
        print(run(bound[0]))
        return True
    except (IdentityError, eph.Refused) as error:
        print(f"blocked: {error}")
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"blocked: apply outcome UNKNOWN ({type(error).__name__})")
    return False
