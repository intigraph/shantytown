"""Shuttle's per-run Unix socket signer. Only the broker ever handles a keypair."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import socket
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from . import ephemeral, job_names, job_runs
from .job_runs import RunRefused


def _socket_path():
    return os.environ.get("SHUTTLE_SIGNER_SOCKET", "/run/shuttle-signer/signer.sock")


def _call(op, **fields):
    # Never put a bearer token in argv, exception text or a child's environment.
    path = _socket_path()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            deadline = time.monotonic() + 5
            client.settimeout(5)
            client.connect(path)
            client.sendall(json.dumps(dict(op=op, **fields), allow_nan=False).encode() + b"\n")
            # A timeout per read would let a trickling response hold the
            # per-job lock indefinitely, including during teardown.
            line = bytearray()
            while len(line) < 16384 and b"\n" not in line:
                client.settimeout(max(0, deadline - time.monotonic()))
                chunk = client.recv(16384 - len(line))
                if not chunk:
                    break
                line.extend(chunk)
            if not line.endswith(b"\n"):
                raise RunRefused(f"broker {op} incomplete reply")
            reply = json.loads(line)
    except (OSError, ValueError, RecursionError):
        raise RunRefused(f"broker {op} unavailable or malformed reply") from None
    if not isinstance(reply, dict) or reply.get("ok") is not True:
        raise RunRefused(f"broker {op} refused")
    return reply


def _check(event, registration, state, step, target):
    fields = [registration["attests"], step, state, target, event.get("at"),
              registration["verifier"]]
    names = ("run_iri", "step", "from_state", "to_state", "at", "agent")
    if (any(not isinstance(v, str) or not v or "|" in v for v in fields)
            or any(event.get(k) != v for k, v in zip(names, fields))):
        raise RunRefused("broker transition binding mismatch")
    try:
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(registration["publicKey"]))
        message = "|".join(["shuttle-transition-v1", *fields]).encode()
        key.verify(bytes.fromhex(event["signature"]), message)
    except (InvalidSignature, KeyError, TypeError, ValueError):
        raise RunRefused("invalid broker signature") from None
    return dict(zip(names, fields), signature=event["signature"])


def _identity(name):
    """The signer's identity for a job. It is not a job name: the run, the job
    field and the capability file keep the real one.

    Shuttle signs only for `eph-task-*`, so that a token can never sign as a crew
    member. A plain name without the prefix would be refused and get no run.

    The broker gives each identity one key and refuses it a second time. With the
    prefix alone, raptor-3f9a1c and eph-raptor-3f9a1c were one identity, and the
    second job got no run. No older name can give an identity that ends like this.
    """
    if job_names.is_plain(name):
        return f"eph-task-{name}-plain"
    return name if name.startswith("eph-task-") else "eph-task-" + name.removeprefix("eph-")


class BrokerSigner:
    def __init__(self, root, rec):
        self.rec = rec
        name = rec["name"]
        self.identity = _identity(name)
        self.root = Path(root)
        self.path = ephemeral._path(self.root, name).with_name(f".{name}.cap")
        self.iri = os.environ.get("SHUTTLE_ENTITY_NS", "urn:shuttle:") + "run:" + name

    def _binding(self, run, public):
        if run != self.rec["name"]:
            raise RunRefused("capability belongs to another run")
        return dict(verifier=self.identity, publicKey=public, attests=self.iri,
                    spawnedBy=self.rec["spawned_by"], item=self.rec["item"], job=run)

    def define(self, defn):
        # The broker parses the entire definition on create, with no global registry.
        raise RunRefused("broker definitions are scoped to start")

    def start(self, defn, run):
        binding = self._binding(run, None)
        if self.path.exists():
            raise RunRefused("outstanding run capability")
        reply = _call("create", agent=self.identity, job=run, item=binding["item"],
                      spawner=binding["spawnedBy"], run_iri=self.iri, definition=defn,
                      allowed_steps=sorted({t["step"] for t in defn["transitions"]}),
                      expires_at=self.rec["deadline"])
        token = reply.get("token")
        if not isinstance(token, str) or not token:
            raise RunRefused("broker returned no capability")
        try:
            public = reply.get("public_key")
            binding["publicKey"] = public
            if (not isinstance(public, str) or not re.fullmatch("[0-9a-f]{64}", public)
                    or reply.get("agent") != self.identity or reply.get("run_iri") != self.iri
                    or reply.get("registration") != binding):
                raise RunRefused("broker registration mismatch")
            # A killed spawner can leave this as the only recovery record.
            ephemeral._write_record(self.root, self.path, {
                "token": token, "run": run, "socket": os.path.abspath(_socket_path())})
        except Exception:
            self._destroy(token)
            raise
        return {"registration": binding, "signed": [],
                "capability_hash": hashlib.sha256(token.encode()).hexdigest()}

    def _token(self, *, cleanup=False):
        cap = ephemeral._read_record(self.root, self.path, trusted=True)
        if cap["run"] != self.rec["name"] or cap["socket"] != os.path.abspath(_socket_path()):
            raise RunRefused("run or broker socket changed")
        token = cap["token"]
        entry = self.rec.get("shuttle_run") or {}
        if cleanup and "registration" not in entry:
            return token
        if entry.get("capability_hash") != hashlib.sha256(token.encode()).hexdigest():
            raise RunRefused("run capability mismatch")
        return token

    def _registration(self, run):
        entry = self.rec["shuttle_run"]
        registration = entry["registration"]
        if registration != self._binding(run, registration["publicKey"]):
            raise RunRefused("verifier binding mismatch")
        return registration

    def advance(self, run, step):
        registration = self._registration(run)
        entry = self.rec["shuttle_run"]
        state = entry["state"]
        target = job_runs.next_state(job_runs._definition(entry), state, step)
        reply = _call("sign", token=self._token(), step=step)
        return _check(reply, registration, state, step, target)

    def verify(self, run):
        registration = self._registration(run)
        entry = self.rec["shuttle_run"]
        defn = job_runs._definition(entry)
        state = defn["initial"]
        if not entry["signed"] or len(entry["signed"]) != len(entry["steps"]):
            raise RunRefused("incomplete broker history")
        for event, step in zip(entry["signed"], entry["steps"]):
            target = job_runs.next_state(defn, state, step)
            _check(event, registration, state, step, target)
            state = target
        if state != entry["state"]:
            raise RunRefused("broker history state mismatch")
        return "all transitions verify"

    def _destroy(self, token):
        if _call("destroy", token=token).get("destroyed") != self.identity:
            raise RunRefused("broker destruction unconfirmed")
        self.path.unlink(missing_ok=True)

    def destroy(self):
        self._destroy(self._token(cleanup=True))
