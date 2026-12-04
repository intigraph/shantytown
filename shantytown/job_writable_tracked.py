"""Expand operator declarations to existing committed skill files, never directories."""
from pathlib import Path
import subprocess


def validate_prefixes(value):
    if not isinstance(value, list) or any(not isinstance(p, str) for p in value):
        raise ValueError("must be a list of directory prefixes under .agents/skills/")
    for prefix in value:
        if (not prefix.startswith(".agents/skills/") or not prefix.endswith("/")
                or any(p in ("", ".", "..") for p in prefix[:-1].split("/"))
                or "\\" in prefix or any(ord(c) < 32 for c in prefix)):
            raise ValueError("only directory prefixes under .agents/skills/ are allowed")
    return list(dict.fromkeys(value))


def writable_files(workspace, prefixes):
    prefixes = validate_prefixes(prefixes)
    if not prefixes:
        return []
    if not workspace:
        raise ValueError("declared writable tracked files require a job worktree")
    root = Path(workspace).resolve(strict=True)
    # HEAD excludes newly staged files: a job cannot grant itself access by git add.
    result = subprocess.run(["git", "-C", str(root), "ls-tree", "-rz", "HEAD", "--",
                             ".agents/skills/"], capture_output=True, check=False)
    if result.returncode:
        raise ValueError("cannot resolve committed skill files for the job sandbox")
    files = []
    for entry in result.stdout.split(b"\0"):
        if not entry:
            continue
        meta, name = entry.split(b"\t", 1)
        rel = name.decode("utf-8", errors="surrogateescape")
        if meta.split()[0] not in (b"100644", b"100755") or not rel.startswith(tuple(prefixes)):
            continue
        path = root / rel
        # Provisioned skills may replace repository directories with symlinks.
        # Neither those targets nor hard links to another surface gain write access.
        if any(p.is_symlink() for p in (path, *path.parents) if p != root and root in p.parents):
            continue
        if path.is_file() and path.stat().st_nlink == 1:
            files.append(str(path))
    return files
