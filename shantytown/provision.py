"""provision — an agent is FULLY EQUIPPED or it is not created.

ensure_workspace took this line for the directory: clone it, or refuse to launch
into nothing. This is the rest of the kit, and it exists because the directory
was never the whole job. Five agents were created from clean clones and worked P1
beads for a night with no code search, no knowledge graph and no ops tools —
because the file that wires those tools is UNCOMMITTED, lives only in older
working trees, and a fresh clone therefore cannot have it. They looked live in
`st crew`, accepted dispatch, did the work, and silently lacked what the work
assumed. A half-equipped agent is worse than a missing one: a missing agent is
visible.

WHY THE FILE IS NOT SIMPLY COMMITTED. It carries a live bearer token. "Commit it"
trades a provisioning bug for a credential leak, which is a worse bug with a
longer tail. So the TEMPLATE is the artifact — it holds every server and a
`${PLACEHOLDER}` where each secret goes — and the secret is injected at provision
time from one place that is not a repo.

THE RULES, and each is a refusal rather than a warning:

  A placeholder that cannot be resolved REFUSES. It never renders empty and never
  renders the literal `${...}`. A .mcp.json with an empty Authorization header is
  the exact failure this module exists to stop: the agent launches, the server
  401s on the first call, and the pane shows a tool error the operator reads as a
  flaky service. Partial provisioning is the bug wearing a success costume.

  VERIFY BY LISTING, NOT BY EXISTENCE. provision() returns the server NAMES it
  parsed back out of the file it just wrote. "the file is there" is the claim
  that was true for a broken render; "these six servers are configured" is the
  claim worth making.

  THE SECRET IS NEVER PRINTED, NEVER LOGGED, NEVER PUT IN A LAUNCH STRING. The
  launcher composes its command with `tmux send-keys`, so an env prefix carrying a
  token would put it on a pane, in scrollback, and in every capture the tier
  takes. It goes in a 0600 file in the agent's own workspace — which is where the
  established crew already keep it — and nowhere else.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tomllib
import tempfile
from pathlib import Path

from .protocols import Agent
from .files import write_text_atomic
from . import tooling
from .workspace_kit import LeavesWorkspace, mcp_path, protected
from .kit_projection import record as record_projection


class ProvisionError(RuntimeError):
    """The kit could not be completed. REFUSE: launch nothing.

    Same shape as WorkspaceError and for the same reason — the failure we do not
    ship is the silent one. An agent launched without its tools is indistinguish-
    able from a healthy one on every surface the tier has.
    """


class SourceUnavailable(ProvisionError):
    """The tooling source gave no answer. Still a refusal, but it says nothing
    about the job, so a queued launch may try again later."""


# Everything provisioning reads lives under <root>/provision/. That directory is
# inside the store, which is gitignored by construction, so the secret file
# cannot be committed by an absent-minded `git add -A` in the tool's own repo.
PROVISION_DIR = "provision"
MCP_TEMPLATE = "mcp.template.json"
CONSENT_TEMPLATE = "settings.local.json"
SECRETS = "secrets.env"

# Skills are the OTHER half of the kit, and they rot the same way .mcp.json went
# missing. A workspace keeps its skills git-tracked in <ws>/skills/; the runtime
# reads ONLY <ws>/.claude/skills/. `.claude/` is gitignored, so the bridge between
# them cannot ship in the clone — it has to be built at provision time or not at
# all. See link_skills().
SKILLS_SRC = "skills"
SKILLS_RUNTIME = (".claude", "skills")
CODEX_SKILLS_RUNTIME = (".agents", "skills")

_PLACEHOLDER = re.compile(r"\$\{([A-Z0-9_]+)\}")


def provision_dir(root) -> Path:
    return Path(root) / PROVISION_DIR


def load_secrets(root, template: str | None = None, *, agent: str | None = None) -> dict:
    """Shared secrets: environment wins; an agent's private file wins over both.

    Two sources on purpose. The file is the fleet's one copy — the thing that did
    not exist when this bug happened, when the token lived in seventeen working
    trees and nowhere else. The environment override is for a caller that already
    holds the secret (a CI run, a human doing a one-off) without writing it down.
    """
    out = {}
    p = provision_dir(root) / SECRETS
    try:
        for line in p.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass                      # no file is not an error; an UNRESOLVED name is
    needed = _needed_names(root) if template is None else _PLACEHOLDER.findall(template)
    for k in list(out) + needed:
        if os.environ.get(k):
            out[k] = os.environ[k]
    if agent is not None:
        from .provision_credentials import agent_overrides
        try:
            out.update(agent_overrides(root, agent))
        except ValueError as exc:
            raise ProvisionError(str(exc)) from None
    return out


def _needed_names(root) -> list[str]:
    try:
        text = (provision_dir(root) / MCP_TEMPLATE).read_text()
    except OSError:
        return []
    return sorted(set(_PLACEHOLDER.findall(text)))


def render(text: str, secrets: dict) -> str:
    """Substitute every ${NAME}, or RAISE naming the ones that are missing.

    All-or-nothing. A template that rendered what it could would produce a file
    that parses, loads, and fails on the first authenticated call — the operator
    sees a tool error, not a provisioning error, and looks in the wrong place.
    """
    missing = sorted({n for n in _PLACEHOLDER.findall(text) if not secrets.get(n)})
    if missing:
        raise ProvisionError(
            f"cannot render: no value for {', '.join(missing)}. Put it in "
            f"<root>/{PROVISION_DIR}/{SECRETS} (KEY=value, one per line) or the "
            f"environment. Refusing to write a half-rendered config — an empty "
            f"credential fails at first use, as a tool error, in the wrong place."
        )
    return _PLACEHOLDER.sub(lambda m: secrets[m.group(1)], text)


def servers_in(path) -> list[str]:
    """The server NAMES actually configured in a rendered file. The verification:
    a file that exists proves nothing, a parsed server list is a measurement."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return []
    return sorted((data.get("mcpServers", data) or {}).keys())


def expected_servers(root) -> list[str]:
    """What a fully-equipped agent has, per the template. The comparison target
    for `st agent new`'s claim and for tend's gap report."""
    manifest = tooling.load(root)
    if manifest is not None:
        return sorted(manifest.mcp)
    try:
        return servers_in_text((provision_dir(root) / MCP_TEMPLATE).read_text())
    except OSError:
        return []


def servers_in_text(text: str) -> list[str]:
    try:
        data = json.loads(text)
    except ValueError:
        return []
    return sorted((data.get("mcpServers", data) or {}).keys())


def _skill_sources(ws: Path) -> list[Path]:
    """The workspace's git-tracked skills — a directory with a SKILL.md in it.
    Anything else under skills/ (a README, a scratch dir) is not a skill."""
    try:
        return sorted(p for p in (ws / SKILLS_SRC).iterdir()
                      if (p / "SKILL.md").is_file())
    except OSError:
        return []                              # no skills/ is not an error


def _projected_targets(ws: Path) -> dict[str, str]:
    """What the tooling projection RECORDED it linked, or {} if it never ran.

    A manifest may legitimately source a skill from OUTSIDE the workspace, and on
    this deployment every one of them does: the projection sources all 24 from the
    ownership-neutral skills-src clone rather than from each agent's own tree. The
    receipt is the only place that chosen source survives provisioning, so it is
    the only way a pure read can tell a correctly-projected runtime from a broken
    one (aegis-c64jfe).
    """
    try:
        data = json.loads((ws / tooling.RECEIPT).read_text())
        skills = data["skills"]
        return {name: target for name, target in skills.items()
                if isinstance(name, str) and isinstance(target, str)}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}


def _runtime_linked(ws: Path, runtime: tuple[str, str]) -> list[str]:
    """The skill names this runtime can actually load, measured. Pure read.

    Same discipline as servers_in: not "the directory exists" but "these names
    resolve, through a symlink, to a real SKILL.md". Every green signal in the
    original bug (files present, well-formed, committed, pulled) was true of a
    fleet loading ZERO skills — presence was never the question.

    TWO targets are accepted and no others: the workspace's own source, and the
    one THIS workspace's receipt recorded. That keeps the teeth — a link to some
    arbitrary path still reads unlinked, which is the aegis-y0ky6 property this
    predicate exists to hold — while no longer calling a runtime unlinked for
    obeying the projection. Measured before this change: 0 of 24 on 13 of 13 live
    agents, while codex was loading all 24 through those same links.
    """
    projected = _projected_targets(ws)
    out = []
    for src in _skill_sources(ws):
        link = ws.joinpath(*runtime, src.name)
        if not link.is_symlink() or not (link / "SKILL.md").is_file():
            continue
        target = os.readlink(link)
        if target == str(src) or target == projected.get(src.name):
            out.append(src.name)
    return out


def skills_linked(ws) -> list[str]:
    """The skill names Claude Code's runtime can actually load. Pure read."""
    return _runtime_linked(Path(ws).expanduser(), SKILLS_RUNTIME)


def codex_skills_linked(ws) -> list[str]:
    """The same source skills, realized at Codex's documented repo location."""
    return _runtime_linked(Path(ws).expanduser(), CODEX_SKILLS_RUNTIME)


def _tracked_skill_paths(ws: Path) -> set[str] | None:
    """Unknown ownership never authorizes replacing source with a projection."""
    try:
        result = subprocess.run(
            ['git', '-C', str(ws), 'ls-files', '-z', '--', '.agents', '.claude'],
            capture_output=True, text=True, timeout=5,
            env={**os.environ, 'LC_ALL': 'C'})
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode == 0:
        return set(result.stdout.split('\0')) - {''}
    if result.returncode == 128 and result.stderr.startswith('fatal: not a git repository'):
        return set()  # Non-repository workspaces also receive the kit.
    return None


def _link_skill_runtime(ws: Path, runtime: tuple[str, str]) -> None:
    dst = ws.joinpath(*runtime)
    tracked = _tracked_skill_paths(ws)
    if tracked is None:
        return
    for src in _skill_sources(ws):
        link = dst / src.name
        relative = link.relative_to(ws).as_posix()
        # A tracked descendant OR ancestor (including a directory symlink) is
        # repo source. Replacing it broke Camayoc's generated skill (78y8).
        if any(path == relative or path.startswith(relative + '/')
               or relative.startswith(path + '/') for path in tracked):
            continue
        try:
            if (link.is_symlink() and os.readlink(link) == str(src)
                    and (link / "SKILL.md").is_file()):
                continue
            dst.mkdir(parents=True, exist_ok=True)
            if link.is_symlink() or link.exists():
                if link.is_dir() and not link.is_symlink():
                    shutil.rmtree(link)
                else:
                    link.unlink()
            link.symlink_to(src)
        except OSError:
            continue


