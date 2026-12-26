"""Keep ephemeral projections separate from repository-owned harness files."""
from pathlib import Path
import subprocess


MCP_SHADOW = '.shantytown-mcp.json'


class LeavesWorkspace(ValueError):
    """A kit path, or where it resolves, lies outside the workspace.

    A subclass, so callers that catch ValueError are unchanged. The skill
    provisioning reported every ValueError from tracked() as a destination
    leaving the workspace, so a failed git probe read as a planted link.
    """



def tracked(workspace, path, projection=None):
    """Include symlink destinations: an untracked alias can still overwrite source.

    ``projection`` names the canonical source st itself links ``path`` to. A
    second provisioning of a job worktree found its own skill links resolving
    to that source, outside the worktree, and refused the whole host-wide
    provision while any job ran. Only a link that resolves exactly to that
    source skips the resolved check; its own location, parents resolved, must
    still lie inside the workspace and be untracked, and a link to anywhere
    else is refused.
    """
    ws = Path(workspace).resolve()
    path = Path(path)
    probe = subprocess.run(['git', '-C', str(ws), 'rev-parse', '--show-toplevel'],
                           capture_output=True, text=True, timeout=30)
    if probe.returncode:
        if (ws / '.git').exists():
            raise ValueError('cannot determine repository-owned kit paths')
        return False
    if Path(probe.stdout.strip()).resolve() != ws:
        return False
    candidates = [path.absolute()]
    if (projection is not None and path.is_symlink()
            and path.resolve() == Path(projection).resolve()):
        # is_symlink() sees only the last component: a parent that is itself a
        # link outside put the exempted link, and st's unlink of it, outside
        # the workspace. The link's real location must be inside and untracked.
        candidates.append(path.parent.resolve() / path.name)
    else:
        candidates.append(path.resolve())
    for candidate in candidates:
        if not candidate.is_relative_to(ws):
            raise LeavesWorkspace('kit destination leaves workspace')
        rel = candidate.relative_to(ws).as_posix()
        result = subprocess.run(['git', '-C', str(ws), 'ls-files', '-z', '--',
                                 ':(literal)' + rel], capture_output=True, timeout=30)
        if result.returncode:
            raise ValueError('cannot determine repository-owned kit paths')
        if result.stdout:
            return True
    return False


def protected(card, path, projection=None):
    from .ephemeral import is_ephemeral_name
    return is_ephemeral_name(card.name) and tracked(card.workspace, path, projection)


def mcp_path(workspace, name):
    from .ephemeral import is_ephemeral_name
    ws = Path(workspace)
    target = ws / '.mcp.json'
    try:
        owned = is_ephemeral_name(name) and tracked(ws, target)
    except ValueError:
        if target.is_symlink():
            return target  # consumers retain their existing symlink refusal
        raise
    if owned:
        target = ws / MCP_SHADOW
        if target.is_symlink() or tracked(ws, target):
            raise ValueError('job MCP destination is repository-owned or a symlink')
    return target


def exclude_projections(workspace):
    """Local kit files must not make source validation report a dirty checkout."""
    ws = Path(workspace)
    result = subprocess.run(['git', '-C', str(ws), 'rev-parse', '--git-path', 'info/exclude'],
                            capture_output=True, text=True, timeout=30)
    if result.returncode:
        if (ws / '.git').exists():
            raise ValueError('cannot locate workspace Git exclusions')
        return
    path = Path(result.stdout.strip())
    if not path.is_absolute():
        path = ws / path
    patterns = ('/.agents/', '/.bobbin/', '/.claude/skills/', '/.mcp.json',
                '/.shantytown-mcp.json', '/.shantytown-tooling.json', '/.work/')
    before = path.read_text() if path.exists() else ''
    missing = [p for p in patterns if p not in before.splitlines()]
    if missing:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a') as stream:
            stream.write(('\n' if before and not before.endswith('\n') else '')
                         + '\n'.join(missing) + '\n')
