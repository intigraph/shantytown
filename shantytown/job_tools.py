"""Job-owned tool profiles; an absent JobSpec preserves the crew-compatible rail."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import tomllib
from dataclasses import replace

_FIELDS = {"mcp_servers", "skills", "claude_ai_connectors", "mcp_tools", "verdicts"}
# Review and merge gates key on these exact names (approve/request-changes sign a
# GateApproval, merged ends the queue), so those jobs may narrow but never rename.
LEGACY_VERDICTS = ("approve", "request-changes", "merged", "blocked", "done", "failed", "enqueued")
_GATED_JOBS = {"review", "merge"}
_RESERVED = {"budget", "model", "harness", "verdict", "trigger", "action", "actions",
             "prompt_template", "max_tool_calls"}
_NAME = re.compile(r"[A-Za-z0-9_-]+")
# [ephemeral.jobs.<job>.by_harness.<harness>] (aegis-j550, sattler ruling A):
# a whole JobSpec for one harness that replaces the job's table for that
# harness only. It is operator input; bind() resolves it away, so a bound
# JobSpec (and its hash) never carries it.
_BY_HARNESS = "by_harness"
_JOB_HARNESSES = ("claude", "codex", "agy", "opencode")
# Names the work item a job reads for, so the server's own read log can be
# joined to the job. It carries the item ID and nothing else.
TASK_HEADER = "X-Quipu-Task"
AGENT_HEADER = "X-Quipu-Agent"
_JOB_HEADERS = (TASK_HEADER, AGENT_HEADER)


def _names(value, field):
    if (not isinstance(value, list) or len(value) > 64
            or any(not isinstance(x, str) or not _NAME.fullmatch(x) for x in value)
            or len(set(value)) != len(value)):
        raise ValueError(f"{field} must be a bounded list of unique names")
    return list(value)


def validate_job_servers(value):
    """[ephemeral.job_servers.<name>]: job-only MCP definitions.

    Crew provisioning never renders these; a job receives one only when its
    profile selects it, copied into the bound JobSpec (and so into its hash).
    Each must qualify as an anonymous read endpoint at use (see
    anonymous_read_servers); a credential-bearing shape cannot be declared here.
    """
    if not isinstance(value, dict):
        raise ValueError("ephemeral.job_servers must be a table of server tables")
    result = {}
    for name, server in value.items():
        if not _NAME.fullmatch(str(name)) or not isinstance(server, dict):
            raise ValueError("ephemeral.job_servers entries must be named tables")
        for header in _JOB_HEADERS:
            if header.lower() in (_admitted_headers(server) or {}):
                raise ValueError(f"{header} is set by st for each job, not in ephemeral.job_servers")
        result[name] = json.loads(json.dumps(server))
    return result


def validate_specs(value, jobs, job_servers=None, *, resolved=False):
    if not isinstance(value, dict) or set(value) - set(jobs):
        raise ValueError("ephemeral.jobs must name only supported job types")
    job_servers = job_servers or {}
    result = {}
    for name, raw in value.items():
        if not isinstance(raw, dict):
            raise ValueError(f"ephemeral.jobs.{name} must be a table")
        overrides = None
        if _BY_HARNESS in raw and not resolved:
            raw = dict(raw)
            table = raw.pop(_BY_HARNESS)
            if not isinstance(table, dict) or set(table) - set(_JOB_HARNESSES):
                raise ValueError(f"ephemeral.jobs.{name}.by_harness must name only "
                                 f"harnesses {', '.join(_JOB_HARNESSES)}")
            overrides = {}
            for harness, sub in table.items():
                if not isinstance(sub, dict) or _BY_HARNESS in sub:
                    raise ValueError(f"ephemeral.jobs.{name}.by_harness.{harness} "
                                     "must be a JobSpec table without by_harness")
                overrides[harness] = validate_specs({name: sub}, jobs, job_servers)[name]
        if set(raw) & _RESERVED:
            raise ValueError("reserved JobSpec fields are not implemented yet")
        # server_defs is st's own binding output, never operator input.
        if set(raw) - _FIELDS - ({"server_defs"} if resolved else set()):
            raise ValueError("unknown JobSpec field")
        spec = {key: _names(raw.get(key, []), key) for key in ("mcp_servers", "skills")}
        connectors = raw.get("claude_ai_connectors", False)
        if type(connectors) is not bool:
            raise ValueError("claude_ai_connectors must be a boolean")
        spec["claude_ai_connectors"] = connectors
        tools = raw.get("mcp_tools", {})
        if not isinstance(tools, dict) or set(tools) - set(spec["mcp_servers"]):
            raise ValueError("mcp_tools must select only allowed servers")
        spec["mcp_tools"] = {server: _names(names, "mcp_tools") for server, names in tools.items()}
        if "verdicts" in raw:
            # Absent keeps the legacy enum (and the existing binding hash).
            verdicts = _names(raw["verdicts"], "verdicts")
            if not 1 <= len(verdicts) <= 16 or "blocked" not in verdicts:
                raise ValueError("verdicts must list 1-16 names including blocked")
            if "failed" in verdicts:
                raise ValueError("failed is recorded by st at teardown, not reported by a job")
            if name in _GATED_JOBS and set(verdicts) - set(LEGACY_VERDICTS):
                raise ValueError(f"{name} verdicts may only narrow the gated legacy names")
            spec["verdicts"] = verdicts
        defs = (raw.get("server_defs", {}) if resolved else
                {n: job_servers[n] for n in spec["mcp_servers"] if n in job_servers})
        if not isinstance(defs, dict) or set(defs) - set(spec["mcp_servers"]):
            raise ValueError("job server definitions must be selected servers")
        if defs:
            if set(defs) - anonymous_read_servers(defs, spec):
                raise ValueError("job-only servers must be anonymous read-only Quipu profiles "
                                 "with an explicit mcp_tools read subset")
            spec["server_defs"] = validate_job_servers(defs)
        if overrides is not None:
            spec[_BY_HARNESS] = overrides
        result[name] = spec
    return result


# aegis-j550 (sattler GO 2026-11-28): an opencode task job on the local model
# spent its whole budget reading startup rules through the crew kit's Quipu MCP
# (eph-task-989f42 timed out with the slim prompt delivered). Absent an operator
# [ephemeral.jobs.<job>] profile, these (job, harness) pairs bind a default
# profile: no MCP servers, no skills, no connectors. An operator profile for the
# job wins over this default; an operator by_harness.<harness> table wins over
# both (ruling A). Every other pair keeps the crew-compatible rail (None).
DEFAULT_SPECS = {
    ("task", "opencode"): {"mcp_servers": [], "skills": [], "claude_ai_connectors": False,
                           "mcp_tools": {}},
}


def bind(policy, job, harness=None):
    spec = getattr(policy, "jobs", {}).get(job)
    source = "job" if spec is not None else None
    if spec is not None and _BY_HARNESS in spec:
        overrides = spec[_BY_HARNESS]
        if harness in overrides:
            spec, source = overrides[harness], f"{_BY_HARNESS}.{harness}"
        else:
            spec = {k: v for k, v in spec.items() if k != _BY_HARNESS}
    if spec is None and (job, harness) in DEFAULT_SPECS:
        from .ephemeral import JOBS
        spec = validate_specs({job: DEFAULT_SPECS[(job, harness)]}, JOBS)[job]
        source = "default"
    if spec is None:
        return None
    resolved = json.loads(json.dumps(spec))
    digest = hashlib.sha256(json.dumps(resolved, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    # selected_by records which table chose the spec. It sits beside the hashed
    # resolved spec, so existing bindings keep their hash.
    return {"resolved": resolved, "sha256": digest, "selected_by": source}


def explicit_empty_kit(root, name):
    """True only when job `name` was bound to an operator by_harness override
    for its own harness that selects no MCP servers, and that binding still
    verifies. The launcher admits such a job with an empty kit (aegis-j550,
    sattler ruling); any other empty kit is a provisioning error (za4f D3)."""
    from . import ephemeral as eph
    rec = eph.read(root, name) if root and eph.is_ephemeral_name(name) else None
    if not isinstance(rec, dict) or not isinstance(rec.get("jobspec"), dict):
        return False
    if rec["jobspec"].get("selected_by") != f"{_BY_HARNESS}.{rec.get('harness')}":
        return False
    try:
        spec = selected(root, name)
    except ValueError:
        return False
    return spec is not None and spec["mcp_servers"] == []


def selected(root, name):
    from . import ephemeral as eph
    if not root or not isinstance(name, str) or not eph.is_ephemeral_name(name):
        return None
    return _selected(eph.read(root, name), name)


def _selected(rec, name):
    from . import ephemeral as eph
    if not rec or rec.get("jobspec") is None:
        return None
    bound = rec["jobspec"]
    if not isinstance(bound, dict):
        raise ValueError("job tool profile is malformed")
    spec = bound.get("resolved")
    if not isinstance(spec, dict):
        raise ValueError("job tool profile is malformed")
    parsed = validate_specs({rec["job"]: spec}, eph.JOBS, resolved=True)[rec["job"]]
    digest = hashlib.sha256(json.dumps(parsed, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if digest != bound.get("sha256"):
        raise ValueError("job tool profile hash mismatch")
    agent = name if (rec.get("name") == name and len(name) <= 64
                     and eph.record_is_job(rec, *eph.JOBS)) else None
    return _with_job_headers(parsed, rec.get("item"), agent, harness=rec.get("harness"))


def _with_job_headers(spec, item, agent=None, *, harness=None):
    """Keep per-job provenance out of the hashed profile and shared kit."""
    from .task_order import valid_task
    headers = {}
    if valid_task(item):
        headers[TASK_HEADER] = item
    if agent:
        headers[AGENT_HEADER] = agent
    if not spec.get("server_defs"):
        return spec
    defs = {}
    for name, server in spec["server_defs"].items():
        server = server.copy()
        if harness in ("claude", "codex"):
            # Each client reads only its native map. HTTP names compare
            # case-insensitively, so keep the native spelling on collisions.
            key, other = ("headers", "http_headers") if harness == "claude" else ("http_headers", "headers")
            merged = {}
            for fields in (server.pop(other, {}), server.pop(key, {}), headers):
                for field, value in fields.items():
                    merged[field.lower()] = (field, value)
            if merged:
                server[key] = dict(merged.values())
        elif headers:
            key = "http_headers" if "http_headers" in server and "headers" not in server else "headers"
            server[key] = {**server.get(key, {}), **headers}
        defs[name] = server
    return dict(spec, server_defs=defs)


_ADMITTED_FIELDS = {"url", "type", "headers", "http_headers", "enabled_tools",
                    "disabled_tools", "enabled", "startup_timeout_sec", "tool_timeout_sec"}


def _admitted_headers(server):
    merged = {}
    for key in ("headers", "http_headers"):
        fields = server.get(key, {})
        if not isinstance(fields, dict):
            return None
        merged.update({str(k).lower(): v for k, v in fields.items()})
    return merged


def _same_admitted_server(present, admitted):
    """True only for the job's own admitted definition after a prior pass.

    Harness rendering may rename headers -> http_headers and add inert
    transport controls; it never changes the endpoint or adds a credential
    field, helper or process, so those still refuse as a crew shadow.
    """
    if not isinstance(present, dict) or set(present) - _ADMITTED_FIELDS:
        return False
    if present.get("url") != admitted.get("url"):
        return False
    headers, expected = _admitted_headers(present), _admitted_headers(admitted)
    if headers is None or expected is None:
        return False
    # Older kits may lack provenance. Never adopt another job's attribution.
    for header in _JOB_HEADERS:
        if header.lower() not in headers:
            expected.pop(header.lower(), None)
    return headers == expected


def profile_brief(rec):
    """Show only the selected names. Endpoints, headers and command lines stay private."""
    spec = (rec.get("jobspec") or {}).get("resolved")
    if not spec or "mcp_servers" not in spec:
        return ""
    subsets = spec.get("mcp_tools", {})
    names = [name + ("[" + ", ".join(subsets[name]) + "]" if name in subsets else "")
             for name in spec["mcp_servers"]]
    summary = ", ".join(names) or "no MCP servers"
    if len(summary) > 512:
        summary = ", ".join(spec["mcp_servers"])[:480] + " (profile details omitted)"
    return ("Job MCP profile: " + summary + ". Runtime restrictions still apply. "
            "Report a missing required tool with the exact operation.\n")


def check_tool_selection(servers, spec):
    """Reject a profile conflict before projecting the job's narrower tool lists."""
    for name, server in servers.items():
        tools = spec["mcp_tools"].get(name, [])
        for key in ("enabled_tools", "disabled_tools"):
            values = server.get(key, [])
            if not isinstance(values, list) or not all(isinstance(t, str) for t in values):
                raise ValueError(f"Invalid {key} on MCP server: {name}")
        if (server.get("enabled", True) is not True
                or set(tools).intersection(server.get("disabled_tools", []))
                or ("enabled_tools" in server and not set(tools) <= set(server["enabled_tools"]))):
            raise ValueError(f"JobSpec conflicts with disabled MCP server or tools: {name}")
        if "enabled_tools" in server and not (set(server["enabled_tools"]) -
                                              set(server.get("disabled_tools", ()))):
            raise ValueError(f"No compatible enabled MCP tools on server: {name}")


