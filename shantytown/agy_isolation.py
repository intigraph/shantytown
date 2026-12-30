"""Offline qualification only. No dispatcher or standing session selects this."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile

from . import agy, agy_usage

_FLAGS = ("--disable-memory", "--no-server")
_INVALID = "--st-unknown-isolation-control"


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
        native = agy.native_settings_path(settings)
        if (not native.is_absolute() or native.resolve(strict=True) != native
                or native.read_bytes() != (json.dumps({"useG1Credits": False}) + "\n").encode()):
            raise ValueError("unexpected agy launch settings")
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


def require_quota(root, model):
    if why := agy_usage.ephemeral_refusal(root, model):
        raise ValueError(why)


@contextmanager
def interactive(root, card, *, binary):
    """Yield argv, cwd and replacement env for one synthetic ephemeral pane."""
    from . import ephemeral, task_attribution
    from .harness import _bound_job, get

    root = Path(root).resolve()
    if (card.harness != "agy" or not ephemeral.is_ephemeral_name(card.name)
            or not card.workspace or card.dangerous or card.harness_options not in (None, {})):
        raise ValueError("expected a local ephemeral agy card without overrides")
    record = ephemeral.read(root, card.name)
    workspace = Path(card.workspace)
    if (not _bound_job(record, card.name, "agy") or record.get("uid_binding")
            or record.get("result") is not None or record.get("model") != card.model
            or record.get("workspace") != str(workspace)
            or workspace.resolve(strict=True) != workspace):
        raise ValueError("expected a bound local agy job")
    settings = root / "settings" / get("agy").agent_settings_name(card.name)
    for rel in ephemeral.KIT_FILES:
        path = workspace / rel
        if (path.resolve(strict=True) != path or not path.is_file()
                or hashlib.sha256(path.read_bytes()).hexdigest()
                != record.get("kit_files_sha256", {}).get(rel)):
            raise ValueError("missing or changed provisioned agy kit")
    hooks = workspace / ".agents/hooks.json"
    if (hooks.resolve(strict=True) != hooks or settings.resolve(strict=True) != settings
            or not agy.canonical(settings.read_text())
            or hooks.read_text() != json.dumps(
                {agy.HOOK_NAME: agy.projected_hooks(settings)}, indent=2) + "\n"):
        raise ValueError("expected only projected agy hooks")
    argv = candidate_argv(binary, card.model, settings=settings)
    with tempfile.TemporaryDirectory(prefix="agy-pane-") as tmp:
        env = agy.review_environment(Path(tmp), "/usr/bin:/bin")
        env.update(task_attribution.environment(card, root))
        env.update(SHANTY_AGENT=card.name, SHANTY_ROOT=str(root), SHANTY_MODEL=card.model,
                   SHANTY_AGY_RECEIPT=str(agy.receipt_path(root, card.name)),
                   BOBBIN_ROLE=card.role, ST_ROLES=",".join(card.effective_roles()),
                   BEADS_ACTOR=card.name, SEEDS_ACTOR=card.name)
        if card.reports_to:
            env["ST_REPORTS_TO"] = card.reports_to
        if card.domain:
            env["ST_ROLE_DOMAIN"] = card.domain
        require_quota(root, card.model)
        yield argv, workspace, env
