#!/usr/bin/env python3
"""Shantytown's owned trusted release job; hosted workflows only verify its output."""

import gzip
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile

# Release source must stay clean when modules load.
sys.dont_write_bytecode = True

EVENT_REPOSITORY = "intigraph/shantytown"
PUBLISHED_EVENT = "repository-pendant-published"


def ontology_namespace():
    return _validate_namespace(os.environ.get("SHANTY_ONTO_NS", ""))


def published_namespace():
    """Hosted readback has no deployment settings. Trust only the reviewed registry."""
    path = Path(__file__).resolve().parents[1] / "docs/knowledge/repository-knowledge.json"
    records = json.loads(path.read_text())["records"]
    bases = set()
    for record in records:
        match = re.fullmatch(r"(.+?)(?:code|doc)/shantytown/.+", record["subject"])
        if not match:
            raise ValueError("unrecognized published subject")
        bases.add(match[1])
    if len(bases) != 1:
        raise ValueError("expected one published ontology namespace")
    return _validate_namespace(bases.pop())


def _validate_namespace(value):
    if not re.fullmatch(r'[a-zA-Z][a-zA-Z0-9+.-]*:[^\s<>"{}|\\^`\x00-\x1f]+[/#:]', value):
        raise ValueError("SHANTY_ONTO_NS must be an absolute ontology IRI ending in /, # or :")
    return value


def render_query(path):
    namespace = ontology_namespace()
    # The prefix is data even inside a SPARQL regex string. Escape both layers.
    pattern = json.dumps(re.escape(namespace), ensure_ascii=False)[1:-1]
    return (Path(path).read_text().replace("${SHANTY_ONTO_NS_REGEX}", pattern)
            .replace("${SHANTY_ONTO_NS}", namespace))


def share_repository():
    """The repository whose release carries the share.

    The project's canonical home, the same repository the completion event
    names; a fork sets SHANTY_SHARE_REPOSITORY. Never a person's account."""
    value = os.environ.get("SHANTY_SHARE_REPOSITORY", "") or EVENT_REPOSITORY
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[a-z][a-z0-9-]*", value):
        raise ValueError("share repository identity is not owner/repo")
    return value

MEMBERS = {"export.nt", "export.ttl", "payload.nq", "manifest.json", "manifest.ttl", "shapes.ttl", "queries.ttl", "alignments.ttl"}

# Same ancillary byte bound as the native share contract. This source route
# carries only the reviewed empty graph, not arbitrary mapping assertions.
MAX_ALIGNMENT_BYTES = 2 * 1024 * 1024
ALIGNMENTS_SHA256 = "f74d895765cf2975b23c6a095b3c09a992865950f9199a7e53f9d2042679db10"