def link_skills(ws) -> list[str]:
    """SYMLINK every <ws>/skills/<name> into <ws>/.claude/skills/. Never COPY.

    WHY THIS IS PROVISIONING'S JOB (aegis-atm3 / aegis-qvxd). These links were
    made BY HAND, once, and nothing created or maintained them. Measured on this
    deployment 2026-07-24: 8 of 23 crew clones had no .claude/skills directory at
    all — loading ZERO skills — and 6 more were partial, while every surface said
    fine. Then a NEW skill landed correctly in git and reached 1 of 24 runtimes,
    because a new skill needs a new link and nothing makes one; its author paid
    the fix by hand, twice, and it was still late. That is the same shape as the
    .mcp.json bug this module was written for: the agent launches, looks healthy,
    accepts dispatch, and silently lacks what the work assumes.

    So it belongs HERE, next to the capture hook and for the identical reason —
    provision is re-run on EVERY launch, so a clone converges by construction
    instead of by somebody remembering. A copy would defeat the whole point: a
    real copy is byte-identical the day it is made and tracks no fix afterwards
    (a stale graph-report copy shadowed the source for ~24 days that way). The
    LINK is what makes a canonical fix reach the runtime.

    IDEMPOTENT and ADDITIVE, safe on a live agent: a correct link is left
    untouched, and a name with no source twin (a personal skill dropped in by
    hand) is never touched at all. Only the defect is replaced — a real copy, a
    link to the wrong place, a dangling link.

    NEVER the reason provisioning fails. A skill that cannot be linked is simply
    absent from the return value, which is what missing_kit reports on.
    """
    ws = Path(ws).expanduser()
    srcs = _skill_sources(ws)
    if not srcs:
        return []                        # this workspace ships no skills: fine
    _link_skill_runtime(ws, SKILLS_RUNTIME)
    _link_skill_runtime(ws, CODEX_SKILLS_RUNTIME)
    return skills_linked(ws)               # verify by listing, not by existence


def link_instructions(ws, harness: str | None) -> bool:
    """Project the one rulebook into the filename each harness discovers."""
    ws = Path(ws).expanduser()
    source = ws / "CLAUDE.md"
    if not source.is_file():
        return False
    if harness not in ("codex", "opencode", "agy"):
        return True
    target = ws / "AGENTS.md"
    if target.exists() and source.resolve() == target.resolve():
        return True
    if target.is_symlink() and os.readlink(target) == "CLAUDE.md":
        return True
    if target.exists() and not target.is_symlink():
        try:
            if target.read_bytes() != source.read_bytes():
                raise ProvisionError(
                    f"cannot make tooling instructions uniform in {ws}: AGENTS.md "
                    "differs from CLAUDE.md. Refusing to overwrite either source; "
                    "reconcile them, then re-launch.")
        except OSError as e:
            raise ProvisionError(f"cannot compare instruction files in {ws}: {e}")
        target.unlink()
    elif target.is_symlink():
        target.unlink()
    target.symlink_to("CLAUDE.md")
    return target.is_symlink() and os.readlink(target) == "CLAUDE.md"


def _codex_job_skills(card, root, manifest, *, repair=False):
    """Expose only the filtered workspace links in the private Codex home."""
    from .job_tools import settings_target

    home = settings_target(root, card).parent
    directory = home / "skills"
    workspace = Path(card.workspace).expanduser().absolute().joinpath(*CODEX_SKILLS_RUNTIME)
    try:
        for parent in (home.parent.parent, home.parent, home, directory):
            if parent.is_symlink():
                raise ProvisionError("job skill directory must not be a symlink")
        if not directory.exists():
            if not manifest.skills:
                return
            if repair:
                directory.mkdir()
        missing = set(manifest.skills)
        for link in directory.iterdir():
            # Codex maintains its own built-in skills beside user skills.
            if link.name == ".system" and not link.is_symlink() and link.is_dir():
                continue
            if not link.is_symlink() or link.readlink() != workspace / link.name:
                raise ProvisionError("unexpected entry in Codex job skills")
            if link.name in missing:
                missing.remove(link.name)
            elif repair:
                link.unlink()
            else:
                raise ProvisionError("unselected Codex job skill")
        if missing and not repair:
            raise ProvisionError("missing Codex job skill")
        for name in missing:
            (directory / name).symlink_to(workspace / name)
        for name, source in manifest.sources(Path(card.workspace).expanduser()):
            link = directory / name
            if link.resolve() != source.resolve():
                raise ProvisionError(f"Codex job skill source mismatch: {name}")
            with (link / "SKILL.md").open("rb") as skill:
                skill.read(1)
    except OSError as exc:
        raise ProvisionError("cannot access Codex job skills") from exc


def _codex_config(card: Agent, root) -> Path | None:
    from . import codex as codex_mod
    settings = Path(root) / "settings" / "codex"
    candidates = (settings / f"agent-{card.name}" / codex_mod.CONFIG_FILE,
                  settings / card.role / codex_mod.CONFIG_FILE)
    return next((p for p in candidates if p.is_file()), None)


def _codex_servers(servers: dict) -> dict:
    """Translate Claude's declarative MCP entries into Codex config values.

    Without an explicit headersHelper, headers including Authorization remain
    literals in http_headers. An explicit helper instead maps to Codex's native
    http_headers_helper; static Authorization is removed so it cannot override
    the helper. Codex caches helper results per connection: deleting a selected
    credential file changes fallback on the next helper run/reconnect, and is
    not revocation of an already accepted credential.

    The legacy path carries a LITERAL in
    `http_headers`, which lands in the role's 0600 gitignored config.toml. It
    used to be otherwise: an `Authorization: Bearer ${VAR}` in the template was
    translated to codex's `bearer_token_env_var = "VAR"`, and CodexHarness.launch
    then sourced <root>/provision/secrets.env with `set -a` so codex could read
    it. That put the bearer in the SESSION ENVIRONMENT, and codex writes a shell
    snapshot of its environment at session start — so the secret was captured
    into $CODEX_HOME/shell_snapshots/*.sh BY CONSTRUCTION, on every launch, with
    no careless act required (aegis-6qau3t, the env-capture half of aegis-lg8kxj).

    MEASURED 2026-09-11, before and after, on this host:

      * 6 of 6 existing codex shell snapshots across 5 agents carried a bearer
        (grep -F against a 0600 needle file; CONTROL: the same grep against
        .mcp.json itself returned 1, so the search could see the value).
      * codex-cli 0.154.0 REFUSES the obvious alternative: `bearer_token` in
        config.toml dies at load with "bearer_token is not supported for
        streamable_http", which would have stopped every codex agent starting.
        `http_headers` is the form it accepts — `codex mcp get homelab` reports
        `http_headers: Authorization=*****` (codex masks it itself).
      * END TO END with NO *_MCP_TOKEN in the environment: `codex exec` ran
        homelab/service_health and agent/devops_check and both COMPLETED.
        CONTROL that this is not two open servers: both endpoints answer 401
        with no Authorization and 403 with a wrong bearer.

    So the bearer now lives only in files the deployment already keeps at 0600
    and out of git (provision/secrets.env, settings/codex/<role>/config.toml),
    and in no process environment at all.
    """
    out = {}
    for name, raw in servers.items():
        spec = dict(raw)
        spec.pop("type", None)
        helper = spec.pop("headersHelper", None)
        if helper is not None:
            if not isinstance(helper, str) or not helper.strip():
                raise ProvisionError("MCP headersHelper must be a nonempty command")
            spec["http_headers_helper"] = helper
            # Static authorization wins over the native helper. Preserve other
            # headers, but let the helper select named or shared credentials.
            for field in ("headers", "http_headers"):
                if field in spec:
                    spec[field] = {key: value for key, value in spec[field].items()
                                   if key.lower() != "authorization"}
            spec.pop("bearer_token_env_var", None)
        if "headers" in spec:
            headers = dict(spec.pop("headers"))
            if headers:
                spec["http_headers"] = headers
        out[name] = spec
    return out


def codex_servers_in(path) -> list[str]:
    try:
        data = tomllib.loads(Path(path).read_text())
    except (OSError, ValueError, TypeError):
        return []
    return sorted((data.get("mcp_servers") or {}).keys())


def _project_codex_mcp(card: Agent, root, rendered: str, template: str | None = None) -> None:
    if card.harness != "codex":
        return
    config = _codex_config(card, root)
    if config is None:
        raise ProvisionError(f"cannot project MCP kit for {card.name}: no Codex "
                             "config.toml exists for the agent or its role")
    from . import codex as codex_mod
    data = json.loads(rendered)
    servers = _codex_servers(data.get("mcpServers", data))
    from .job_tools import selected as job_profile
    profile = job_profile(root, card.name)
    if profile is not None:
        if config != Path(root) / "settings" / "codex" / f"agent-{card.name}" / "config.toml":
            raise ProvisionError("job MCP projection requires job-owned Codex settings")
        for name, names in profile["mcp_tools"].items():
            servers[name] = dict(servers[name], enabled_tools=names)
    if _job_root_denied(card, root):
        from .job_ssh import without_remote_exec
        servers = {name: without_remote_exec(server) for name, server in servers.items()}
    existing = config.read_text()
    if template is not None or profile is not None:
        current = tomllib.loads(existing)
        if profile is not None:
            from .job_tools import restrict_servers
            try:
                servers = restrict_servers(servers, current.get("mcp_servers", {}), profile)
            except ValueError as exc:
                raise ProvisionError(str(exc)) from exc
        current.pop("mcp_servers", None)
        existing = codex_mod.dumps(current)
    # THIS FILE NOW CARRIES THE BEARER (see _codex_servers), so it is written the
    # same way .mcp.json is: created privately, then atomically published. A
    # plain write_text() would inherit the umask on first creation and leave the
    # secret world-readable for the life of the file. Resolve first, because a
    # deployment points its per-card CODEX_HOME at this path through a symlink
    # and replace() onto the link would swap the link for a regular file.
    target = Path(os.path.realpath(config))
    with tempfile.NamedTemporaryFile(mode="w", dir=target.parent, delete=False) as tmp:
        temporary = Path(tmp.name)
        try:
            tmp.write(codex_mod.render({"mcp_servers": servers}, existing, root=root))
            tmp.close()
            os.chmod(temporary, 0o600)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)