def restrict_servers(servers, previous, spec):
    """Keep only constraints from the prior configuration, never its endpoints or credentials."""
    shared = previous.keys() & servers.keys()
    check_tool_selection({name: previous[name] for name in shared}, spec)
    check_tool_selection(servers, spec)
    result = dict(servers)
    for name in shared:
        old = previous[name]
        entry = result[name] = dict(servers[name])
        if "enabled_tools" in old:
            allowed = set(old["enabled_tools"])
            entry["enabled_tools"] = [tool for tool in entry.get("enabled_tools", old["enabled_tools"])
                                      if tool in allowed]
        if "disabled_tools" in old:
            entry["disabled_tools"] = sorted(set(entry.get("disabled_tools", ())) |
                                             set(old["disabled_tools"]))
    check_tool_selection(result, spec)
    return result


def filter_servers(servers, spec):
    if spec is None:
        return dict(servers)
    defs = spec.get("server_defs", {})
    # A second pass over an already-filtered kit (provision renders the filtered
    # manifest; Codex launch refilters the job-owned config) carries the job's
    # own admitted definition, not a crew server. Only that exact anonymous
    # endpoint passes; any other same-name server is a genuine shadow.
    shadowed = sorted(name for name in set(defs) & set(servers)
                      if not _same_admitted_server(servers[name], defs[name]))
    if shadowed:
        raise ValueError("job-only server names must not shadow crew servers: "
                         + ", ".join(shadowed))
    # A second filtering pass must not erase a compatible server's restrictions
    # when it reinstates the launch-bound headers. Check both inputs first.
    servers = {**servers, **restrict_servers(defs, servers, spec)}
    missing = set(spec["mcp_servers"]) - set(servers)
    if missing:
        raise ValueError("JobSpec MCP servers are not provisioned: " + ", ".join(sorted(missing)))
    chosen = {name: servers[name] for name in spec["mcp_servers"]}
    from urllib.parse import urlparse
    anonymous = anonymous_read_servers(chosen, spec)
    for name, server in chosen.items():
        host = (urlparse(server.get("url", "")).hostname or "").lower()
        if (name.lower().startswith("quipu") or host.split(".")[0].startswith("quipu")) and name not in anonymous:
            raise ValueError("job Quipu tools require an explicit anonymous read-only profile")
    return chosen


