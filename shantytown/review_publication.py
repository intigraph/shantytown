"""Local receipts for review writes that may outlive the reporting job."""
import hashlib
import json
import secrets

from . import publication_providers as providers


def claim(root, rec, head, verdict, *, native=False):
    """Reserve before sending. A crash leaves UNKNOWN, never permission to resend."""
    from . import ephemeral as eph
    target = [providers.for_record(rec).name, rec["repo"].casefold(), int(rec["pr"]),
              head, "review" if native else "comment"]
    key = hashlib.sha256(json.dumps(target).encode()).hexdigest()
    path = eph.ledger_dir(root) / "review-publications" / key
    with eph.lock(root):
        try:
            previous = eph._read_record(root, path, trusted=True)
        except FileNotFoundError:
            previous = None
        if previous is not None and previous["verdict"] == verdict:
            return None, previous["outcome"]
        attempt = secrets.token_hex(16)
        eph._write_record(root, path, {"attempt": attempt, "verdict": verdict,
                                      "outcome": {"state": "unknown", "error": "unconfirmed"}})
    return (path, attempt), None


def confirm(root, reservation, outcome):
    from . import ephemeral as eph
    path, attempt = reservation
    with eph.lock(root):
        current = eph._read_record(root, path, trusted=True)
        # A late reply must not replace a changed verdict, even after two flips.
        if current["attempt"] == attempt:
            eph._write_record(root, path, {**current, "outcome": outcome})


def replay_note(outcome):
    if outcome["state"] == "posted":
        return f"forge verdict comment already posted {outcome.get('url') or ''}".rstrip()
    return "forge verdict comment acknowledgement UNKNOWN: not sent again"