_UNREAD = object()


def _render_manifest(manifest: tooling.Manifest, secrets: dict) -> dict:
    # Substitute string values before JSON serialization, so quotes/backslashes
    # in a credential cannot alter the shape of its configuration file.
    def expand(value):
        if isinstance(value, str):
            return render(value, secrets)
        if isinstance(value, dict):
            return {key: expand(item) for key, item in value.items()}
        if isinstance(value, list):
            return [expand(item) for item in value]
        return value
    return {"mcpServers": expand(manifest.mcp)}


def preflight_credentials(card: Agent, root) -> None:
    """Check launch credential sources before accepting a replacement request.

    Resolve the same sources as provision(), without projecting kit or borrowing
    a token from a rendered workspace or another agent's config.
    """
    if not getattr(card, "workspace", None):
        return
    if root is None:
        raise ProvisionError("replacement credential preflight needs a store root")
    try:
        from . import config as config_mod
        cfg = config_mod.load(root, refresh_source=True)
        manifest = (tooling.load(root, last_good=True)
                    if cfg.source_document is not None else tooling.load(root))
        if manifest is not None:
            template = json.dumps({"mcpServers": manifest.mcp})
            _render_manifest(manifest, load_secrets(root, template, agent=card.name))
        else:
            path = provision_dir(root) / MCP_TEMPLATE
            if path.is_file():
                template = path.read_text()
                render(template, load_secrets(root, template, agent=card.name))
    except (tooling.ToolingError, config_mod.ConfigError, OSError, ValueError) as exc:
        raise ProvisionError(str(exc)) from None


def _job_kit_constraints(card, root, servers, profile):
    """Apply the same effective constraints at publication and manifest verification."""
    if profile is None or card.harness != "codex":
        return servers
    from .job_tools import restrict_servers
    settings = _codex_config(card, root)
    if settings != Path(root) / "settings" / "codex" / f"agent-{card.name}" / "config.toml":
        raise ProvisionError("job MCP projection requires job-owned Codex settings")
    previous = tomllib.loads(settings.read_text()).get("mcp_servers", {})
    if _job_root_denied(card, root):
        from .job_ssh import without_remote_exec
        servers = {k: without_remote_exec(v) for k, v in servers.items()}
    result = restrict_servers(servers, previous, profile)
    # First publication and re-projection must agree even when the manifest
    # alone supplied restrictions before the runtime denial was added.
    for name, entry in result.items():
        if "disabled_tools" in entry:
            result[name] = dict(entry, disabled_tools=sorted(set(entry["disabled_tools"])))
    for name, names in profile["mcp_tools"].items():
        result[name] = dict(result[name], enabled_tools=names)
    return result


def _manifest_gaps(card: Agent, root, manifest: tooling.Manifest, secrets=None) -> list[str]:
    ws = Path(card.workspace).expanduser()
    from .job_tools import selected as job_profile, filter_manifest
    try:
        spec = job_profile(root, card.name)
        manifest = filter_manifest(manifest, spec)
    except ValueError:
        return ["job tool profile unresolved"]
    template = json.dumps({"mcpServers": manifest.mcp})
    try:
        from . import lead_mini, mcp_limits
        rendered = mcp_limits.project(lead_mini.project(
            _render_manifest(manifest, secrets if secrets is not None else load_secrets(root, template, agent=card.name)),
            root, card), root, card.name)
        from .crew_credentials import project as project_credentials
        rendered["mcpServers"] = project_credentials(
            rendered["mcpServers"], root, card.name, card.harness, materialize=False)
        rendered["mcpServers"] = _job_kit_constraints(card, root, rendered["mcpServers"], spec)
    except (ProvisionError, ValueError):
        return ["tooling-source(unresolved credentials)"]
    gaps = []
    try:
        if json.loads(mcp_path(ws, card.name).read_text()) != rendered:
            gaps.append("mcp(Quipu drift)")
    except (OSError, ValueError):
        gaps.append("mcp(unreadable)")
    if card.harness == "codex" and spec is not None:
        try:
            _codex_job_skills(card, root, manifest)
        except ProvisionError:
            gaps.append("codex-job-skills(Quipu drift)")
    for name, src in manifest.sources(ws):
        for runtime in (SKILLS_RUNTIME, CODEX_SKILLS_RUNTIME):
            link = ws.joinpath(*runtime, name)
            try:
                valid = link.is_symlink() and link.resolve() == src.resolve() and (link / "SKILL.md").is_file()
            except (OSError, RuntimeError):
                valid = False
            if not valid:
                gaps.append(f"{runtime[0]}-skills({name})")
    if not any(protected(card, ws / name) for name in ("AGENTS.md", "CLAUDE.md")):
        gaps.extend(tooling.instruction_gaps(ws, manifest))
    try:
        if tooling.retired_links(ws, manifest):
            gaps.append("skills(retired in Quipu)")
    except tooling.ToolingError:
        gaps.append("skills(receipt or retired link unreadable)")
    from .ephemeral import is_ephemeral_name
    # A SPAWN NEVER REWRITES SHARED ROLE SETTINGS (aegis-g9w review of #411):
    # the #406 guard covered only the Claude StopFailure refresh. This block
    # re-rendered the shared codex worker config.toml with the SPAWNING st's
    # interpreter, so a spawn from a checkout repointed every codex worker's
    # hooks at a temporary venv. An ephemeral card reads the role file as is.
    if card.harness == "codex" and not is_ephemeral_name(card.name):
        from . import codex as codex_mod
        config = _codex_config(card, root)
        want = _codex_servers(rendered["mcpServers"])
        # Include the deployment's existing approval projection in the expected
        # values; endpoint/auth/command drift still must compare exactly.
        want = tomllib.loads(codex_mod.render({"mcp_servers": want}, root=root)).get("mcp_servers", {})
        try:
            have = tomllib.loads(config.read_text()).get("mcp_servers", {}) if config else None
        except (OSError, ValueError):
            have = None
        if have != want:
            gaps.append("codex-mcp(Quipu drift)")
    elif card.harness == "agy":
        from .agy import translate_servers
        try:
            have = json.loads((ws / ".agents/mcp_config.json").read_text())
            if have != translate_servers(json.dumps(rendered)):
                gaps.append("agy-mcp(Quipu drift)")
        except (OSError, ValueError):
            gaps.append("agy-mcp(unreadable)")
    elif card.harness == "opencode" and spec is not None:
        # A profiled job's kit is the workspace .mcp.json checked above. Its
        # own job config gets that kit at launch compose, which refuses any
        # selected server that is missing (job_tools.prepare_settings). The
        # SHARED role file holds no kit by design (#802), so comparing it here
        # refused every profiled opencode job (historical incident, measured on the worker host).
        pass
    elif card.harness == "opencode":
        from .opencode import config_path, translate_servers
        try:
            have = json.loads(config_path(card, root).read_text()).get("mcp", {})
            if have != translate_servers(rendered):
                gaps.append("opencode-mcp(Quipu drift)")
        except (OSError, ValueError):
            gaps.append("opencode-mcp(unreadable)")
    else:
        try:
            consent = json.loads((ws / ".claude" / CONSENT_TEMPLATE).read_text())
            enabled = set(consent.get("enabledMcpjsonServers", []))
            disabled = set(consent.get("disabledMcpjsonServers", []))
            if enabled != set(manifest.mcp) or disabled & set(manifest.mcp):
                gaps.append("mcp-consent(Quipu drift)")
        except (OSError, ValueError, TypeError, AttributeError):
            gaps.append("mcp-consent")
    return gaps


def missing_kit(card: Agent, root, *, manifest=_UNREAD) -> list[str]:
    """What this agent's workspace LACKS, by name. Empty = fully equipped.

    Cheap enough to run on every supervision pass, which is the point: nothing in
    the tier reported this difference, so five agents carried it for a night.
    """
    from .harness import name_for
    from dataclasses import replace as replace_card
    card = replace_card(card, harness=name_for(card, root))
    if not card.workspace:
        return []                                  # no workspace: not our claim
    ws = Path(card.workspace).expanduser()
    if not ws.is_dir():
        return ["workspace"]
    if manifest is _UNREAD:
        try:
            manifest = tooling.load(root)
        except tooling.ToolingError:
            return ["tooling-source(UNKNOWN)"]
    if manifest is not None:
        return _manifest_gaps(card, root, manifest)
    gaps = []
    want = expected_servers(root)
    have = servers_in(mcp_path(ws, card.name))
    if want and sorted(have) != sorted(want):
        gaps.append(f"mcp({','.join(sorted(set(want) - set(have))) or 'mismatch'})")
    if card.harness not in ("codex", "opencode", "agy") and not (ws / ".claude" / CONSENT_TEMPLATE).is_file():
        gaps.append("mcp-consent")
    # SKILLS ARE KIT TOO — and this is the "wire the detector to something that
    # runs" half of aegis-qvxd. The standing guard for skill drift was a shell
    # script no hook, timer or CI ever called, so a stale runtime sat unnoticed
    # for ~24 days; and when it WAS finally run by hand it false-failed off its
    # own stale checkout. Reporting the gap from the supervision pass fixes both:
    # tend already runs every cycle, and it runs THIS code, so the detector can
    # never be older than the fleet it is judging.
    want = {p.name for p in _skill_sources(ws)}
    unlinked = sorted(want - set(skills_linked(ws)))
    if unlinked:
        gaps.append(f"skills({','.join(unlinked)})")
    if card.harness == "codex":
        codex_unlinked = sorted(want - set(codex_skills_linked(ws)))
        if codex_unlinked:
            gaps.append(f"codex-skills({','.join(codex_unlinked)})")
        config = _codex_config(card, root)
        have = codex_servers_in(config) if config else []
        if expected_servers(root) and have != expected_servers(root):
            gaps.append("codex-mcp(uniformity)")
        owns_instructions = any(protected(card, ws / name)
                                for name in ("AGENTS.md", "CLAUDE.md"))
        if not owns_instructions and (
                not (ws / "AGENTS.md").is_file()
                or not (ws / "CLAUDE.md").is_file()
                or (ws / "AGENTS.md").resolve() != (ws / "CLAUDE.md").resolve()):
            gaps.append("instructions(AGENTS.md)")
    return gaps


