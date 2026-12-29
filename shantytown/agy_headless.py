"""Opt-in stream adapter for an already admitted, provisioned agy review.

No dispatch, credentials or model defaults. The caller supplies the trusted
executable. The ordinary spawn report remains the only terminal authority.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

from .agy_read_guard import fingerprint, unique
from . import cli, config, ephemeral as eph, job_launch, job_tools, publication_providers


def _binding(root, name):
    rec = eph.read(root, name)
    if (not eph.record_is_job(rec, "review") or rec["name"] != name
            or rec.get("state") != eph.LIVE or rec.get("result") is not None
            or rec.get("harness") != "agy" or rec.get("uid_binding")
            or not rec.get("model") or rec.get("deadline", 0) <= time.time()
            or os.environ.get("SHANTY_AGENT") != name
            or rec.get("workspace") != str(Path.cwd())):
        raise ValueError("expected this live agy review in its bound workspace")
    cfg, error = config.load_or_default(root)
    if error or job_launch.local_job():
        raise ValueError("requires the ordinary ephemeral ledger report path")
    args = SimpleNamespace(root=root)
    policy = cfg.ephemeral
    actor = cli._spawn_actor(require_verified=policy.require_verified_identity)
    inside = cli._spawn_inside(args, principal=actor if policy.require_verified_identity else None)
    if cli._report_identity(args, policy, actor, inside) != name:
        raise ValueError("review principal mismatch")
    target = {key: rec.get(key) for key in ("name", "forge", "repo", "pr", "head")}
    if (not eph._REPO.fullmatch(target["repo"] or "") or type(target["pr"]) is not int
            or target["pr"] < 1 or not eph._SHA.fullmatch(target["head"] or "")):
        raise ValueError("missing review target or exact head")
    if (publication_providers.for_record(rec).bound_review
            and eph.review_target(root, name) != target):
        raise ValueError("review target changed since launch")
    spec = job_tools.selected(root, name)
    if spec is None or spec["skills"] or spec["claude_ai_connectors"]:
        raise ValueError("expected a verified MCP-only JobSpec")
    # Native server names alone cannot prove the transport or constrain methods.
    for rel in eph.KIT_FILES:
        path = Path.cwd() / rel
        if (path.resolve() != path or not path.is_file()
                or hashlib.sha256(path.read_bytes()).hexdigest()
                != rec.get("kit_files_sha256", {}).get(rel)):
            raise ValueError("missing or changed provisioned agy kit")
    native = json.loads(Path(".agents/mcp_config.json").read_text(), object_pairs_hook=unique)["mcpServers"]
    servers = {}
    for server, fields in native.items():
        fields = dict(fields)
        if "url" in fields or "serverUrl" not in fields:
            raise ValueError("expected anonymous HTTP MCP")
        fields["url"] = fields.pop("serverUrl")
        servers[server] = fields
    job_tools.check_tool_selection(servers, spec)
    if not servers or not (set(servers) == set(spec["mcp_servers"]) == set(spec["mcp_tools"])
            == job_tools.anonymous_read_servers(servers, spec)):
        raise ValueError("requires explicit anonymous read tools on every server")
    selected = job_tools.filter_servers(servers, spec)
    job_tools.check_tool_selection(selected, spec)
    spec["mcp_tools"] = {
        server: sorted(set(spec["mcp_tools"][server]) & job_tools.QUIPU_READ_TOOLS)
        for server in selected
    }
    spec["kit_files_sha256"] = rec["kit_files_sha256"]
    spec["verdicts"] = eph.job_verdicts(rec, spec)
    return target, rec["model"], spec, cli._spawn_job_prompt(rec), rec["deadline"]


def _guard(home, tools):
    # Headless jobs need no shell, local file mutation or report tool. A denied
    # attempt invalidates even a subsequent SUCCESS that omits denied_actions.
    denied = home / "denied"
    command = shlex.join([sys.executable, "-I", str(Path(__file__).resolve().with_name(
        "agy_read_guard.py")), str(denied), str(Path.cwd()), json.dumps(tools)])
    config = home / ".gemini/config"
    config.mkdir(parents=True)
    hooks = {}
    for event in ("PreToolUse", "PostToolUse"):
        action = {"type": "command", "command": command + " " + event}
        hooks[event] = [{"matcher": ".*", "hooks": [action]}]
    (config / "hooks.json").write_text(json.dumps({"review": hooks}))
    return denied


def _terminal(raw, model, target, spec, reads):
    events = [json.loads(line, object_pairs_hook=unique)
              for line in raw.decode("utf-8").split("\n") if line.strip()]
    if (len(events) < 2 or any(not isinstance(e, dict) for e in events)
            or events[0].get("event") != "init" or events[-1].get("event") != "result"
            or any(e.get("error") or e.get("denied_actions") for e in events)
            or any(e.get("event") != "step_update" or not isinstance(e.get("step_update"), dict)
                   or not isinstance(e["step_update"].get("step_type"), str)
                   or e["step_update"]["step_type"] in ("error", "denied")
                   or e["step_update"].get("error") or e["step_update"].get("denied_actions")
                   for e in events[1:-1])):
        raise ValueError("expected one init and one final result")
    # A pre-hook allows an attempt. Only a matching successful post-hook
    # proves the read returned, even when the outer result says SUCCESS.
    expected = []
    seen = set()
    for event in events[1:-1]:
        step = event["step_update"]
        if step["step_type"] != "tool":
            if "toolCall" in step:
                raise ValueError("unexpected native tool activity")
            continue
        if set(step) != {"step_type", "toolCall"}:
            raise ValueError("unqualified tool step")
        call = step["toolCall"]
        try:
            digest = fingerprint(call, spec["mcp_tools"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("unverified native tool activity") from exc
        if call["id"] in seen:
            raise ValueError("duplicate native tool call")
        seen.add(call["id"])
        expected.extend([f"PreToolUse {digest}", f"PostToolUse {digest}"])
    if not expected or expected != reads:
        raise ValueError("unverified native tool activity")
    init, result = events[0].get("init"), events[-1].get("result")
    if (not isinstance(init, dict) or init.get("model") != model
            or not isinstance(result, dict) or result.get("status") != "SUCCESS"
            or result.get("denied_actions", []) != [] or result.get("error")
            or result.get("finished_reason") not in (None, "stop", "NO_TOOL_CALL")
            or not isinstance(result.get("response"), str)):
        raise ValueError("unproved agy completion")
    value = json.loads(result["response"], object_pairs_hook=unique)
    if (not isinstance(value, dict) or set(value) != {*target, "verdict", "summary"}
            or type(value["pr"]) is not int or any(value[k] != v for k, v in target.items())):
        raise ValueError("terminal review target mismatch")
    verdict, summary = value["verdict"], value["summary"]
    if (verdict not in ("approve", "request-changes", "blocked")
            or verdict not in spec.get("verdicts", eph.VERDICTS)
            or not isinstance(summary, str) or not summary.strip()
            or len(summary) > 1500 or "\0" in summary):
        raise ValueError("invalid review verdict or summary")
    return verdict, summary


def run(root, name, *, binary):
    """Run once from the job workspace. Never retry an uncertain report."""
    root = Path(root).resolve()
    binding = _binding(root, name)
    target, model, spec, brief, deadline = binding
    if not Path(binary).is_absolute():
        raise ValueError("expected a pinned executable path")
    choices = "|".join(v for v in ("approve", "request-changes", "blocked") if v in spec["verdicts"])
    contract = ("Return only JSON with these exact fields, replacing verdict and summary. "
                "Complete at least one approved MCP read. The adapter handles reporting.\n"
                + json.dumps(dict(target, verdict=choices,
                                  summary="nonempty review")) + "\n\n")
    message = {"event": "user", "message": {"content": contract + brief}}
    with tempfile.TemporaryDirectory(prefix="agy-review-") as tmp:
        denied = _guard(Path(tmp), spec["mcp_tools"])
        child = subprocess.run(
            [binary, "--print=", "--input-format", "stream-json", "--output-format", "stream-json",
             "--model", model, "--sandbox", "--disable-slash-commands",
             "--settings", '{"useG1Credits":false}'],
            cwd=Path.cwd(), env={"HOME": tmp, "PATH": "/usr/bin:/bin"},
            input=(json.dumps(message, ensure_ascii=False) + "\n").encode(),
            capture_output=True, timeout=min(840, deadline - time.time()))
        if child.returncode:
            raise ValueError("agy process failed")
        if denied.exists():
            raise ValueError("forbidden tool attempt")
        log = Path(tmp) / "reads"
        reads = log.read_text(encoding="ascii").splitlines() if log.exists() else []
        verdict, summary = _terminal(child.stdout, model, target, spec, reads)
    if _binding(root, name) != binding:
        raise ValueError("review binding changed during execution")
    status = cli.main(["--root", str(root), "agent", "spawn", "--report",
                       "--head", target["head"], "--verdict", verdict, "--summary=" + summary])
    saved = eph.read(root, name) or {}
    receipt = saved.get("result") or {}
    # The report authority can append its own signing and landing notes.
    recorded = (receipt.get("summary") or "").strip()
    if (status != cli.OK or receipt.get("cause") != "report" or receipt.get("verdict") != verdict
            or not (recorded == summary.strip() or recorded.startswith(summary.strip() + "\n\n"))
            or any(saved.get(key) != value for key, value in target.items())
            or (verdict != "blocked" and saved.get("reviewed_head") != target["head"])):
        raise ValueError("review report acceptance unproved")
    return receipt
