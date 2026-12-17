"""Read the canonical tooling manifest and project its instruction block.

Opt in with SHANTY_TOOLING_MANIFEST (an entity IRI) in deployment [env].
That entity's rdf:value is one versioned JSON document. Existing deployments
remain fresh-only. Provisioning with the new validated config source can use a
source-bound last-good snapshot with an explicit freshness warning.
Secrets stay in provision/secrets.env; the graph contains placeholders only.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import warnings

from .answer import CouldNotLook, PartialAnswer
from .deployment import deployment_default
from .quipu import QuipuRegistry, QuipuQueryRejected


class ToolingError(RuntimeError):
    """Cannot establish or realize the canonical tooling content."""


class ToolingUnavailable(ToolingError):
    """The tooling source NEVER ANSWERED (no connection, timeout): it says
    nothing about the kit. Only this may let a launch guard fall back to what
    provisioning recorded. An answer that is empty, rejected, truncated or
    malformed is a definite ToolingError and must refuse."""


BEGIN = "<!-- shantytown:tooling begin -->"
END = "<!-- shantytown:tooling end -->"
VALUE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#value"
RECEIPT = ".shantytown-tooling.json"


@dataclass(frozen=True)
class Manifest:
    entity: str
    mcp: dict
    skills: dict[str, str]
    instructions: str

    def sources(self, workspace: Path) -> list[tuple[str, Path]]:
        return [(name, (workspace / Path(path).expanduser()).absolute())
                for name, path in sorted(self.skills.items())]


def _object(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ToolingError("duplicate key in tooling manifest")
        out[key] = value
    return out


SKILL_ROOTS = {"SHANTY_SKILL_SOURCE_ROOT", "CAMAYOC_SRC"}


def _skill_path(path: str, root) -> str:
    """Bind only declared source roots; never expand arbitrary environment values."""
    if "$" not in path:
        return path
    match = re.fullmatch(r"\$\{([A-Z_]+)\}/(.+)", path)
    if (match is None or match[1] not in SKILL_ROOTS
            or "$" in match[2] or ".." in Path(match[2]).parts
            or Path(match[2]).is_absolute()):
        raise ToolingError("invalid skill source root reference")
    value = deployment_default(root, match[1])
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ToolingError("skill source root is not configured")
    base = Path(value).expanduser()
    if not base.is_absolute() or ".." in base.parts or "$" in value:
        raise ToolingError("skill source root must be an absolute local path")
    return str(base / match[2])


def parse(text: str, entity: str, *, root=None) -> Manifest:
    try:
        data = json.loads(text, object_pairs_hook=_object)
    except (ValueError, TypeError):
        raise ToolingError("tooling manifest is not valid JSON") from None
    if (not isinstance(data, dict)
            or set(data) != {"version", "mcpServers", "skills", "instructions"}
            or type(data["version"]) is not int or data["version"] != 1):
        raise ToolingError("tooling manifest requires version 1, mcpServers, skills, instructions")
    servers, skills, instructions = data["mcpServers"], data["skills"], data["instructions"]
    if not isinstance(servers, dict) or not isinstance(skills, dict):
        raise ToolingError("mcpServers and skills must be objects")
    for name, spec in servers.items():
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name) or not isinstance(spec, dict):
            raise ToolingError("invalid MCP server entry")
        if not (bool(spec.get("url")) ^ bool(spec.get("command"))):
            raise ToolingError("each MCP server needs exactly one URL or command")
        if not all(isinstance(spec[k], str) for k in ("url", "command") if k in spec):
            raise ToolingError("MCP URL and command must be strings")
        headers = spec.get("headers", {})
        if not isinstance(headers, dict) or not all(isinstance(v, str) for v in headers.values()):
            raise ToolingError("MCP headers must be a string map")
        for key, value in headers.items():
            if key.lower() == "authorization" and not re.fullmatch(r"Bearer \$\{[A-Z0-9_]+\}", value):
                raise ToolingError("authorization must reference a bearer environment variable")
    for name, path in skills.items():
        if (not re.fullmatch(r"[A-Za-z0-9_-]+", name)
                or not isinstance(path, str) or not path.strip() or "\x00" in path):
            raise ToolingError("skills must map simple names to source directories")
    if (not isinstance(instructions, str) or not instructions.strip()
            or BEGIN in instructions or END in instructions):
        raise ToolingError("instructions must be nonempty text without projection markers")
    return Manifest(entity, servers,
                    {name: _skill_path(path, root) for name, path in skills.items()},
                    instructions)


def source_identity(root) -> str | None:
    """The configured tooling source (its entity IRI), from local deployment
    configuration only: no read of the source itself. A job's MCP receipt is
    bound to it, so an outage fallback can tell the source was not swapped."""
    return deployment_default(root, "SHANTY_TOOLING_MANIFEST")


def load(root, *, last_good=False) -> Manifest | None:
    entity = deployment_default(root, "SHANTY_TOOLING_MANIFEST")
    if entity is None:
        return None
    # Only absolute IRIs, never interpolated SPARQL syntax or a CURIE whose
    # namespace can change independently of the deployment.
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9+.-]*:[^<>\s\"{}|^`\\]+", entity):
        raise ToolingError("SHANTY_TOOLING_MANIFEST must be an absolute entity IRI")
    cache = None
    if last_good:
        # Only the new first-class config source enables this availability
        # contract. Legacy manifest authority remains fresh-only by default.
        from .quipu import resolve_server
        selectors = [resolve_server(root=root), entity,
                     deployment_default(root, "SHANTY_CONFIG_ENTITY"),
                     deployment_default(root, "SHANTY_CONFIG_SERVER"),
                     deployment_default(root, "SHANTY_CONFIG_FRAGMENT_CLASS")]
        identity = hashlib.sha256(json.dumps(selectors).encode()).hexdigest()
        cache = Path(root) / "config-source" / f"tooling-{identity}.json"
    try:
        client = (QuipuRegistry(root=root, client_label="shantytown-tooling", timeout=1.0,
                                read_operation="reconcile")
                  if last_good else QuipuRegistry(root=root, client_label="shantytown-tooling",
                                                 read_operation="reconcile"))
        rows = client._query_answer(f"SELECT ?value WHERE {{ <{entity}> <{VALUE}> ?value }}").exact()
    except (CouldNotLook, PartialAnswer, QuipuQueryRejected) as error:
        if cache is not None:
            try:
                manifest = parse(cache.read_text(), entity, root=root)
            except (OSError, ToolingError):
                pass
            else:
                warnings.warn("Quipu tooling unavailable; using source-bound last-good; "
                              "freshness unproven", RuntimeWarning, stacklevel=2)
                return manifest
        # Do not echo HTTP bodies: a misconfigured source might contain secrets.
        # Only a POSITIVE outage (no answer ever received) may be bridged by a
        # caller. A malformed or non-quipu answer is CouldNotLook too, but it is
        # an answer: it refuses like any other definite failure.
        from .quipu import QuipuTransportUnavailable
        if isinstance(error, QuipuTransportUnavailable):
            raise ToolingUnavailable("Quipu tooling source unavailable") from None
        raise ToolingError("Quipu tooling source rejected or truncated the read") from None
    if len(rows) != 1 or not isinstance(rows[0], dict) or not isinstance(rows[0].get("value"), str):
        raise ToolingError("Quipu tooling source must have exactly one JSON rdf:value")
    text = rows[0]["value"]
    manifest = parse(text, entity, root=root)
    if cache is not None:
        from .config_source import _store
        try:
            _store(cache, text)  # placeholders only; never expanded credentials
        except OSError:
            warnings.warn("Quipu tooling loaded but last-good cache was not saved",
                          RuntimeWarning, stacklevel=2)
    return manifest


def instruction_text(before: str, instructions: str) -> str:
    """Replace only our marked block; all surrounding user instructions survive."""
    block = f"{BEGIN}\n{instructions.rstrip()}\n{END}"
    if BEGIN not in before and END not in before:
        return before + ("\n" if before.endswith("\n") else "\n\n" if before else "") + block + "\n"
    if before.count(BEGIN) != 1 or before.count(END) != 1 or before.index(END) < before.index(BEGIN):
        raise ToolingError("tooling instruction markers are ambiguous; reconcile the rulebook")
    start, end = before.index(BEGIN), before.index(END) + len(END)
    return before[:start] + block + before[end:]


def projected_instructions(text: str) -> str | None:
    """The instructions inside our marked block in `text`, or None.

    Lets a caller establish that a file is exactly "committed content PLUS our
    generated block" WITHOUT querying Quipu: extract this, re-run
    `instruction_text` over the committed bytes, and compare. Quipu is not
    reachable from every path that needs to know (a keep-current pull runs at
    respawn, where a graph round-trip is neither cheap nor guaranteed), and a
    check that cannot run is a check that does not protect anything.
    """
    if text.count(BEGIN) != 1 or text.count(END) != 1:
        return None
    start, end = text.index(BEGIN), text.index(END)
    if end < start:
        return None
    inner = text[start + len(BEGIN):end]
    if not inner.startswith("\n") or not inner.endswith("\n"):
        return None
    return inner[1:-1]


def is_committed_plus_block(committed: str, working: str) -> str | None:
    """The block's instructions when `working` is exactly `committed` + our
    block, else None. None means HANDS OFF: either there is no block, or the
    file carries a real edit as well and only its author knows what it is.

    The oracle is `instruction_text` itself rather than a hand-written inverse.
    An inverse would have to re-derive the separator rules above (which differ
    on whether `committed` ends in a newline, and on whether a block was already
    present) and would drift from them silently — and every failure of that
    drift discards someone's edit.
    """
    instructions = projected_instructions(working)
    if instructions is None:
        return None
    try:
        if instruction_text(committed, instructions) != working:
            return None
    except ToolingError:
        return None
    return instructions


def instruction_updates(ws: Path, manifest: Manifest) -> dict[Path, str]:
    if (ws / "AGENTS.override.md").exists():
        raise ToolingError("AGENTS.override.md shadows the projected tooling instructions")
    updates = {}
    for name in ("CLAUDE.md", "AGENTS.md"):
        path = ws / name
        try:
            resolved = path.resolve(strict=path.is_symlink())
            before = resolved.read_text() if resolved.exists() else ""
        except (OSError, RuntimeError, ValueError):
            raise ToolingError("cannot read tooling instruction destination") from None
        # Reverse symlinks and a shared inode are already uniform. Never replace
        # their source with a symlink back to itself.
        updates[resolved] = instruction_text(before, manifest.instructions)
    return updates


def instruction_gaps(ws: Path, manifest: Manifest) -> list[str]:
    try:
        updates = instruction_updates(ws, manifest)
        return ["instructions(Quipu drift)"] if any(
            not p.is_file() or p.read_text() != text for p, text in updates.items()) else []
    except (ToolingError, OSError):
        return ["instructions(unreadable or shadowed)"]


def retired_links(ws: Path, manifest: Manifest) -> list[Path]:
    """Remove only links recorded by our previous projection, never personal skills."""
    path = ws / RECEIPT
    if not path.exists():
        return []
    try:
        previous = json.loads(path.read_text())
        if not isinstance(previous, dict) or set(previous) != {"skills"} or not isinstance(previous["skills"], dict):
            raise ValueError
        retired = []
        for name, target in previous["skills"].items():
            if not re.fullmatch(r"[A-Za-z0-9_-]+", name) or not isinstance(target, str):
                raise ValueError
            if name in manifest.skills:
                continue
            # aegis-adttz8: aegis's */30 relink-skills.sh re-points the claude
            # half at the clone's OWN skills/<name>, so on every established
            # workspace a retired name's link is already NOT the receipt target.
            # Refusing there turns retiring any skill into an `st agent new` refusal
            # for every live workspace at once. That target is safe to retract:
            # the source is the workspace's tracked skills/ tree, it is not
            # deleted with the link, and the cron re-creates the link if the
            # skill still exists locally. Any OTHER target is still personal.
            own_source = ws / "skills" / name
            for harness in (".claude", ".agents"):
                link = ws / harness / "skills" / name
                if not link.exists() and not link.is_symlink():
                    continue
                if not link.is_symlink() or link.readlink() not in (Path(target), own_source):
                    raise ToolingError("retired skill link has personal changes; reconcile it")
                retired.append(link)
        return retired
    except (OSError, ValueError, TypeError):
        raise ToolingError("cannot read tooling projection receipt") from None
