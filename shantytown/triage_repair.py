"""Retain a local repair across teardown without publishing or changing its history."""
from pathlib import Path
import subprocess


def preserve(root, rec):
    from . import ephemeral as eph
    ws = rec.get("workspace")
    base = (rec.get("publication_binding") or {}).get("head")
    if not ws or not eph._SHA.fullmatch(base or "") or not eph.is_ephemeral_name(rec.get("name")):
        return None
    def git(*args):
        return subprocess.run(["git", "-C", ws, *args], capture_output=True, text=True, timeout=60)
    try:
        head = git("rev-parse", "HEAD")
        sha = head.stdout.strip()
        if head.returncode or not eph._SHA.fullmatch(sha) or sha == base:
            return None
        if git("merge-base", "--is-ancestor", base, sha).returncode:
            return None
        path = eph.ledger_dir(root) / (rec["name"] + ".repair.bundle")
        path.parent.mkdir(parents=True, exist_ok=True)
        if git("bundle", "create", str(path), "HEAD", "^" + base).returncode:
            return None
        return {"head": sha, "base": base, "path": str(path)}
    except (OSError, subprocess.SubprocessError):
        return None