def uniformity_report(cards, root) -> tuple[str, bool]:
    """Doctor's harness-neutral realization check; manifest data is discovered."""
    rows = []
    broken = False
    try:
        manifest = tooling.load(root)
    except tooling.ToolingError as e:
        return f"  TOOLING UNIFORMITY: UNKNOWN — {e}", True
    for card in sorted(cards, key=lambda c: c.name):
        if card.retired or not card.workspace:
            continue
        gaps = missing_kit(card, root, manifest=manifest)
        harness = card.harness or "claude"
        if gaps:
            broken = True
            rows.append(f"  ! {card.name:<12} {harness:<7} {', '.join(gaps)}")
        else:
            rows.append(f"  ✓ {card.name:<12} {harness:<7} uniform")
    head = "  TOOLING UNIFORMITY (MCP + skills + instructions)"
    return "\n".join([head] + (rows or ["  ? no provisionable crew cards"])), broken


def _consent_for_role(text: str, role: str) -> str:
    """WORKERS lose the interactive picker; every other role keeps it.

    The template's `permissions.deny AskUserQuestion` is the aegis-qxc2 flip: a
    worker's option-picker blocks its pane invisibly (7 of 10 workers stalled on
    pickers at once, found only by hand-capturing panes), so workers must route
    decisions to beads/inbox instead — and A/B proof on that bead shows the deny
    strips the picker while ordinary permission prompts survive. But this ONE
    template renders into EVERY provisioned workspace, and a lead/administrator
    picker is a HUMAN channel (the administrator's picker is answered by the
    overseer over remote control). Denying it there severs the human, not the
    stall. Role-blind rendering was the bug; this filter is the narrowest fix:
    only AskUserQuestion is stripped, any other deny entry passes through, and a
    template that is not JSON passes through verbatim — this helper must never
    be the reason provisioning fails.
    """
    if role == "worker":
        return text
    try:
        cfg = json.loads(text)
    except ValueError:
        return text
    deny = cfg.get("permissions", {}).get("deny")
    if isinstance(deny, list) and "AskUserQuestion" in deny:
        deny = [t for t in deny if t != "AskUserQuestion"]
        if deny:
            cfg["permissions"]["deny"] = deny
        else:
            del cfg["permissions"]["deny"]
            if not cfg["permissions"]:
                del cfg["permissions"]
    return json.dumps(cfg, indent=2) + "\n"


def _job_root_denied(card, root) -> bool:
    from . import ephemeral as eph
    if not eph.is_ephemeral_name(card.name):
        return False
    try:
        return eph.root_denied(eph.read(root, card.name) or {})
    except Exception:  # noqa: BLE001 -- unreadable is undeclared: deny
        return True


def _with_job_root_deny(text: str, card, root) -> str:
    """Every ephemeral job's consent file denies root, whatever its kind.

    The first version added the root denies only where st already wrote a
    job's permissions (task, triage, review, merge); this is the one file
    provisioning renders for every job it launches. Only the administrator's
    --allow-root on the job record leaves them out. A record st cannot read
    is a job without that declaration, so it is denied. Crew cards are not
    jobs and are left alone."""
    from . import ephemeral as eph, job_ssh
    if not eph.is_ephemeral_name(card.name):
        return text
    try:
        rec = eph.read(root, card.name) or {}
    except Exception:  # noqa: BLE001 -- unreadable is undeclared: deny
        rec = {}
    deny = eph.root_deny(rec)
    if not deny:
        return text
    try:
        cfg = json.loads(text)
    except ValueError:
        raise ProvisionError(f"{card.name}: consent file is not JSON; root denies cannot be "
                             "written, so the job is not launched") from None
    perms = cfg.get("permissions", {}) if isinstance(cfg, dict) else None
    if not isinstance(perms, dict) or not isinstance(perms.get("deny", []), list):
        raise ProvisionError(f"{card.name}: consent permissions are not a JSON object with a "
                             "deny list; root denies cannot be written")
    # A server named in the user's own Claude config reaches a job too, so the
    # one known to carry a remote-exec tool is denied even when the kit lacks it.
    servers = cfg.get("enabledMcpjsonServers")
    deny += job_ssh.mcp_deny(["homelab", *(servers if isinstance(servers, list) else [])])
    have = list(perms.get("deny", []))
    cfg["permissions"] = {**perms, "deny": have + [r for r in deny if r not in have]}
    return json.dumps(cfg, indent=2) + "\n"


def _manifest_consent(text: str, manifest: tooling.Manifest) -> str:
    try:
        cfg = json.loads(text)
        if not isinstance(cfg, dict):
            raise ValueError
        disabled = set(cfg.get("disabledMcpjsonServers", []))
    except (ValueError, TypeError):
        raise ProvisionError("canonical MCP consent template is invalid") from None
    if disabled & set(manifest.mcp):
        raise ProvisionError("canonical MCP server is disabled by the consent template; reconcile the policy")
    cfg["enabledMcpjsonServers"] = sorted(manifest.mcp)
    return json.dumps(cfg, indent=2) + "\n"


def _with_capture_hook(text: str, root) -> str:
    """Inject the metrics-capture hook into the workspace consent settings, so
    EVERY provisioned agent captures tool usage (mcp__*, Skill, CLI-via-Bash)
    from launch — aegis-rcyd — AND its token totals on stop — aegis-u5u98.

    BOTH EVENTS, because `capture` has two branches and only one was ever wired.
    PostToolUse takes the tool branch; the TOKEN totals are written exclusively
    on the Stop branch, which nothing registered. So tokens could not be recorded
    at all, anywhere on the fleet, and had not been for twelve days when this was
    found — while events kept flowing and made the store look healthy.

    It read as a per-agent bug rather than a dead pipeline for a second reason,
    fixed in stats.stats_report: the token query was unbounded by time, so four
    agents with rows left over from the last day the Stop path fired still showed
    totals under a `last 24h` header. Two halves of one illusion — a capture that
    could not run, and a display that made its absence look selective.

    ONE COMMAND, TWO EVENTS IS NOT DOUBLE-CAPTURE. The hazard named below is the
    SAME event delivered from two settings sources; these are different events
    with different payloads, and `capture` dispatches on the payload rather than
    trusting the registration. The token write is an UPSERT keyed by session
    holding ABSOLUTE totals, so re-firing is idempotent by construction.

    Legacy role settings need this launch-time fallback. Newly emitted roles
    carry capture themselves so a fresh host does not depend on an MCP consent
    template. _workspace_capture removes this fallback per event when the
    selected role/agent file supplies it, keeping one registration per event.

    The interpreter + store root are BAKED at provision time (in the st process,
    i.e. the pipx venv python that can actually import shantytown) via
    runtime._capture_cmd — a static template cannot resolve them, and a bare
    `python` is not on PATH / cannot import shantytown (aegis-rcyd: tim). Never
    the reason provisioning fails: a non-JSON / non-dict template passes through
    verbatim.
    """
    from .runtime import (  # lazy import hygiene
        _capture_cmd,
        _yupana_action_outcome_cmd,
        _yupana_post_tool_cmd,
    )
    try:
        cfg = json.loads(text)
    except ValueError:
        return text
    if not isinstance(cfg, dict):
        return text
    hooks = cfg.setdefault("hooks", {})
    original = dict(hooks)
    pre = hooks.get("PreToolUse", [])
    pre = [{**g, "hooks": [h for h in g.get("hooks", [])
                           if "shantytown.stats capture" not in h.get("command", "")]}
           for g in pre]
    pre = [g for g in pre if g["hooks"]]
    hooks["PreToolUse"] = pre + [{"matcher": ".*", "hooks": [_capture_cmd(root)]}]
    hooks["PostToolUse"] = [
        {"matcher": ".*", "hooks": [_capture_cmd(root), _yupana_post_tool_cmd()]},
        # The ACTION OUTCOME record (aegis-368cu.10), Bash only — see
        # runtime._yupana_action_outcome_cmd for why the matcher is not `.*`.
        # Assigned HERE, in the same statement, because this assignment REPLACES
        # `PostToolUse` wholesale: a separate injector running before it would be
        # silently discarded, and one running after would have to append and get
        # the ordering right. One home, one assignment.
        {"matcher": "Bash", "hooks": [_yupana_action_outcome_cmd()]},
    ]
    # THE FAILURE EVENT IS NOT OPTIONAL. `PostToolUse` fires on success and
    # `PostToolUseFailure` on failure, so the event name is how the outcome is
    # OBSERVED. Wiring only the success event would record every failed command
    # as `unknown` — a trace that looks complete and cannot answer the one
    # question it exists for.
    hooks["PostToolUseFailure"] = [
        {"matcher": ".*", "hooks": [_capture_cmd(root)]},
        {"matcher": "Bash", "hooks": [_yupana_action_outcome_cmd()]},
    ]
    # NO MATCHER on Stop: Stop carries no tool name, and a matcher on an event
    # that has nothing to match is the aegis-ac5x failure — a registration that
    # looks specific and fires zero times.
    hooks["Stop"] = [{"hooks": [_capture_cmd(root)]}]
    # No-kit launches may start from operator-owned workspace settings. Preserve
    # unrelated commands, including those sharing a group with an old capture.
    for event in ("PostToolUse", "PostToolUseFailure", "Stop"):
        owned = {h["command"] for g in hooks[event] for h in g["hooks"]}
        preserved = []
        for group in original.get(event, []):
            commands = [h for h in group.get("hooks", [])
                        if h.get("command") not in owned
                        and "shantytown.stats capture" not in h.get("command", "")]
            if commands:
                preserved.append({**group, "hooks": commands})
        hooks[event] = preserved + hooks[event]
    return json.dumps(cfg, indent=2) + "\n"


