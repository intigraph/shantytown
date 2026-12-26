#!/usr/bin/env python3
"""Bounded hosted readback; build policy and credentials stay on trusted host."""

import hashlib
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import time

# Release source must stay clean when modules load.
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("publisher", Path(__file__).with_name("publish_repository_share.py"))
publisher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(publisher)


class IncompleteSet(ValueError):
    """Some release assets are absent; nothing present has been judged yet."""


def asset_names(tag):
    archive = "shantytown-" + tag + "-repository.pendant.tar.gz"
    return archive, archive + ".sha256", archive + ".provenance.json"


def verify(folder, tag, revision):
    if not re.fullmatch(r"v\d+\.\d+\.\d+(?:[.-][A-Za-z0-9.-]+)?", tag) or not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("invalid release identity")
    # Assets are uploaded one by one, and a download that matches only some of
    # the patterns can still exit 0. Opening an absent file then ended the wait
    # with a bare FileNotFoundError that named neither the cause nor the rest.
    names = asset_names(tag)
    missing = [name for name in names if not (folder / name).is_file()]
    if missing:
        raise IncompleteSet("incomplete repository pendant asset set; missing: " + ", ".join(missing))
    archive = folder / names[0]
    sha = hashlib.sha256(archive.read_bytes()).hexdigest()
    if archive.with_name(archive.name + ".sha256").read_text() != sha + "  " + archive.name + "\n":
        raise ValueError("archive checksum mismatch")
    proof = json.loads(archive.with_name(archive.name + ".provenance.json").read_text())
    expected = {
        "schema": "quipu.repository-share-producer/v1",
        "source_repository": publisher.share_repository(),
        "source_revision": revision,
        "release_tag": tag,
        "archive_sha256": sha,
        "destination": "outward",
    }
    if any(proof.get(k) != v for k, v in expected.items()):
        raise ValueError("repository/source/tag/provenance mismatch")
    for key in ("quipu_sha256", "quipu_server_sha256", "bobbin_sha256"):
        if not re.fullmatch("[0-9a-f]{64}", proof.get(key, "")):
            raise ValueError("missing engine/indexer digest")
    if not re.fullmatch("[0-9a-f]{40}", proof.get("engine_source_revision", "")):
        raise ValueError("missing engine source pin")
    with tempfile.TemporaryDirectory(prefix="verify-pendant-") as temp:
        stage = Path(temp)
        with tarfile.open(archive) as tar:
            members = tar.getmembers()
            if len(members) != len({m.name for m in members}) or any(
                not m.isfile() or m.name not in publisher.MEMBERS
                or (m.name == "alignments.ttl" and not 0 < m.size <= publisher.MAX_ALIGNMENT_BYTES)
                for m in members
            ):
                raise ValueError("unexpected, duplicate, or unsafe archive member")
            # Every member is a flat allowlisted regular file; no path, link or device extraction.
            for member in members:
                (stage / member.name).write_bytes(tar.extractfile(member).read())
        publisher.check_share(stage, namespace=publisher.published_namespace())
        if proof.get("alignments_sha256") != publisher.alignment_digest(stage):
            raise ValueError("alignment provenance differs from the verified member")
    return expected


def wait(tag, revision, attempts=80, pause=time.sleep, run=subprocess.run):
    if not re.fullmatch(r"v\d+\.\d+\.\d+(?:[.-][A-Za-z0-9.-]+)?", tag) or not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("invalid release identity before lookup")
    last_read = "not attempted"
    for number in range(attempts):
        with tempfile.TemporaryDirectory(prefix="repository-pendant-readback-") as temp:
            folder = Path(temp)
            try:
                result = run(
                    [
                        "gh",
                        "release",
                        "download",
                        tag,
                        "--repo",
                        publisher.share_repository(),
                        "--dir",
                        temp,
                        *(arg for name in asset_names(tag) for arg in ("--pattern", name)),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=45,
                )
                last_read = "exit=" + str(result.returncode)
                if result.returncode == 0:
                    return verify(folder, tag, revision)
            except subprocess.TimeoutExpired:
                last_read = "read timeout"
            except IncompleteSet as error:
                # Only absence is worth another read. Every other refusal from
                # verify() judged a complete set and must end the wait now.
                last_read = str(error)
        if number + 1 < attempts:
            pause(30)
    raise ValueError("repository pendant unverified after bounded trusted-producer wait; " + last_read)


def verify_published_event(event):
    """Validate the completion signal against the immutable tag and public bytes."""
    if not isinstance(event, dict) or event.get("action") != publisher.PUBLISHED_EVENT:
        raise ValueError("unexpected publication event")
    repository = event.get("repository")
    if not isinstance(repository, dict) or repository.get("full_name") != publisher.EVENT_REPOSITORY:
        raise ValueError("unexpected event repository")
    payload = event.get("client_payload")
    if not isinstance(payload, dict) or payload.get("schema") != "quipu.repository-share-published/v1":
        raise ValueError("invalid publication event schema")
    tag, revision, archive_sha = (payload.get(key) for key in
                                  ("release_tag", "source_revision", "archive_sha256"))
    if (not isinstance(tag, str) or not re.fullmatch(r"v\d+\.\d+\.\d+(?:[.-][A-Za-z0-9.-]+)?", tag)
            or not isinstance(revision, str) or not re.fullmatch("[0-9a-f]{40}", revision)
            or not isinstance(archive_sha, str) or not re.fullmatch("[0-9a-f]{64}", archive_sha)):
        raise ValueError("invalid publication event identity")
    actual = subprocess.check_output(
        ["git", "rev-parse", "--verify", "refs/tags/" + tag + "^{commit}"], text=True).strip()
    if actual != revision:
        raise ValueError("publication event does not match release tag")
    # The trusted host has already read back the complete trio. Missing assets
    # are a failure here, not another forty-minute producer wait.
    proof = wait(tag, revision, attempts=1)
    if proof["archive_sha256"] != archive_sha:
        raise ValueError("publication event archive digest mismatch")
    return proof


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--published-event":
        print(json.dumps(verify_published_event(json.loads(Path(sys.argv[2]).read_text()))))
    elif len(sys.argv) != 3:
        raise SystemExit("usage: verify-repository-share.py <release-tag> <exact-release-sha>")
    else:
        print(json.dumps(wait(sys.argv[1], sys.argv[2])))
