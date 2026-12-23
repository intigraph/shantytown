"""Verify a scoped task's evidence before disposal, then its teardown before release."""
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
    """Before disposal: caller holds the per-job teardown lock, never the fleet lock."""
    from . import ephemeral as eph
    _check(root, snapshot, "terminal_verification", eph.ENDING, _binding(snapshot))


def finalize(root, snapshot):
    """After disposal: verify the teardown evidence that only a DONE row can hold.

    One check cannot do both jobs. Before disposal there is no teardown to
    inspect, and after it the workspace proof is gone. The first receipt stays
    in the ledger as the proof that survives, and this check never replaces it.
    """
    from . import ephemeral as eph
    binding = _binding(snapshot)
    receipt = snapshot.get("terminal_verification")
    if (not binding or not isinstance(receipt, dict) or receipt.get("state") != "verified"
            or receipt.get("binding") != binding):
        raise eph.Refused("pre-disposal receipt missing or invalid; job not released")
    if type(snapshot.get("torn_down_at")) not in (int, float):
        raise eph.Refused("teardown evidence missing; job not released")
    _check(root, snapshot, "terminal_finalization", eph.DONE,
           dict(binding, torn_down_at=snapshot["torn_down_at"]))


def finalized(rec):
    """Unscoped jobs have nothing to finalize."""
    if "terminal_scope" not in rec:
        return True
    receipt = rec.get("terminal_finalization")
    return isinstance(receipt, dict) and receipt.get("state") == "verified"


def _check(root, snapshot, field, phase, binding):
    from . import ephemeral as eph
    receipt = snapshot.get(field) or {}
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
            expected = _binding(current) if current else None
            if expected and phase == eph.DONE:
                expected["torn_down_at"] = current.get("torn_down_at")
            if not current or current["state"] != phase or expected != binding:
                raise eph.Refused("terminal result changed; evidence retained")
            current[field] = dict(binding=binding, state=state)
            eph.write(root, current)
    if state != "verified":
        raise eph.Refused(f"{field.replace('_', ' ')} {state}; evidence retained")