def alignment_digest(stage):
    manifest = json.loads((stage / "manifest.json").read_text())
    files = manifest.get("files", {})
    if not isinstance(files, dict):
        raise ValueError("invalid alignment member declaration")
    member = stage / "alignments.ttl"
    present = os.path.lexists(member)
    declared, sealed = files.get("alignments"), manifest.get("alignments_hash")
    if not present and declared is None and sealed is None:
        return None  # Legacy no-carrier envelopes keep their existing identity.
    if not present or declared != "alignments.ttl" or sealed != "sha256:" + ALIGNMENTS_SHA256:
        raise ValueError("alignment member must be declared, reviewed, sealed and present together")
    metadata = member.lstat()
    if not stat.S_ISREG(metadata.st_mode) or not 0 < metadata.st_size <= MAX_ALIGNMENT_BYTES:
        raise ValueError("alignment member must be a bounded regular file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(member, flags), "rb") as handle:
        metadata = os.fstat(handle.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > MAX_ALIGNMENT_BYTES:
            raise ValueError("alignment member must be a bounded regular file")
        data = handle.read(MAX_ALIGNMENT_BYTES + 1)
    if len(data) > MAX_ALIGNMENT_BYTES or hashlib.sha256(data).hexdigest() != ALIGNMENTS_SHA256:
        raise ValueError("alignment member hash differs from the reviewed empty carrier")
    return ALIGNMENTS_SHA256


def alignment_provenance(stage):
    digest = alignment_digest(stage)
    if digest is None:
        raise ValueError("new repository build omitted the reviewed alignment carrier")
    return {"alignments_sha256": digest}


def command(args, *, input=None):
    try:
        return subprocess.run([str(v) for v in args], check=True, capture_output=True, text=True, input=input).stdout
    except subprocess.CalledProcessError as error:
        # Print the failing tool's own (bounded) stderr before re-raising. The
        # traceback alone names the command but not why it failed, and the
        # caller keeps only this process's stderr.
        detail = (error.stderr or "").strip()[-8192:]
        if detail:
            print(f"{Path(str(error.cmd[0])).name} exited {error.returncode}: {detail}", file=sys.stderr)
        raise


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            result.update(block)
    return result.hexdigest()


def check_share(stage, *, namespace=None):
    namespace = namespace or ontology_namespace()
    files = list(stage.iterdir())
    if any(not p.is_file() or p.is_symlink() or p.name not in MEMBERS for p in files):
        raise ValueError("unexpected or non-regular share member")
    for name in ("export.nt", "manifest.json", "manifest.ttl", "shapes.ttl", "queries.ttl"):
        if not (stage / name).is_file() or not (stage / name).stat().st_size:
            raise ValueError("required nonempty share member missing: " + name)
    alignment_digest(stage)
    recipe = json.loads((stage / "manifest.json").read_text()).get("embedding")
    if (
        not isinstance(recipe, dict)
        or not isinstance(recipe.get("model"), str)
        or not recipe["model"]
        or Path(recipe["model"]).name != recipe["model"]
        or type(recipe.get("dimension")) is not int
        or recipe["dimension"] <= 0
        or any(not re.fullmatch("[0-9a-f]{64}", recipe.get(k, "")) for k in ("model_sha256", "tokenizer_sha256"))
    ):
        raise ValueError("share omitted a provider-byte embedding recipe")
    # This repository pack is pointer-only. Curated idea summaries use
    # rdfs:comment; source bodies and line spans are never release predicates.
    export = (stage / "export.nt").read_text()
    for predicate in ("content", "startLine", "endLine"):
        if "<" + namespace + predicate + ">" in export:
            raise ValueError("share duplicates source text or line-span data")
    return recipe


def package(stage, archive):
    check_share(stage)
    with archive.open("xb") as raw:
        with gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w") as tar:
                for path in sorted(stage.iterdir()):
                    info = tar.gettarinfo(str(path), arcname=path.name)
                    info.uid = info.gid = 0
                    info.uname = info.gname = ""
                    info.mtime = 0
                    info.mode = 0o600
                    with path.open("rb") as handle:
                        tar.addfile(info, handle)


def held():
    path = Path(os.environ.get("QUIPU_SHARE_HOLD_FILE", str(Path.home() / ".quipu-share-hold")))
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError as error:
        raise ValueError("cannot inspect publication hold") from error
    return True


def notify_verified_publication(receipt, output):
    """Signal completion, never a release-start guess about when assets will exist."""
    payload = {
        "event_type": PUBLISHED_EVENT,
        "client_payload": {
            "schema": "quipu.repository-share-published/v1",
            "release_tag": receipt["release_tag"],
            "source_revision": receipt["source_revision"],
            "archive_sha256": receipt["archive_sha256"],
        },
    }
    # Retain delivery before signalling. An uncertain POST must never cause an
    # upload retry; recovery redispatches verification from this exact receipt.
    with (output / "verification-event.started.json").open("x") as handle:
        handle.write(json.dumps(payload, sort_keys=True) + "\n")
    command(["gh", "api", "--method", "POST",
             "repos/" + EVENT_REPOSITORY + "/dispatches", "--input", "-"],
            input=json.dumps(payload))
    (output / "verification-event.accepted.json").write_text(json.dumps(payload, sort_keys=True) + "\n")


def publish(tag, revision, output):
    if held():
        raise ValueError("publication held before any lookup/build")
    if not re.fullmatch(r"v\d+\.\d+\.\d+(?:[.-][A-Za-z0-9.-]+)?", tag):
        raise ValueError("unexpected Shantytown release tag")
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("invalid release revision")
    source = Path(__file__).resolve().parents[1]
    if (
        command(["git", "-C", source, "rev-parse", "HEAD"]).strip() != revision
        or command(["git", "-C", source, "rev-parse", "refs/tags/" + tag + "^{commit}"]).strip() != revision
        or command(["git", "-C", source, "status", "--porcelain"]).strip()
    ):
        raise ValueError("publisher source is not the exact clean release")
    output = Path(output)
    if output.exists():
        raise ValueError("retained output exists; reconcile before retrying")
    binary = Path(os.environ["QUIPU_SHARE_ENGINE_BIN"]).resolve(strict=True)
    tooling = Path(os.environ["QUIPU_SHARE_ENGINE_SOURCE"]).resolve(strict=True)
    bobbin = Path(os.environ["QUIPU_SHARE_BOBBIN"]).resolve(strict=True)
    engine_revision = os.environ["QUIPU_SHARE_ENGINE_REVISION"]
    if (
        not re.fullmatch("[0-9a-f]{40}", engine_revision)
        or command(["git", "-C", tooling, "rev-parse", "HEAD"]).strip() != engine_revision
        or command(["git", "-C", tooling, "status", "--porcelain"]).strip()
        or digest(binary) != os.environ["QUIPU_SHARE_ENGINE_BIN_SHA256"]
        or digest(binary.with_name("quipu-server")) != os.environ["QUIPU_SHARE_ENGINE_SERVER_SHA256"]
        or digest(bobbin) != os.environ["QUIPU_SHARE_BOBBIN_SHA256"]
    ):
        raise ValueError("trusted engine/source/indexer pin mismatch")
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix="prepare-", dir=output.parent) as temp:
        private = Path(temp)
        stage = private / "share"
        spec = importlib.util.spec_from_file_location(
            "bobbin_share_build", source / "scripts/build-repository-share.py"
        )
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        builder.build(revision, source, tooling, binary, bobbin, stage)
        alignment_proof = alignment_provenance(stage)
        archive_name = "shantytown-" + tag + "-repository.pendant.tar.gz"
        prepared = private / "assets"
        prepared.mkdir(mode=0o700)
        archive = prepared / archive_name
        package(stage, archive)
        checksum = prepared / (archive_name + ".sha256")
        checksum.write_text(digest(archive) + "  " + archive_name + "\n")
        proof = {
            "schema": "quipu.repository-share-producer/v1",
            "source_repository": share_repository(),
            "source_revision": revision,
            "release_tag": tag,
            "archive_sha256": digest(archive),
            **alignment_proof,
            "quipu_sha256": digest(binary),
            "engine_source_revision": engine_revision,
            "bobbin_sha256": digest(bobbin),
            "quipu_server_sha256": digest(binary.with_name("quipu-server")),
            "destination": "outward",
        }
        provenance = prepared / (archive_name + ".provenance.json")
        provenance.write_text(json.dumps(proof, sort_keys=True, indent=2) + "\n")
        names = sorted(p.name for p in prepared.iterdir())
        if held():
            raise ValueError("publication held after preparation")
        available = json.loads(command(["gh", "release", "view", tag, "--repo", share_repository(), "--json", "assets"]))
        present = {a["name"] for a in available["assets"]} & set(names)
        if present and present != set(names):
            raise ValueError("partial publication; explicit reconciliation required")
        # Retain before the one-way upload. No --clobber and no automatic retry
        # from an uncertain write. The managed dispatcher also retains STARTED.
        shutil.copytree(prepared, output)
        if not present:
            if held():
                raise ValueError("publication held immediately before upload")
            command(["gh", "release", "upload", tag, "--repo", share_repository(), *(output / name for name in names)])
        downloaded = private / "downloaded"
        downloaded.mkdir()
        command(
            [
                "gh",
                "release",
                "download",
                tag,
                "--repo",
                share_repository(),
                "--dir",
                downloaded,
                *(arg for name in names for arg in ("--pattern", name)),
            ]
        )
        # A successful download can match only some patterns. Report the
        # entire gap in verifier order before comparing any bytes.
        missing = [asset.name for asset in (archive, checksum, provenance)
                   if not (downloaded / asset.name).is_file()]
        if missing:
            raise ValueError("incomplete repository pendant asset set; missing: " + ", ".join(missing))
        for name in names:
            if (downloaded / name).read_bytes() != (output / name).read_bytes():
                raise ValueError("existing or newly published asset differs; never overwrite")
        receipt = {
            **proof,
            "published_and_read_back": True,
            "assets": names,
            "asset_sha256": {name: digest(downloaded / name) for name in names},
        }
        (output / "delivery.json").write_text(json.dumps(receipt, indent=2) + "\n")
        notify_verified_publication(receipt, output)
        return receipt


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--render-query":
        print(render_query(sys.argv[2]), end="")
        sys.exit(0)
    if len(sys.argv) != 5 or sys.argv[1] != "--trusted-release":
        raise SystemExit("usage: publish-repository-share.sh --trusted-release <tag> <revision> <new-private-state>")
    print(json.dumps(publish(sys.argv[2], sys.argv[3], sys.argv[4])))
