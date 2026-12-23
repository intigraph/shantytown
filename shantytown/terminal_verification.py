"""Verify a scoped task's terminal evidence while the frozen workspace still exists."""
from pathlib import Path
import subprocess
import sys

from .terminal_reconciliation import request

# Neither a ticket nor a job's checkout gets to select a program directory.
ADAPTERS = Path("/usr/local/libexec/shantytown")
OUTCOMES = {0: "verified", 2: "flagged", 3: "not-admitted", 4: "pending"}


def _trusted(adapter):
    return all(p.stat().st_uid == 0 and not p.stat().st_mode & 0o022
               for p in (adapter, *adapter.parents))


def _invoke(root, rec):
    from .config import load
    scope = load(root).ephemeral.terminal_verifiers.get(rec["item"])
    if not scope or rec["terminal_scope"] != scope:
        return "scope-mismatch"
    adapter = ADAPTERS / scope["adapter"]
    spec = Path(root).absolute() / "terminal-specs" / scope["spec"]
    for path in (adapter, spec):
        if path.resolve(strict=True) != path or not path.is_file():
            return "unsafe-input"
    if not _trusted(adapter):
        return "unsafe-adapter"
    result = subprocess.run(
        [sys.executable, "-I", str(adapter), "terminal", "--ledger-root",
         str(Path(root).absolute() / "ephemeral"), "--job", rec["name"], "--spec", str(spec)],
        cwd="/", env={"PATH": "/usr/bin:/bin"}, timeout=30,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return OUTCOMES.get(result.returncode, "unknown")


def _binding(rec):
    outbox = rec.get("terminal_reconciliation")
    if (rec.get("job") != "task" or not isinstance(rec.get("result"), dict)
            or "at" not in rec["result"] or not isinstance(outbox, dict)
            or outbox.get("result") != rec["result"]):
        return None
    expected = request(rec)
    if expected and outbox.get("key") == expected["key"]:
        return dict(key=expected["key"], scope=rec["terminal_scope"],
                    deadline=rec["deadline"], spawned_at=rec["spawned_at"])


def verify(root, snapshot):
    """Caller holds the per-job teardown lock, never the fleet lock during I/O."""
    from . import ephemeral as eph
    binding = _binding(snapshot)
    receipt = snapshot.get("terminal_verification") or {}
    if not binding or not isinstance(receipt, dict):
        raise eph.Refused("terminal result binding missing or invalid; evidence retained")
    if receipt.get("binding") == binding and receipt.get("state") in ("verified", "flagged"):
        state = receipt["state"]
    else:
        try:
            state = _invoke(root, snapshot)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            state = "unknown"
        with eph.lock(root):
            current = eph.read(root, snapshot["name"])
            if not current or current["state"] != eph.ENDING or _binding(current) != binding:
                raise eph.Refused("terminal result changed; evidence retained")
            current["terminal_verification"] = dict(binding=binding, state=state)
            eph.write(root, current)
    if state != "verified":
        raise eph.Refused(f"terminal verification {state}; evidence retained")