def filter_manifest(manifest, spec):
    if spec is None:
        return manifest
    missing = set(spec["skills"]) - set(manifest.skills)
    if missing:
        raise ValueError("JobSpec skills are not provisioned: " + ", ".join(sorted(missing)))
    return replace(manifest, mcp=filter_servers(manifest.mcp, spec),
                   skills={name: manifest.skills[name] for name in spec["skills"]})


def settings_target(root, card):
    base = Path(root) / "settings"
    if card.harness == "codex":
        return base / "codex" / f"agent-{card.name}" / "config.toml"
    if card.harness == "agy":
        # agy keeps a native launch-settings.json beside its canonical file, so
        # each job gets its own directory rather than sharing settings/.
        return base / "agy" / f"job-{card.name}" / "settings.json"
    if card.harness == "opencode":
        return base / "opencode" / f"job-{card.name}" / "opencode.json"
    return base / f"{card.name}.job.settings.json"


def _gate_hook(root, card, *, agy_task):
    import shlex
    import sys
    argv = [sys.executable, "-m", "shantytown.job_tools", "--root", str(root), "--job", card.name]
    if agy_task:
        argv.append("--agy-task")
    command = shlex.join(argv)
    return {"matcher": ".*" if agy_task else "mcp__.*", "hooks": [{"type": "command", "command": command, "timeout": 5}]}