def _with_untracked_hook(text: str, role: str, root) -> str:
    """Inject the untracked-work PreToolUse nudge (aegis-fv2zc) — for NON-ADMIN
    roles only.

    WHY HERE, and not in --settings, is the SAME finding as _with_capture_hook
    above, and it is the reason that one moved: this consent file is re-applied
    on every launch, so it SELF-HEALS; `claude_settings_for_role` is emitted only
    on `role set`, and 693024d's wiring proved a hook delivered that way never
    collects fleet-wide because running agents never regenerate it. A governance
    hook that reaches nobody is not a governance hook. Measured on this
    deployment 2026-07-24: the capture hook delivered HERE is live in all 8
    agents' workspaces and collecting, while the --settings files predate it.

    ONE HOME, deliberately: Claude Code merges hooks from every settings source,
    so wiring the same command in both places fires it TWICE per tool call —
    double strikes, double warnings, and an escalation at half the threshold.

    ADMIN EXEMPT structurally: an administrator's consent file never carries the
    hook, so a coordinator cannot be warned for dispatching by a hook that does
    not exist for it. untracked.check() re-checks the role anyway, for the window
    where a promoted worker is still running its old settings.

    APPENDS rather than assigns: a template that ships its own PreToolUse entries
    keeps them. Idempotent even so — any previous untracked entry is dropped
    first, so re-provisioning cannot stack them.

    Never the reason provisioning fails: a non-JSON / non-dict template passes
    through verbatim, exactly like the capture injector.
    """
    if role == "administrator":
        return text
    from .runtime import _untracked_hook  # lazy: provision<->runtime hygiene
    try:
        cfg = json.loads(text)
    except ValueError:
        return text
    if not isinstance(cfg, dict):
        return text
    hooks = cfg.setdefault("hooks", {})
    kept = [e for e in hooks.get("PreToolUse", [])
            if not any("shantytown.untracked" in h.get("command", "")
                       for h in e.get("hooks", []))]
    hooks["PreToolUse"] = kept + [_untracked_hook(root)]
    return json.dumps(cfg, indent=2) + "\n"


def _with_stale_hook(text: str, role: str, root) -> str:
    """Inject the edit-time STALENESS advisory (aegis-ib65p decision 5).

    HERE, not in `claude_settings_for_role`, for the reason the two injectors
    above already record and that this codebase has now measured twice: this
    consent file is re-applied on EVERY launch and therefore self-heals, while
    `--settings` is emitted only on `role set` and never reaches an agent that
    is already running. A staleness guard that reaches nobody would be a
    particularly bad joke, since not reaching people is the entire bug.

    UNLIKE the untracked nudge, EVERY role gets this one, administrators
    included. That exemption exists there because a coordinator should not be
    scolded for dispatching rather than committing — a role-specific behaviour.
    Staleness is not role-specific: the incident that opened this bead was the
    COORDINATOR rebuilding a fix that already existed. Exempting the role it
    actually happened to would be exactly the wrong lesson.

    APPENDS and is idempotent — any previous entry is dropped first, so
    re-provisioning cannot stack it and fire it twice per tool call.
    """
    from .runtime import _stale_hook      # lazy: provision<->runtime hygiene
    try:
        cfg = json.loads(text)
    except ValueError:
        return text
    if not isinstance(cfg, dict):
        return text
    hooks = cfg.setdefault("hooks", {})
    kept = [e for e in hooks.get("PreToolUse", [])
            if not any("shantytown.stale_guard" in h.get("command", "")
                       for h in e.get("hooks", []))]
    hooks["PreToolUse"] = kept + [_stale_hook(root)]
    return json.dumps(cfg, indent=2) + "\n"


def _with_precompact_hook(text: str, role: str, root) -> str:
    """Inject the PreCompact checkpoint (aegis-902vnu — the operator: "you should be
    handing off before compaction same with all st agents").

    HERE for the third time and the same measured reason: this consent file is
    re-applied on every launch and therefore self-heals, while --settings is
    emitted once at `role set` and never reaches a running agent. This one has
    the sharpest version of that argument — the population it must reach is
    precisely the long-lived sessions, i.e. the ones that have been running
    since before any settings regeneration.

    EVERY ROLE, administrators included, and that is the directive's own word:
    "all st agents", coordinator included. The untracked nudge exempts admins
    because being scolded for dispatching is role-specific; losing your
    reasoning to a summary is not.

    APPENDS and is idempotent — any previous entry is dropped first, so
    re-provisioning cannot stack it and fire two checkpoints per boundary.

    NOTE for the codex half of the bead: codex has no PreCompact event, so this
    injector is Claude-only by construction. Codex is covered by the pre-cycle
    gate in cycle.py instead, not by a second copy of this.
    """
    from .runtime import _precompact_hook     # lazy: provision<->runtime hygiene
    try:
        cfg = json.loads(text)
    except ValueError:
        return text
    if not isinstance(cfg, dict):
        return text
    hooks = cfg.setdefault("hooks", {})
    kept = [e for e in hooks.get("PreCompact", [])
            if not any("shantytown.precompact" in h.get("command", "")
                       for h in e.get("hooks", []))]
    hooks["PreCompact"] = kept + [_precompact_hook(root)]
    return json.dumps(cfg, indent=2) + "\n"


def _refresh_failure_hook(card, root, settings_path) -> None:
    """Provision must repair the artifact launch selects, not just new templates.

    Refresh only this owned hook: a full shared-role regeneration could change
    an administrator's scoped policy or an operator's unrelated settings.
    """
    from .harness import name_for
    from .runtime import stop_failure_hooks
    import shlex
    if card is None or settings_path is None or name_for(card, root=root) != "claude":
        return
    from .ephemeral import is_ephemeral_name
    if is_ephemeral_name(card.name):
        # A SPAWN NEVER REWRITES SHARED ROLE SETTINGS (aegis-c01c.2 review). The
        # worker file is the crew's; a spawn run from an uninstalled checkout
        # repointed lex's StopFailure hook at a temporary venv.
        return
    path = Path(settings_path)
    try:
        cfg = json.loads(path.read_text())
        hooks = cfg.setdefault("hooks", {})
        groups = hooks.get("StopFailure", [])
        if not isinstance(hooks, dict) or not isinstance(groups, list):
            raise ValueError("invalid hook container")
        kept = []
        for group in groups:
            commands = []
            for hook in group["hooks"]:
                try:
                    command = hook.get("command", "")
                    argv = shlex.split(command) if isinstance(command, str) else []
                except ValueError:
                    argv = []
                owned = (len(argv) >= 3 and argv[1:3] == ["-m", "shantytown.stop_failure"]
                         and re.fullmatch(r"(?:python|pypy)(?:\d+(?:\.\d+)*)?", Path(argv[0]).name))
                if not owned:
                    commands.append(hook)
            if commands:
                kept.append({**group, "hooks": commands})
        wanted = kept + stop_failure_hooks(root)
        if groups != wanted:
            hooks["StopFailure"] = wanted
            write_text_atomic(path, json.dumps(cfg, indent=2) + "\n")
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ProvisionError(f"cannot refresh StopFailure settings: {exc}") from None


def _workspace_capture(text: str, root, settings_path=None, *, card=None) -> str:
    """Fill missing role capture registrations, never count an event twice.

    The launcher passes the actual selected settings file (including per-agent
    overrides). Old settings keep their workspace fallback; freshly emitted
    settings own capture even on a host that has never configured an MCP kit.
    """
    _refresh_failure_hook(card, root, settings_path)
    role_hooks = {}
    if settings_path is not None:
        try:
            role_hooks = json.loads(Path(settings_path).read_text()).get("hooks", {})
        except (OSError, ValueError, AttributeError):
            pass
    rendered = _with_capture_hook(text, root)
    try:
        cfg = json.loads(rendered)
    except ValueError:
        return rendered
    if not isinstance(cfg, dict) or not isinstance(role_hooks, dict):
        return rendered
    from .runtime import _capture_cmd, incident_recall_hooks
    # Old role artifacts must acquire recall through normal provisioning too.
    # Claude combines role and workspace hooks, so keep exactly one owner.
    recall = incident_recall_hooks("claude")
    recall_command = recall[0]["hooks"][0]["command"]
    role_has_recall = any(
        not g.get("matcher") and any(h.get("command") == recall_command
                                    for h in g.get("hooks", []))
        for g in role_hooks.get("UserPromptSubmit", []))
    prompt = []
    for group in cfg.setdefault("hooks", {}).get("UserPromptSubmit", []):
        commands = [h for h in group.get("hooks", [])
                    if "shantytown.incident_recall" not in h.get("command", "")]
        if commands:
            prompt.append({**group, "hooks": commands})
    cfg["hooks"]["UserPromptSubmit"] = prompt + ([] if role_has_recall else recall)
    if card is not None:
        # Scoped provisioning must reach the selected workspace even when its
        # launch-time role artifact predates the opt-in hook. Never re-render a
        # shared role file to activate one administrator's trial.
        from . import config as config_mod
        from .harness import name_for
        from .runtime import admin_budget_prompt_hooks, _hook_interpreter
        import shlex
        policy, error = config_mod.load_or_default(root)
        selected = (not error and card.name in policy.admin_wake_budget.agents
                    and name_for(card, root=root) == "claude")
        budget = admin_budget_prompt_hooks(card.role, root) if selected else []
        # Match the generated invocation at this root, including when OFF no
        # longer emits it. A module mention is not ownership of a custom hook.
        owned_budget_command = (
            f"{_hook_interpreter()} -m shantytown.admin_wake_budget --root "
            + shlex.quote(str(Path(root).resolve())))
        kept = []
        for group in cfg["hooks"]["UserPromptSubmit"]:
            commands = [hook for hook in group.get("hooks", [])
                        if not (hook.get("type") == "command"
                                and hook.get("command") == owned_budget_command)]
            if commands:
                kept.append({**group, "hooks": commands})
        from .runtime import notice_prompt_hooks
        cfg["hooks"]["UserPromptSubmit"] = notice_prompt_hooks(kept + budget, card.name, root)
    command = _capture_cmd(root)["command"]
    for event, groups in role_hooks.items():
        if not isinstance(groups, list):
            continue
        # Only a match-all registration to this store replaces the fallback.
        if not any(isinstance(g, dict) and
                   (event == "Stop" and not g.get("matcher") or
                    event != "Stop" and g.get("matcher") == ".*") and
                   any(h.get("command") == command for h in g.get("hooks", [])
                       if isinstance(h, dict)) for g in groups):
            continue
        kept = []
        for group in cfg.get("hooks", {}).get(event, []):
            commands = [h for h in group.get("hooks", [])
                        if "shantytown.stats capture" not in h.get("command", "")]
            if commands:
                kept.append({**group, "hooks": commands})
        cfg["hooks"][event] = kept
    _drop_hooks_the_role_file_owns(cfg, role_hooks)
    return json.dumps(cfg, indent=2) + "\n"


