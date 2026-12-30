"""Offline qualification only. No dispatcher or standing session selects this."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import tempfile
import time

from . import agy, agy_usage

_FLAGS = ("--disable-memory", "--no-server")
_INVALID = "--st-unknown-isolation-control"


def _native_settings(settings):
    native = agy.native_settings_path(settings)
    if (not native.is_absolute() or native.resolve(strict=True) != native
            or native.read_bytes() != (json.dumps({"useG1Credits": False}) + "\n").encode()):
        raise ValueError("unexpected agy launch settings")
    return native


def candidate_argv(binary, model, *, settings=None):
    """Construct a closed argument list and check the parser against an invalid pair.

    Even a successful control says nothing about effective memory or server state.
    """
    binary = Path(binary)
    if (not binary.is_absolute() or binary.resolve(strict=True) != binary
            or not binary.is_file() or not isinstance(model, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", model)):
        raise ValueError("expected a pinned local agy executable and explicit model")
    argv = [str(binary), *_FLAGS, "--sandbox", "--model", model]
    if settings is None:
        argv += ["--print=", "--input-format", "stream-json", "--output-format",
                 "stream-json", "--disable-slash-commands", "--settings", '{"useG1Credits":false}']
    else:
        native = _native_settings(settings)
        argv += ["--settings", str(native)]

    # Never probe with the launch HOME, workspace, stdin or job identity.
    with tempfile.TemporaryDirectory(prefix="agy-parser-") as tmp:
        env = agy.review_environment(Path(tmp), "/usr/bin:/bin")

        def probe(args):
            return subprocess.run(args, cwd=tmp, env=env, stdin=subprocess.DEVNULL,
                                  capture_output=True, timeout=5)

        version = probe([str(binary), "--version"])
        if version.returncode or version.stdout.strip() != b"1.6.4" or version.stderr:
            raise ValueError("unsupported agy version")

        def diagnostic(args):
            result = probe([*args, _INVALID])
            if result.returncode != 2 or result.stdout:
                raise ValueError("agy isolation flags unsupported or unproved")
            return result.stderr

        # A last-error-only parser could hide an unsupported isolation switch.
        # Require the complete ordered list and identical usage bytes in both modes.
        first = _INVALID + "-first"
        prefix = b"flags provided but not defined: "
        last = _INVALID[1:].encode() + b"\n"
        pair = prefix + first[1:].encode() + b" " + last
        control = diagnostic([str(binary), first])
        usage = control[len(pair):]
        if (not control.startswith(pair) or not usage.startswith(b"Usage of agy:\n  --")
                or not usage.endswith(b"\n") or diagnostic(argv) != prefix + last + usage):
            raise ValueError("agy isolation flags unsupported or unproved")
    return argv


def require_quota(root, model, binary, env):
    # The default reader resolves agy on PATH and sees the caller's quota.
    def probe(argv, **kwargs):
        return subprocess.run([binary, *argv[1:]], env=env, cwd=env["HOME"],
                              stdin=subprocess.DEVNULL, **kwargs)

    why, recheck = agy_usage.probe_quota(root, model, run=probe)
    if why:
        raise ValueError(why)
    return recheck


def worker_identity(record, card):
    from . import ephemeral

    identity = ephemeral.card_for(record, unattended=False)
    if (card.role != identity["role"] or tuple(card.effective_roles()) != tuple(identity["roles"])
            or card.reports_to != identity["reports_to"] or card.domain is not None
            or card.host != identity.get("host")):
        raise ValueError("unexpected agy job identity")
    return identity


def _pane_binding(root, card):
    from . import ephemeral, job_tools
    from .harness import _bound_job

    if (card.harness != "agy" or not ephemeral.is_ephemeral_name(card.name)
            or not card.workspace or card.dangerous or card.harness_options not in (None, {})):
        raise ValueError("expected a local ephemeral agy card without overrides")
    record = ephemeral.read(root, card.name)
    workspace = Path(card.workspace)
    if (not _bound_job(record, card.name, "agy") or record.get("uid_binding")
            or not ephemeral.record_is_job(record, *ephemeral.JOBS)
            or not record.get("administrator") or type(record.get("identity_version")) is not int
            or record["identity_version"] != 1
            or not math.isfinite(record.get("deadline", 0)) or record.get("deadline", 0) <= time.time()
            or record.get("result") is not None or record.get("model") != card.model
            or record.get("workspace") != str(workspace)
            or workspace.resolve(strict=True) != workspace):
        raise ValueError("expected a bound local agy job")
    identity = worker_identity(record, card)
    if job_tools.selected(root, card.name) is None:
        raise ValueError("missing agy job policy")
    settings = job_tools.settings_target(root, card)
    if (settings.resolve() != settings or not settings.is_file()
            or hashlib.sha256(settings.read_bytes()).hexdigest() != record.get("agy_settings_sha256")):
        raise ValueError("missing or changed agy job settings")
    for rel in ephemeral.KIT_FILES:
        path = workspace / rel
        if (path.resolve(strict=True) != path or not path.is_file()
                or hashlib.sha256(path.read_bytes()).hexdigest()
                != record.get("kit_files_sha256", {}).get(rel)):
            raise ValueError("missing or changed provisioned agy kit")
    hooks = workspace / ".agents/hooks.json"
    if hooks.read_bytes() != (json.dumps(
            {agy.HOOK_NAME: agy.projected_hooks(settings)}, indent=2) + "\n").encode():
        raise ValueError("expected only projected agy hooks")
    return record, identity, settings


@contextmanager
def interactive(root, card, *, binary, source_home=None):
    """Yield argv, cwd and replacement env for one synthetic ephemeral pane."""
    from . import agy_auth, job_tools, task_attribution

    root = Path(root).resolve()
    binding = _pane_binding(root, card)
    record, identity, settings = binding
    argv = candidate_argv(binary, card.model, settings=settings)
    if _pane_binding(root, card) != binding:
        raise ValueError("agy job binding changed during qualification")
    _native_settings(settings)
    home = (tempfile.TemporaryDirectory(prefix="agy-pane-") if source_home is None
            else agy_auth.isolated_home(root, card, mode="pane", source_home=source_home))
    with home as tmp:
        env = agy.review_environment(Path(tmp), "/usr/bin:/bin")
        snapshot = agy_auth.staged_token(tmp) if source_home is not None else None
        recheck = require_quota(root, card.model, argv[0], env)
        if snapshot is not None:
            agy_auth.revalidate(root, card, "pane", tmp, snapshot)
        env.update(task_attribution.environment(card, root))
        spec = job_tools._selected(record, card.name)
        env["AGY_ISOLATED_PANE"] = "1"
        env["AGY_ISOLATED_READ_POLICY"] = json.dumps({
            "workspace": record["workspace"], "agent": card.name,
            "tools": spec["mcp_tools"],
            "kit_hash": record["kit_files_sha256"][".agents/mcp_config.json"],
        })
        env.update(SHANTY_AGENT=card.name, SHANTY_ROOT=str(root), SHANTY_MODEL=card.model,
                   SHANTY_AGY_RECEIPT=str(agy.receipt_path(root, card.name)),
                   BOBBIN_ROLE=identity["role"], ST_ROLES=",".join(identity["roles"]),
                   ST_REPORTS_TO=identity["reports_to"],
                   BEADS_ACTOR=card.name, SEEDS_ACTOR=card.name)
        # Recheck after staging and capture routing, before handing off the HOME.
        if _pane_binding(root, card) != binding:
            raise ValueError("agy job binding changed during qualification")
        _native_settings(settings)
        if why := recheck():
            raise ValueError(why)
        yield argv, Path(record["workspace"]), env