def _ambient_opencode_mcp(card):
    """OpenCode merges global and project config into OPENCODE_CONFIG. The bridge
    names only servers it was told about as mcp__<server>__<tool>; a server from
    any other config would keep a raw tool name the gate never matches. So an
    MCP declaration anywhere else refuses (a false positive refuses, never opens)."""
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    places = [config_home / "opencode"]
    if card.workspace:
        places += [Path(card.workspace), Path(card.workspace) / ".opencode"]
    found = []
    for place in places:
        for name in ("opencode.json", "opencode.jsonc", "config.json"):
            path = place / name
            try:
                if path.is_file() and '"mcp"' in path.read_text():
                    found.append(str(path))
            except OSError:
                found.append(str(path))
    return found


def _require_agy_writable(rec):
    if rec.get("read_only", False) is not False:
        raise ValueError("read-only task protection is not enforceable on harness agy")


def _require_agy_task(rec, name):
    from . import ephemeral as eph
    if (not eph.record_is_job(rec, "task") or rec.get("name") != name
            or rec.get("harness") != "agy"):
        raise ValueError("agy task identity is unproved")


def prepare_settings(root, card, base, *, preview=False, source=None):
    from . import ephemeral as eph
    agy_task = False
    if card.harness == "agy" and eph.is_ephemeral_name(card.name):
        rec = eph.read(root, card.name) if root else None
        if not rec:
            raise ValueError("agy job record is missing")
        # A plain name cannot recover a damaged job kind, and saved cards
        # without a profile would otherwise fall through to base settings.
        _require_agy_writable(rec)
        agy_task = rec.get("job") == "task" or eph.is_job_name(card.name, "task")
        if agy_task:
            _require_agy_task(rec, card.name)
        spec = _selected(rec, card.name)
    else:
        spec = selected(root, card.name)
    if spec is None:
        return base
    # agy takes the Claude-shaped canonical file: its hook adapter (agy_hooks)
    # runs these PreToolUse hooks on every call_mcp_tool, translated to
    # mcp__<server>__<tool>, and denies on any refusal or adapter error. Its
    # server set is the workspace kit, which provisioning filters by this same
    # profile. OpenCode's bridge plugin runs the hooks in its own options and
    # throws (refusing the tool) on a deny or any hook failure.
    if card.harness not in ("claude", "codex", "agy", "opencode"):
        raise ValueError("job tool profile is not supported by this harness")
    from . import codex
    target = settings_target(root, card)
    if target.is_symlink() or target.parent.is_symlink():
        raise ValueError("job settings must not alias another settings artifact")
    if card.harness == "agy" and not card.workspace:
        raise ValueError("agy job tool profile requires the job workspace")
    if source is None:
        source = Path(base).read_text()
    if card.harness == "opencode":
        from .opencode import PLUGIN_NAME
        if (ambient := _ambient_opencode_mcp(card)):
            raise ValueError("OpenCode MCP is declared outside the job config: " + ", ".join(ambient))
        data = json.loads(source)
        # The kit comes from the workspace .mcp.json that provisioning wrote for
        # THIS job (already narrowed to the profile, credentials projected), never
        # from the shared role file, which holds no kit (aegis-j550, measured on
        # the worker host: every opencode job refused "not provisioned"). The pre-flight
        # compose runs before provisioning, so no kit yet means an empty kit;
        # the launch compose runs after it and must find every selected server.
        data["mcp"] = {}
        from .workspace_kit import mcp_path
        kit = mcp_path(card.workspace, card.name) if card.workspace else None
        if kit is not None and (kit.is_symlink() or kit.exists()):
            from .opencode import translate_servers
            from .provision import ProvisionError
            if kit.is_symlink() or not kit.is_file():
                raise ValueError("workspace .mcp.json is not a regular file")
            servers = json.loads(kit.read_text()).get("mcpServers", {})
            missing = set(spec["mcp_servers"]) - set(servers)
            if missing:
                raise ValueError("JobSpec MCP servers are not provisioned: " + ", ".join(sorted(missing)))
            try:
                data["mcp"] = translate_servers(
                    {"mcpServers": {name: servers[name] for name in spec["mcp_servers"]}})
            except ProvisionError as exc:
                raise ValueError(str(exc)) from None
        bridges = [p for p in data.get("plugin", []) if isinstance(p, list) and len(p) == 2
                   and str(p[0]).endswith(PLUGIN_NAME) and isinstance(p[1], dict)]
        if len(bridges) != 1:
            raise ValueError("OpenCode job config needs exactly one shantytown bridge")
        # sattler ruling 2026-11-27 (aegis-j550 c22): an ephemeral opencode job
        # runs unattended, the same posture as a claude job. Nobody answers an
        # "ask" in a job pane, so the job config allows; it stays bounded by
        # the JobSpec gate below and the job worktree. Only this per-job file
        # changes; the shared role file keeps its "ask" for crew agents.
        data["permission"] = {"*": "allow"}
        options = bridges[0][1]
        options["mcp_servers"] = sorted(data["mcp"])
        options.setdefault("hooks", {}).setdefault("PreToolUse", []).append(_gate_hook(root, card, agy_task=agy_task))
        body = json.dumps(data, indent=2) + "\n"
    elif card.harness == "codex":
        data = tomllib.loads(source)
        data["mcp_servers"] = filter_servers(data.get("mcp_servers", {}), spec)
        check_tool_selection(data["mcp_servers"], spec)
        # Filtering reinstates the bound definitions in manifest form, undoing
        # provisioning’s headers conversion just before Codex reads the file.
        from .provision import _codex_servers
        bound = {name: data["mcp_servers"][name] for name in spec.get("server_defs", {})}
        data["mcp_servers"].update(_codex_servers(bound))
        for name, tools in spec["mcp_tools"].items():
            data["mcp_servers"][name] = dict(data["mcp_servers"][name], enabled_tools=tools)
        check_tool_selection(data["mcp_servers"], spec)
        from .harness import merge_one_level
        body = codex.dumps(merge_one_level(data, codex.memory_settings()))
    else:
        data = json.loads(source)
        if card.harness == "claude":
            from .memory_lifecycle import disable_auto_memory
            disable_auto_memory(data)
        data["disableClaudeAiConnectors"] = not spec["claude_ai_connectors"]
        data["allowedMcpServers"] = [{"serverName": name} for name in spec["mcp_servers"]]
        # Exact allow rules are supplementary to the selected servers and their
        # native read-scoped credentials; they grant no new server authority.
        permissions = data.setdefault("permissions", {})
        permissions["allow"] = [rule for rule in permissions.get("allow", [])
                                if not str(rule).startswith("mcp__")] + [
            f"mcp__{server}__{tool}" for server, tools in spec["mcp_tools"].items() for tool in tools]
        hooks = data.setdefault("hooks", {})
        hooks.setdefault("PreToolUse", []).append(_gate_hook(root, card, agy_task=agy_task))
        body = json.dumps(data, sort_keys=True, indent=2) + "\n"
    if preview:
        return str(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink() or target.parent.is_symlink():
        raise ValueError("job settings must not alias another settings artifact")
    with tempfile.NamedTemporaryFile(mode="w", dir=target.parent, delete=False) as out:
        temporary = Path(out.name)
        try:
            out.write(body)
            out.close()
            os.chmod(temporary, 0o600)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
    if card.harness == "agy":
        # Point the workspace hook projection and the native launch file at this
        # job-owned canonical file; agy's SessionStart refuses a mismatch.
        # Record the hooks bytes written here (they replace provisioning's), or
        # the trust guard refuses st's own .agents/hooks.json (eph-task-ed2827).
        from .agy import project_hooks
        from .provision import _record_job_kit_file
        projection = project_hooks(card.workspace, str(target))
        _record_job_kit_file(card, root, Path(card.workspace), ".agents/hooks.json",
                             projection, agy_settings=body)
    if card.harness == "codex":
        # The job-owned config makes its directory the job's CODEX_HOME, so
        # the attended exec-policy rules st wrote at spawn (the exact per-PR
        # gh reads and the guarded report) must live there too, or every gh
        # read waits on an approval prompt nobody answers (za4f.2 probe
        # eph-review-4f9d3e). Only a job whose spawn recorded rules gets them;
        # this adds no permission beyond that same allowlist.
        from . import ephemeral as eph
        rec = eph.read(root, card.name)
        if rec and rec.get("codex_rules"):
            eph.write_codex_job_rules(rec, target.parent, unattended=False)
        from .harness import for_card
        for_card(card, root).provision(str(target), root, workspaces=(card.workspace,))
    return str(target)


def selected_settings(root, card, base):
    if selected(root, card.name) is None:
        return base
    if not card.harness:
        from .harness import name_for
        card = replace(card, harness=name_for(card, root))
    target = settings_target(root, card)
    return str(target) if target.is_file() else base


def _hide_tracked_skill(ws, path):
    """Hide a skill the repository itself tracks (za4f.2 camayoc probe).

    Only a directory whose every file is committed and unmodified qualifies:
    it is repository content, not personal state, so removing it from this
    job worktree loses nothing. The paths are marked skip-worktree first, so
    the deletion is invisible to status/add/commit and cannot be published
    by the job. An untracked, modified or ignored file keeps the refusal.
    """
    import shutil
    import subprocess
    rel = str(path.relative_to(ws))
    def git(*args):
        return subprocess.run(["git", "-C", str(ws), *args], capture_output=True,
                              text=True, timeout=30)
    listed = git("ls-files", "-z", "--", rel)
    files = [f for f in listed.stdout.split("\0") if f]
    if listed.returncode or not files:
        return False
    status = git("status", "--porcelain", "--ignored", "--untracked-files=all", "--", rel)
    if status.returncode or status.stdout.strip():
        return False
    on_disk = {str(f.relative_to(ws)) for f in path.rglob("*") if f.is_file() or f.is_symlink()}
    if on_disk - set(files):
        return False
    if git("update-index", "--skip-worktree", "--", *files).returncode:
        return False
    shutil.rmtree(path)
    return True


def prune_skills(workspace, spec):
    if spec is None:
        return
    ws = Path(workspace)
    for runtime in (".claude", ".agents"):
        directory = ws / runtime / "skills"
        if directory.is_symlink():
            raise ValueError("job skill directory must not be a symlink")
        if not directory.is_dir():
            continue
        for path in directory.iterdir():
            if path.name in spec["skills"]:
                continue
            if path.is_symlink():
                path.unlink()
            elif _hide_tracked_skill(ws, path):
                continue
            else:
                raise ValueError("unselected workspace skill is not a provisioned link")
    for name in spec["skills"]:
        if not (ws / ".claude" / "skills" / name / "SKILL.md").is_file():
            raise ValueError("selected job skill is not provisioned: " + name)


QUIPU_READ_TOOLS = {"quipu_query", "quipu_ask", "quipu_search", "quipu_graph_list"}


def anonymous_read_servers(servers, spec):
    """Explicit native Quipu reads need no bearer; never relax the crew rail.

    Operators must qualify the endpoint's anonymous-read/write-refusal policy.
    A writer tool, token field, helper, or stdio process is not this profile.
    """
    if spec is None:
        return set()
    approved = set()
    for name, tools in spec["mcp_tools"].items():
        server = servers.get(name, {})
        from urllib.parse import urlparse
        url = server.get("url", "")
        try:
            endpoint = urlparse(url)
            url_safe = (isinstance(url, str) and "$" not in url
                        and endpoint.scheme in {"http", "https"} and bool(endpoint.hostname)
                        and not any((endpoint.username, endpoint.password, endpoint.query, endpoint.fragment)))
        except (TypeError, ValueError, AttributeError):
            url_safe = False
        # This is an anonymous endpoint, not an extensible credential transport.
        # Unknown options (including env-backed headers/auth) cannot silently
        # flow into a native harness config. Only inert transport controls and
        # a narrow set of noncredential headers belong on this rail.
        safe_fields = {"url", "type", "headers", "http_headers", "enabled_tools",
                       "disabled_tools", "enabled", "startup_timeout_sec", "tool_timeout_sec"}
        safe_headers = {"accept", "content-type", "x-quipu-client", TASK_HEADER.lower()}
        bound = spec.get("server_defs", {}).get(name, {})
        agent = (_admitted_headers(bound) or {}).get(AGENT_HEADER.lower())
        if agent and (_admitted_headers(server) or {}).get(AGENT_HEADER.lower()) == agent:
            safe_headers.add(AGENT_HEADER.lower())
        header_maps = [server.get(key, {}) for key in ("headers", "http_headers")]
        headers_safe = all(isinstance(fields, dict) and
                           all(str(key).lower() in safe_headers and isinstance(value, str)
                               and "$" not in value for key, value in fields.items())
                           for fields in header_maps)
        if (tools and set(tools) <= QUIPU_READ_TOOLS and url_safe
                and not set(server) - safe_fields and headers_safe):
            approved.add(name)
    return approved


def tool_decision(root, name, payload, *, agy_task=False):
    """The per-tool guard denies outside the bound subset and never grants."""
    tool = payload.get("tool_name", "") if isinstance(payload, dict) else ""
    if agy_task:
        from . import agy_hooks, ephemeral as eph
        try:
            rec = eph.read(root, name)
            _require_agy_task(rec, name)
            _require_agy_writable(rec)
            spec = _selected(rec, name)
            if (spec is None or not isinstance(payload, dict)
                    or payload.get("hook_event_name") != "PreToolUse"
                    or not isinstance(payload.get("tool_input"), dict)
                    or not isinstance(tool, str)
                    or (tool not in agy_hooks.TOOLS.values() and not tool.startswith("mcp__"))):
                raise ValueError("unverified task action")
        except (OSError, ValueError, TypeError, KeyError, eph.Refused):
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": "AGY task mode or action is unproved."}}
    if isinstance(tool, str) and tool and not tool.startswith("mcp__"):
        return {}
    allowed = False
    try:
        if not agy_task:
            spec = selected(root, name)
        if spec is not None and isinstance(tool, str):
            for server in spec["mcp_servers"]:
                prefix = f"mcp__{server}__"
                if tool.startswith(prefix):
                    suffix = tool[len(prefix):]
                    allowed = bool(suffix) and (server not in spec["mcp_tools"]
                                                 or suffix in spec["mcp_tools"][server])
                    break
    except (OSError, ValueError, TypeError, KeyError):
        pass
    if allowed:
        return {}  # other hooks and ordinary permission rules still apply
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "MCP tool is outside this job's verified tool profile."}}


_MCP_LIMIT = 65536
# The adapter reads up to 1 Mi characters. JSON escaping can expand a
# character twelvefold, and edit translation retains both copies of the text.
# Allow headroom for the extra keys in lists of replacement chunks too.
_AGY_LIMIT = 32 * 1024 * 1024


def main():
    import argparse
    import sys
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--job", required=True)
    parser.add_argument("--agy-task", action="store_true")
    args = parser.parse_args()
    try:
        limit = _AGY_LIMIT if args.agy_task else _MCP_LIMIT
        raw = sys.stdin.read(limit + 1)
        payload = json.loads(raw) if len(raw) <= limit else None
        if (len(raw) > _MCP_LIMIT and isinstance(payload, dict)
                and str(payload.get("tool_name", "")).startswith("mcp__")):
            payload = None
    except (ValueError, OSError):
        payload = None
    print(json.dumps(tool_decision(args.root, args.job, payload, agy_task=args.agy_task)))


if __name__ == "__main__":
    main()