def _drop_hooks_the_role_file_owns(cfg: dict, role_hooks: dict) -> None:
    """ONE OWNER PER HOOK: remove from the workspace file every hook the agent's
    role file already carries (same event, same matcher, same command once
    $HOME forms are expanded). One owner per hook: identical text in both files
    is de-duplicated by the harness (measured), but a different spelling of the
    same command is not and would run twice, and either way `st ops hooks check`
    wants a single owner.

    This is what lets a registered hook bundle take over a hook provisioning
    still injects here (aegis-68j0ys): once the bundle renders it into the role
    file, the workspace copy is dropped on the next launch. Where no bundle
    supplies it, the role file lacks it and the workspace keeps it, so nothing
    is lost on a host that has not registered the bundle. Nothing here names a
    tool; it compares hooks."""
    from .hook_bundles import _commands_in
    hooks = cfg.get("hooks")
    if not isinstance(hooks, dict):
        return
    for event, groups in list(hooks.items()):
        owned = _commands_in(role_hooks.get(event)) if isinstance(role_hooks.get(event), list) else set()
        if not owned or not isinstance(groups, list):
            continue
        kept = []
        for group in groups:
            if not isinstance(group, dict):
                kept.append(group)
                continue
            rest = [h for h in group.get("hooks", [])
                    if not (isinstance(h, dict) and isinstance(h.get("command"), str)
                            and _commands_in([{"matcher": group.get("matcher"), "hooks": [h]}]) <= owned)]
            if rest:
                kept.append({**group, "hooks": rest})
        hooks[event] = kept


def _record_task_consent(card: Agent, root, ws: Path, body: str) -> None:
    """Bind job trust to consent bytes emitted by this provisioning call."""
    from . import ephemeral as eph
    # Every harness faces the post-provision trust guard, including Codex,
    # whose template may emit this file even though Codex does not read it.
    if not eph.is_ephemeral_name(card.name):
        return
    with eph.lock(root):
        rec = eph.read(root, card.name)
        if not rec:
            return
        if (rec.get("harness") != card.harness or not rec.get("workspace")
                or Path(rec["workspace"]).resolve() != ws.resolve()
                or rec.get("state") not in (eph.LAUNCHING, eph.LIVE)):
            raise ProvisionError("job consent does not match the launching job")
        path = ws / ".claude" / CONSENT_TEMPLATE
        emitted = body.encode("utf-8")
        if (path.is_symlink() or path.parent.is_symlink()
                or path.read_bytes() != emitted):
            raise ProvisionError("job consent differs from the bytes just provisioned")
        # Every job needs provenance, even when its harness has no per-PR
        # allowlist to reapply. A NULL hash rejected clean triage launches.
        import hashlib
        rec["kit_settings_sha256"] = hashlib.sha256(emitted).hexdigest()
        eph.write(root, rec)


def _record_job_kit_file(card: Agent, root, ws: Path, rel: str, body: str | None) -> None:
    """Record the sha256 of a harness workspace file st just wrote into an
    ephemeral job's worktree (agy's .agents/hooks.json and mcp_config.json), so
    the trust guard admits exactly st's own bytes and nothing else at that path.

    Without it the guard refused st's own agy kit as foreign and the job never
    started (aegis-j550, eph-task-ed2827). Same rules as _record_job_mcp: no
    record, another workspace, a symlink or different bytes on disk records
    nothing, and the guard then refuses the file. body None means the writer
    merged in content st did not produce (agy.project_hooks/project_mcp): that
    records nothing too, so foreign hooks still refuse as they did before."""
    from . import ephemeral as eph
    if body is None or not eph.is_ephemeral_name(card.name) or rel not in eph.KIT_FILES:
        return
    import hashlib
    with eph.lock(root):
        rec = eph.read(root, card.name)
        if (not rec or not rec.get("workspace")
                or Path(rec["workspace"]).resolve() != ws.resolve()):
            return
        target = ws / rel
        if target.is_symlink() or target.read_bytes() != body.encode("utf-8"):
            return
        files = rec.get("kit_files_sha256") if isinstance(rec.get("kit_files_sha256"), dict) else {}
        rec["kit_files_sha256"] = {**files, rel: hashlib.sha256(body.encode("utf-8")).hexdigest()}
        eph.write(root, rec)


def _record_job_mcp(card: Agent, root, ws: Path, rendered: str, kit=None, source=None) -> None:
    """Record the sha256 of the .mcp.json just published into an ephemeral
    job's workspace, so the trust guard admits exactly st's own bytes.

    The guard used to admit any .mcp.json whose server NAMES were the kit's,
    so a planted file reusing a kit name with its own command would have been
    trusted (aegis-8et). No record, or a record for another workspace, records
    nothing: the guard then refuses the file, failing closed.

    With `kit` (the CREW kit server names this provisioning loaded, before any
    job-only server was merged in) it also writes a receipt for the launch
    guard's outage fallback: the published names split into crew-kit and
    job-only, the job spec digest that authorized the job-only ones, and the
    kit source identity. Only job-only names the job's hash-valid spec binds
    are receipted; anything else writes no receipt, so the fallback refuses."""
    from . import ephemeral as eph
    if not eph.is_ephemeral_name(card.name):
        return
    import hashlib
    with eph.lock(root):
        rec = eph.read(root, card.name)
        if (not rec or not rec.get("workspace")
                or Path(rec["workspace"]).resolve() != ws.resolve()):
            return
        target = mcp_path(ws, card.name)
        if target.is_symlink() or target.read_bytes() != rendered.encode("utf-8"):
            return
        rec["kit_mcp_sha256"] = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
        rec.pop("kit_mcp_receipt", None)
        if kit is not None:
            names = set(servers_in_text(rendered))
            crew, job = names & set(kit), names - set(kit)
            spec = rec.get("jobspec") if isinstance(rec.get("jobspec"), dict) else {}
            if job <= eph._bound_job_servers(rec):
                rec["kit_mcp_receipt"] = {
                    "kit": sorted(crew), "job": sorted(job),
                    "jobspec_sha256": spec.get("sha256") if job else None,
                    "source": source}
        eph.write(root, rec)


def _provision_capture_without_kit(card: Agent, root, ws: Path, settings_path) -> None:
    if card.harness == "codex":
        return  # Codex's config was refreshed above; it does not read this file.
    path = ws / ".claude" / CONSENT_TEMPLATE
    text = path.read_text() if path.is_file() else "{}"
    path.parent.mkdir(parents=True, exist_ok=True)
    body = _workspace_capture(text, root, settings_path, card=card)
    path.write_text(body)
    _record_task_consent(card, root, ws, body)


def headerless_quipu(servers: dict) -> list[str]:
    """Names of DIRECT quipu MCP entries that lack a headersHelper (aegis-g034ts).

    Quipu requires a bearer for writes. The two safe shapes are the homelab proxy,
    which holds the credential server-side, and a direct entry whose
    headersHelper prints the header at connect time, so the secret is never
    written into any config. A direct entry without one either 401s on its first
    write (the aegis-nvw6ye Mac failure) or carries the token in the file.

    Measured 2026-09-30: 0 such entries across 115 emitted kit files on the worker host.
    This is a regression guard. An entry is direct when its URL host is a quipu
    host OR its server NAME is quipu* (aegis-w35nwd): a quipu at an IP or at
    localhost:3030, which is where a Mac's local quipu serves, has no quipu in
    its hostname and was emitted. A stdio server has no URL and is out of
    scope, and the proxy is named homelab, not quipu.
    """
    from urllib.parse import urlparse
    out = []
    for name, cfg in (servers or {}).items():
        if not isinstance(cfg, dict) or not isinstance(cfg.get("url"), str):
            continue
        host = (urlparse(cfg["url"]).hostname or "").lower()
        direct = host.split(".")[0].startswith("quipu") or str(name).lower().startswith("quipu")
        if direct and not cfg.get("headersHelper"):
            out.append(name)
    return sorted(out)


def _refresh_opencode_bridge(card, root, settings_path):
    """Refresh the actual launch artifact, including stores without an MCP kit."""
    if card.harness != "opencode":
        return
    from .harness import get
    from .opencode import config_path
    selected = settings_path or config_path(card, root)
    try:
        get("opencode").provision(str(selected), root=root)
    except (OSError, ValueError) as exc:
        raise ProvisionError(f"cannot refresh OpenCode bridge: {exc}") from None


def _skill_parent(link: Path, what: str) -> Path:
    # First provision may lack runtime directories. Resolve the existing
    # prefix strictly so a dangling link or inaccessible directory cannot
    # masquerade as a missing directory on a non-strict resolve.
    parent = link.parent
    try:
        while True:
            try:
                parent.lstat()
            except FileNotFoundError:
                if parent == parent.parent:
                    raise
                parent = parent.parent
            else:
                return parent.resolve(strict=True) / link.parent.relative_to(parent)
    except (OSError, RuntimeError) as exc:
        raise ProvisionError(f"{what} parent unavailable: {link.name}") from exc


def _skill_ownership(card, link, projection, what):
    parent = _skill_parent(link, what)
    # Probe the recorded location itself, even when the final symlink
    # resolves to a different repository path. Keep the lexical check too.
    location = parent / link.name
    owned = protected(card, location, projection=projection)
    if location != link and not owned:
        owned = protected(card, link, projection=projection)
    return owned, parent


def _record_job_skills(card, root, ws, manifest):
    # The workspace receipt alone cannot vouch for an external target once
    # the last canonical source has disappeared from the manifest.
    from . import ephemeral as eph
    with eph.lock(root):
        rec = eph.read(root, card.name)
        if rec and rec.get("workspace") and Path(rec["workspace"]).resolve() == ws.resolve():
            rec["skill_targets"] = {name: str(src) for name, src in manifest.sources(ws)}
            eph.write(root, rec)


def _verify_retired_link(base, link, expected):
    parent = base
    for part in link.parent.relative_to(base).parts:
        parent /= part
        if parent.is_symlink():
            raise ProvisionError(f"retired skill parent is a symlink: {link.name}")
    if os.readlink(link) != expected:
        raise ProvisionError(f"retired skill link changed: {link.name}")


