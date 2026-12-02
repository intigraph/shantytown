"""Keep ephemeral projections separate from repository-owned harness files."""
from pathlib import Path
import subprocess


MCP_SHADOW = '.shantytown-mcp.json'


def tracked(workspace, path):
    """Include symlink destinations: an untracked alias can still overwrite source."""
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
    for candidate in (path.absolute(), path.resolve()):
        if not candidate.is_relative_to(ws):
            raise ValueError('kit destination leaves workspace')
        rel = candidate.relative_to(ws).as_posix()
        result = subprocess.run(['git', '-C', str(ws), 'ls-files', '-z', '--',
                                 ':(literal)' + rel], capture_output=True, timeout=30)
        if result.returncode:
            raise ValueError('cannot determine repository-owned kit paths')
        if result.stdout:
            return True
    return False


def protected(card, path):
    from .ephemeral import is_ephemeral_name
    return is_ephemeral_name(card.name) and tracked(card.workspace, path)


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