def _revoke_job_skills(card, root, ws, missing):
    """A rejected profile can lose access but must never install a partial kit."""
    from . import ephemeral as eph
    from .job_tools import settings_target

    rec = eph.read(root, card.name)
    if (not rec or not rec.get("workspace") or Path(rec["workspace"]).resolve() != ws.resolve()
            or rec.get("harness") != card.harness):
        raise ProvisionError("retired skill workspace does not match job")
    targets = rec.get("skill_targets", {})
    if not isinstance(targets, dict) or not missing.intersection(targets):
        return
    receipt = ws / tooling.RECEIPT
    try:
        if receipt.is_symlink() or json.loads(receipt.read_text()) != {"skills": targets}:
            raise ProvisionError("retired skill receipt does not match job")
        pending = []
        for name in sorted(missing.intersection(targets)):
            source = targets[name]
            paths = [(ws, ws.joinpath(*runtime, name), source)
                     for runtime in (SKILLS_RUNTIME, CODEX_SKILLS_RUNTIME)]
            if card.harness == "codex":
                home = settings_target(root, card).parent
                paths.append((Path(root), home / "skills" / name,
                              str(ws.absolute().joinpath(*CODEX_SKILLS_RUNTIME, name))))
            for base, link, expected in paths:
                try:
                    _verify_retired_link(base, link, expected)
                except FileNotFoundError:
                    continue
                if base == ws and protected(card, link, projection=source):
                    raise ProvisionError(f"repository-owned retired skill: {name}")
                pending.append((base, link, expected))
        # Validate both runtimes and the private home before the first unlink.
        for base, link, expected in pending:
            _verify_retired_link(base, link, expected)
            link.unlink()
    except (OSError, ValueError) as exc:
        raise ProvisionError(f"cannot verify retired job skills: {exc}") from exc


def _retired_checks(card: Agent, retired, previous, roots):
    """Check every retired skill link before any write: (link, owned, parent).

    The receipt naming each retired link's target lives in the worktree, where
    the job can write it. A target counts as st's own projection only under a
    directory st projects skills from today (``roots``); any other target
    keeps the resolved check and refuses. A refusal on any link leaves every
    link, the first ones included, where it was.
    """
    keep = []
    for link in retired:
        target = previous.get(link.name)
        projection = None
        if isinstance(target, str) and Path(target).is_absolute():
            resolved = Path(target).resolve()
            if any(resolved != r and resolved.is_relative_to(r) for r in roots):
                projection = resolved
        try:
            owned, parent = _skill_ownership(card, link, projection, "retired skill link")
        except LeavesWorkspace:
            raise ProvisionError(
                f"retired skill link leaves workspace: {link.name}") from None
        except ValueError as exc:
            raise ProvisionError(f"{exc}: {link.name}") from None
        keep.append((link, owned, parent))
    return keep


def _parent_unchanged(ws: Path, link: Path, first: Path, what: str) -> None:
    """Refuse a link write whose parent no longer resolves where it was checked.

    The ownership check runs before any write, and instruction updates and
    earlier links are written between it and this link: a skills directory
    swapped for a link outside in that interval put the unlink outside the
    worktree. What remains is the interval between this resolve and the
    mkdir, unlink or symlink call itself, which walk the path by name again.
    """
    now = _skill_parent(link, what)
    if now != first or not now.is_relative_to(ws.resolve()):
        raise ProvisionError(f"{what} parent changed before write: {link.name}")


def _checked_retired_links(card, ws, manifest, retired):
    if not retired:
        return []
    previous = json.loads((ws / tooling.RECEIPT).read_text())["skills"]
    roots = {src.resolve().parent for _, src in manifest.sources(ws)}
    return _retired_checks(card, retired, previous, roots)


def _unlink_retired(ws, keep):
    for link, owned, parent in keep:
        if not owned:
            _parent_unchanged(ws, link, parent, "retired skill link")
            link.unlink()


@record_projection
def provision(card: Agent, root, *, secrets=None, settings_path=None,
              require_manifest=False) -> list[str]:
    """Equip the agent's workspace. Returns the server names it can now reach.

    IDEMPOTENT: re-rendering the same template with the same secrets rewrites the
    same bytes. It is safe on an already-provisioned agent, which matters because
    the caller is a launcher that runs every time an agent starts.
    """
    from .harness import name_for
    from dataclasses import replace as replace_card
    card = replace_card(card, harness=name_for(card, root))
    if not card.workspace:
        _refresh_opencode_bridge(card, root, settings_path)
        return []                       # no workspace elected — no workspace kit
    ws = Path(card.workspace).expanduser()
    if not ws.is_dir():
        raise ProvisionError(
            f"cannot provision {card.name}: workspace {ws} does not exist. "
            f"ensure_workspace runs first, and refuses before this is reached.")

    for rel in (".claude/" + CONSENT_TEMPLATE, ".agents/hooks.json",
                ".agents/mcp_config.json", tooling.RECEIPT):
        if protected(card, ws / rel):
            raise ProvisionError("repository-owned runtime kit destination; refusing to overwrite")

    # A role config is shared by all agents in that role. A named credential
    # must never be projected into it, including through a per-agent symlink.
    if card.harness in ("codex", "opencode"):
        from .provision_credentials import agent_overrides
        from .crew_credentials import selection as crew_selection
        try:
            named = (bool(agent_overrides(root, card.name)) if secrets is None else False)
            named = named or crew_selection(root, card.name) is not None
        except (OSError, ValueError) as exc:
            raise ProvisionError(str(exc)) from None
        if named:
            filename = "config.toml" if card.harness == "codex" else "opencode.json"
            parent = Path(root) / "settings" / card.harness
            config = parent / f"agent-{card.name}" / filename
            if (not config.is_file()
                    or any(p.resolve() == config.resolve() for p in parent.glob("*/" + filename)
                           if p != config)
                    or (settings_path is not None
                        and Path(settings_path).resolve() != config.resolve())):
                program = "Codex" if card.harness == "codex" else "OpenCode"
                raise ProvisionError(f"named credentials require an independent per-agent {program} config")

    # Establish the authority before touching any realized kit. A graph outage
    # must never silently fall back to a stale, locally consistent template.
    try:
        from . import config as config_mod, instructions
        from .harness import name_for
        instruction_cfg = config_mod.load(root, refresh_source=True)
        instruction_plan = instructions.prepare(ws, card, instruction_cfg,
                                                harness=name_for(card, root))
        manifest = (tooling.load(root, last_good=True)
                    if instruction_cfg.source_document is not None else tooling.load(root))
        from .job_tools import selected as job_profile, filter_manifest
        profile = job_profile(root, card.name)
        # The crew kit as loaded, BEFORE the job profile merges in its job-only
        # servers: the job MCP receipt keeps the two authorities apart.
        crew_kit = sorted(manifest.mcp) if manifest is not None else None
        if manifest is not None:
            if profile is not None:
                missing = set(profile["skills"]) - manifest.skills.keys()
                if missing:
                    _revoke_job_skills(card, root, ws, missing)
            manifest = filter_manifest(manifest, profile)
        if require_manifest and (manifest is None or not manifest.mcp):
            raise ProvisionError(
                "registration requires a nonempty Quipu tooling manifest; "
                "configure SHANTY_TOOLING_MANIFEST in the deployment first")
        from . import legacy_capture
        capture_proof = legacy_capture.inspect(ws, manifest, settings_path)
        updates = tooling.instruction_updates(ws, manifest) if manifest is not None else {}
        for path, text in instruction_plan.updates.items():
            updates[path] = (tooling.instruction_text(text, manifest.instructions)
                             if manifest is not None else text)
        retired = tooling.retired_links(ws, manifest) if manifest is not None else []
    except tooling.ToolingUnavailable as exc:
        raise SourceUnavailable(str(exc)) from None
    except (tooling.ToolingError, config_mod.ConfigError, ValueError) as e:
        raise ProvisionError(str(e)) from None
    try:
        legacy_capture.record(ws, capture_proof)
    except (OSError, ValueError):
        raise ProvisionError("legacy session-capture receipt cannot be recorded") from None
    from .workspace_kit import exclude_projections
    try:
        exclude_projections(ws)
    except (OSError, ValueError) as error:
        raise ProvisionError(str(error)) from None
    template = json.dumps({"mcpServers": manifest.mcp}) if manifest is not None else None
    rendered = None
    canonical_consent = None
    if manifest is not None:
        consent_path = provision_dir(root) / CONSENT_TEMPLATE
        if consent_path.is_file():
            canonical_consent = _manifest_consent(consent_path.read_text(), manifest)
        elif card.harness not in ("codex", "opencode", "agy"):
            raise ProvisionError("canonical MCP consent template is missing")
        rendered = json.dumps(_render_manifest(manifest, secrets if secrets is not None else load_secrets(root, template, agent=card.name)))
        try:
            json.loads(rendered)
        except ValueError:
            raise ProvisionError("rendered tooling MCP is not valid JSON") from None
        if card.harness == "codex":
            config = _codex_config(card, root)
            if config is None:
                raise ProvisionError("cannot project tooling: Codex config is missing")
            try:
                tomllib.loads(config.read_text())
            except (OSError, ValueError):
                raise ProvisionError("cannot project tooling: Codex config is unreadable") from None
        from .ephemeral import is_ephemeral_name
        job = is_ephemeral_name(card.name)
        # A missing remaining source must not keep a withdrawn crew skill live.
        if not job:
            _unlink_retired(ws, _checked_retired_links(card, ws, manifest, retired))
        parents = {}
        for name, src in manifest.sources(ws):
            if not (src / "SKILL.md").is_file():
                raise ProvisionError(f"canonical skill source unavailable: {name}")
            for runtime in (SKILLS_RUNTIME, CODEX_SKILLS_RUNTIME):
                link = ws.joinpath(*runtime, name)
                try:
                    owned, parents[link] = _skill_ownership(card, link, src, "skill link")
                except LeavesWorkspace:
                    # Not st's own projection: a link to some other place
                    # outside the worktree is never written through.
                    raise ProvisionError(f"skill destination leaves workspace: {name}") from None
                except ValueError as exc:
                    raise ProvisionError(f"{exc}: {name}") from None
                if owned:
                    raise ProvisionError(f"repository-owned skill destination: {name}")
                if link.exists() and not link.is_symlink():
                    raise ProvisionError(f"refusing to replace personal skill: {name}")
        if job:
            keep = _checked_retired_links(card, ws, manifest, retired)
        for path, text in updates.items():
            if protected(card, path):
                continue
            if not path.is_file() or path.read_text() != text:
                write_text_atomic(path, text)
        for name, src in manifest.sources(ws):
            for runtime in (SKILLS_RUNTIME, CODEX_SKILLS_RUNTIME):
                link = ws.joinpath(*runtime, name)
                _parent_unchanged(ws, link, parents[link], "skill link")
                link.parent.mkdir(parents=True, exist_ok=True)
                _parent_unchanged(ws, link, parents[link], "skill link")
                if link.is_symlink():
                    try:
                        target = link.resolve(strict=True)
                    except FileNotFoundError:
                        # A dangling link can be repaired. Other lookup errors
                        # must never turn an unreadable link into a mismatch.
                        target = None
                    except (OSError, RuntimeError) as exc:
                        raise ProvisionError(f"skill link target unavailable: {name}") from exc
                    try:
                        source = src.resolve(strict=True)
                    except (OSError, RuntimeError) as exc:
                        raise ProvisionError(f"canonical skill source unavailable: {name}") from exc
                    if target == source:
                        continue
                    _parent_unchanged(ws, link, parents[link], "skill link")
                    link.unlink()
                _parent_unchanged(ws, link, parents[link], "skill link")
                link.symlink_to(src)
        if job:
            _unlink_retired(ws, keep)
        (ws / tooling.RECEIPT).write_text(json.dumps({"skills": {
            name: str(src) for name, src in manifest.sources(ws)}}) + "\n")

    if card.harness == "agy":
        from .agy import project_hooks, selected_config
        body = project_hooks(ws, settings_path or selected_config(card, root))
        _record_job_kit_file(card, root, ws, ".agents/hooks.json", body)

    # SKILLS FIRST, and outside every early return below: a store that defines no
    # MCP template still has a workspace full of skills the runtime cannot see,
    # and the skill links depend on nothing but the clone itself.
    if manifest is None:
        for path, text in updates.items():
            if not protected(card, path):
                write_text_atomic(path, text)
        for source in _skill_sources(ws):
            for runtime in (SKILLS_RUNTIME, CODEX_SKILLS_RUNTIME):
                if protected(card, ws.joinpath(*runtime, source.name)):
                    raise ProvisionError("repository-owned skill destination; refusing to overwrite")
        link_skills(ws)
        if not any(protected(card, ws / name) for name in ("AGENTS.md", "CLAUDE.md")):
            link_instructions(ws, card.harness)

    if profile is not None:
        from .job_tools import prune_skills
        try:
            prune_skills(ws, profile)
        except ValueError as exc:
            raise ProvisionError(str(exc)) from None

        if card.harness == "codex" and manifest is not None:
            _codex_job_skills(card, root, manifest, repair=True)
        if manifest is not None:
            _record_job_skills(card, root, ws, manifest)

    # Codex does not read Claude Code's workspace consent file.  Its equivalent
    # self-healing channel is the config.toml selected by the card, so refresh
    # the workspace hooks here on every launch (aegis-jlmqn).  Prefer a per-agent
    # override exactly as the launcher does, then fall back to the role artifact.
    from .ephemeral import is_ephemeral_name
    # A SPAWN NEVER REWRITES SHARED ROLE SETTINGS (aegis-g9w review of #411):
    # the #406 guard covered only the Claude StopFailure refresh. This block
    # re-rendered the shared codex worker config.toml with the SPAWNING st's
    # interpreter, so a spawn from a checkout repointed every codex worker's
    # hooks at a temporary venv. An ephemeral card reads the role file as is.
    if card.harness == "codex" and not is_ephemeral_name(card.name):
        from . import codex as codex_mod
        config = _codex_config(card, root)
        if config is not None:
            before = config.read_text()
            after = codex_mod.with_workspace_hooks(before, card.role, root, agent=card.name)
            if after != before:
                config.write_text(after)

    d = provision_dir(root)
    tmpl = d / MCP_TEMPLATE
    if manifest is None and not tmpl.is_file():
        # NO KIT DEFINED is not a HALF kit, and a DELETED kit is neither (GitHub
        # #36). Three states, and the old code collapsed the last two into a note:
        #
        #   no provision dir at all   -> this store wants no MCP servers. Launch.
        #                                Refusing here would break every install
        #                                that is not ours.
        #   dir exists, is EMPTY      -> same: nothing has ever been configured.
        #   dir exists WITH content   -> the store DOES provision (secrets, a
        #                                consent template, anything), and the MCP
        #                                template is GONE. That is a deletion, and
        #                                launching produces the half-equipped agent
        #                                this module's own contract forbids.
        #
        # The third case is a REFUSAL. provision.py opens by saying every rule here
        # is "a refusal rather than a warning"; this was the one path that was not,
        # and it is the one that fires when the whole kit disappears.
        siblings = sorted(x.name for x in d.iterdir()) if d.is_dir() else []
        if siblings:
            raise ProvisionError(
                f"cannot provision {card.name}: {d} exists and holds "
                f"{', '.join(siblings)}, but {MCP_TEMPLATE} is MISSING. This store "
                f"DOES define a kit, so the template was deleted or renamed rather "
                f"than never written — and launching now would create a "
                f"half-equipped agent that looks identical to a healthy one on "
                f"every surface. Restore {tmpl}, or empty {d} to declare that this "
                f"fleet wants no MCP servers.")
        _provision_capture_without_kit(card, root, ws, settings_path)
        _refresh_opencode_bridge(card, root, settings_path)
        return []

    if rendered is None:
        template_text = tmpl.read_text()
        crew_kit = servers_in_text(template_text)
        rendered = render(template_text, secrets if secrets is not None
                          else load_secrets(root, agent=card.name))
    from . import mcp_limits
    try:
        from .job_tools import filter_servers
        from . import lead_mini
        selected_kit = lead_mini.project(json.loads(rendered), root, card)
        selected_kit["mcpServers"] = filter_servers(selected_kit.get("mcpServers", {}), profile)
        rendered = json.dumps(mcp_limits.project(selected_kit, root, card.name), indent=2)
        from .crew_credentials import project as project_credentials
        credential_kit = json.loads(rendered)
        credential_kit["mcpServers"] = project_credentials(
            credential_kit["mcpServers"], root, card.name, card.harness)
        credential_kit["mcpServers"] = _job_kit_constraints(
            card, root, credential_kit["mcpServers"], profile)
        rendered = json.dumps(credential_kit, indent=2)
    except (OSError, ValueError, TypeError) as exc:
        raise ProvisionError(f"invalid MCP containment policy: {exc}") from exc
    from .job_tools import anonymous_read_servers
    effective_servers = json.loads(rendered).get("mcpServers", {})
    # A projection may change credentials or wrap commands, but must never
    # publish or record a broader kit, even if read-back would catch it.
    want = sorted(profile["mcp_servers"]) if profile is not None else crew_kit
    if sorted(effective_servers) != want:
        raise ProvisionError(
            f"refusing to provision {card.name}: projected MCP servers "
            f"{sorted(effective_servers)} differ from the selected kit {want}")
    anonymous = anonymous_read_servers(effective_servers, profile)
    if (bare := [name for name in headerless_quipu(effective_servers) if name not in anonymous]):
        raise ProvisionError(
            f"cannot provision {card.name}: the kit declares a DIRECT quipu MCP "
            f"entry without headersHelper ({', '.join(bare)}). Quipu writes need a "
            f"bearer, and this shape either 401s or carries the secret in the file. "
            f"Route through the homelab proxy, or add a headersHelper that prints "
            f"the header at connect time.")
    target = mcp_path(ws, card.name)
    # Create privately BEFORE writing secret bytes, then atomically publish.
    # chmod after write leaves a newly created file readable for that window.
    with tempfile.NamedTemporaryFile(mode="w", dir=ws, delete=False) as tmp:
        temporary = Path(tmp.name)
        try:
            tmp.write(rendered)
            tmp.close()
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
    _record_job_mcp(card, root, ws, rendered,
                    kit=crew_kit,
                    source=tooling.source_identity(root) if manifest is not None else None)
    _project_codex_mcp(card, root, rendered, template)
    if card.harness == "agy":
        from .agy import project_mcp
        # A profiled job's kit is exactly the selected servers; never merge in
        # whatever an earlier projection left in the workspace.
        body = project_mcp(card, root, rendered, replace=template is not None or profile is not None)
        _record_job_kit_file(card, root, ws, ".agents/mcp_config.json", body)
    if card.harness == "opencode" and profile is None:
        # A profiled job's kit goes into its own job config at launch compose
        # (job_tools.prepare_settings); writing it here would put one job's kit
        # into the role file every opencode agent in that role shares.
        from .opencode import project_mcp
        project_mcp(card, root, rendered, replace=template is not None)

    consent = d / CONSENT_TEMPLATE
    if consent.is_file():
        out = ws / ".claude"
        out.mkdir(parents=True, exist_ok=True)
        text = canonical_consent if canonical_consent is not None else (render(consent.read_text(), {"SERVERS": ""}) if "${SERVERS}"
                in consent.read_text() else consent.read_text())
        final = _with_job_root_deny(_with_precompact_hook(
            _with_stale_hook(
                _with_untracked_hook(
                    _workspace_capture(_consent_for_role(text, card.role), root,
                                       settings_path, card=card),
                    card.role, root),
                card.role, root),
            card.role, root), card, root)
        (out / CONSENT_TEMPLATE).write_text(final)
        _record_task_consent(card, root, ws, final)
    else:
        _provision_capture_without_kit(card, root, ws, settings_path)

    got = servers_in(target)
    if got != want:
        raise ProvisionError(
            f"provisioned {card.name} but the written file lists {got}, not the "
            f"template's {want}. Refusing to report a kit we did not verify.")
    if manifest is not None:
        gaps = _manifest_gaps(card, root, manifest, secrets)
        if gaps:
            raise ProvisionError("provisioned tooling failed verification: " + ", ".join(gaps))
    _refresh_opencode_bridge(card, root, settings_path)
    return got
