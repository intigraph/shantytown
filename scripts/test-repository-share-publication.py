#!/usr/bin/env python3
"""Packaging/readback refusal controls; synthetic data is not native acceptance.

# arming: ci; release asset publication contract invokes this script.
"""

import subprocess
import importlib.util
import hashlib
import io
import itertools
import tarfile
import json
from pathlib import Path
import tempfile
import unittest
import sys
import os
import shutil
from types import SimpleNamespace
from unittest.mock import patch
os.environ["SHANTY_ONTO_NS"] = "https://example.org/ontology/"
os.environ["SHANTY_SHARE_REPOSITORY"] = "example-owner/shantytown"  # from the deployment

# Release source must stay clean when modules load.
sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parent


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


publisher = load("publisher_test", ROOT / "publish_repository_share.py")
verifier = load("verifier_test", ROOT / "verify-repository-share.py")


ASSETS = tuple("shantytown-v1.2.3-repository.pendant.tar.gz" + suffix
               for suffix in ("", ".sha256", ".provenance.json"))
PARTIAL_SETS = [subset for size in (1, 2) for subset in itertools.combinations(ASSETS, size)]


class Publication(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.stage = self.root / "stage"
        self.stage.mkdir()
        recipe = {"model": "model.onnx", "model_sha256": "a" * 64, "tokenizer_sha256": "b" * 64, "dimension": 384}
        (self.stage / "manifest.json").write_text(json.dumps({"embedding": recipe}))
        for name in ("export.nt", "manifest.ttl", "shapes.ttl", "queries.ttl"):
            (self.stage / name).write_text("# synthetic fixture only\n")
        self.archive = self.root / "shantytown-v1.2.3-repository.pendant.tar.gz"
        self.revision = "1" * 40

    def prepare(self):
        publisher.package(self.stage, self.archive)
        sha = publisher.digest(self.archive)
        self.archive.with_name(self.archive.name + ".sha256").write_text(sha + "  " + self.archive.name + "\n")
        self.proof = {
            "schema": "quipu.repository-share-producer/v1",
            "source_repository": "example-owner/shantytown",
            "source_revision": self.revision,
            "release_tag": "v1.2.3",
            "archive_sha256": sha,
            "destination": "outward",
            "quipu_sha256": "2" * 64,
            "quipu_server_sha256": "5" * 64,
            "bobbin_sha256": "3" * 64,
            "engine_source_revision": "4" * 40,
        }
        alignment = publisher.alignment_digest(self.stage)
        if alignment is not None:
            self.proof.update(publisher.alignment_provenance(self.stage))
        self.proof_path = self.archive.with_name(self.archive.name + ".provenance.json")
        self.proof_path.write_text(json.dumps(self.proof))

    def test_deterministic_archive_and_exact_readback(self):
        self.prepare()
        other = self.root / "second.tar.gz"
        publisher.package(self.stage, other)
        self.assertEqual(self.archive.read_bytes(), other.read_bytes())
        self.assertEqual(verifier.verify(self.root, "v1.2.3", self.revision)["source_revision"], self.revision)

    def test_required_members_and_recipe(self):
        (self.stage / "queries.ttl").unlink()
        with self.assertRaisesRegex(ValueError, "required nonempty"):
            publisher.check_share(self.stage)
        (self.stage / "queries.ttl").write_text("# query")
        (self.stage / "manifest.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "provider-byte"):
            publisher.check_share(self.stage)

    def test_inconsistent_registry_refuses_hosted_readback(self):
        records = [{"subject": f"https://{host}/doc/shantytown/README.md"}
                   for host in ("example.org", "example.net")]
        for rows in ([], records, [{"subject": "https://example.org/unknown"}]):
            with patch.object(Path, "read_text", return_value=json.dumps({"records": rows})):
                with self.assertRaisesRegex(ValueError, "published"):
                    publisher.published_namespace()

    def test_hosted_readback_checks_published_predicates_without_deployment_settings(self):
        namespace = publisher.published_namespace()
        (self.stage / "export.nt").write_text(f'<https://example.org/s> <{namespace}content> "body" .\n')
        with patch.dict(os.environ, clear=True), self.assertRaisesRegex(ValueError, "duplicates source"):
            publisher.check_share(self.stage, namespace=namespace)

    def test_missing_namespace_refuses_publication(self):
        with patch.dict(os.environ, clear=True), self.assertRaisesRegex(ValueError, "SHANTY_ONTO_NS"):
            publisher.check_share(self.stage)

    def test_text_line_span_and_private_members_refuse(self):
        for predicate in ("content", "startLine", "endLine"):
            (self.stage / "export.nt").write_text(
                "<https://example.org/s> <https://example.org/ontology/" + predicate + '> "body" .\n'
            )
            with self.subTest(predicate=predicate), self.assertRaisesRegex(ValueError, "duplicates source"):
                publisher.check_share(self.stage)
        (self.stage / "export.nt").write_text("# empty synthetic")
        (self.stage / "policy-token").write_text("not a real token")
        with self.assertRaisesRegex(ValueError, "unexpected"):
            publisher.check_share(self.stage)

    def test_foreign_repository_and_wrong_source_refuse(self):
        self.prepare()
        for field, value in [
            ("source_repository", "example-owner/quipu"),
            ("source_revision", "f" * 40),
            ("release_tag", "v9.9.9"),
            ("archive_sha256", "f" * 64),
        ]:
            self.proof_path.write_text(json.dumps({**self.proof, field: value}))
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "provenance mismatch"):
                verifier.verify(self.root, "v1.2.3", self.revision)

    def test_checksum_refuses(self):
        self.prepare()
        self.archive.with_name(self.archive.name + ".sha256").write_text("wrong")
        with self.assertRaisesRegex(ValueError, "checksum"):
            verifier.verify(self.root, "v1.2.3", self.revision)

    def test_verifier_argument_refusal_leaves_checkout_clean(self):
        import shutil
        import subprocess

        source = self.root / "clean-source"
        source.mkdir()
        for name in ("verify-repository-share.py", "publish_repository_share.py"):
            shutil.copyfile(ROOT / name, source / name)
        # Isolated startup ignores inherited Python environment workarounds.
        result = subprocess.run(
            [sys.executable, "-I", str(source / "verify-repository-share.py")],
            capture_output=True, text=True, cwd=source,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("usage:", result.stderr)
        self.assertEqual(list(source.rglob("*.pyc")), [])

    def test_hold_absent_and_dangling_symlink_before_any_build(self):
        hold = self.root / "hold"
        with patch.dict(publisher.os.environ, {"QUIPU_SHARE_HOLD_FILE": str(hold)}):
            self.assertFalse(publisher.held())
            hold.symlink_to(self.root / "missing-target")
            for kind in ("dangling symlink", "regular file"):
                with self.subTest(kind=kind), patch.object(publisher, "command", side_effect=AssertionError("lookup reached")) as command:
                    self.assertTrue(publisher.held())
                    with self.assertRaisesRegex(ValueError, "held before"):
                        publisher.publish("v1.2.3", self.revision, self.root / "output")
                    command.assert_not_called()
                    self.assertFalse((self.root / "output").exists())
                hold.unlink()
                hold.write_text("synthetic hold")

    def test_unreadable_hold_fails_closed(self):
        with patch.object(Path, "lstat", side_effect=PermissionError("synthetic denied")), patch.object(publisher, "command") as command:
            with self.assertRaisesRegex(ValueError, "cannot inspect publication hold"):
                publisher.publish("v1.2.3", self.revision, self.root / "output")
            command.assert_not_called()
            self.assertFalse((self.root / "output").exists())

    def test_absent_hold_reaches_first_lookup_positive_control(self):
        hold = self.root / "absent-hold"
        with patch.dict(publisher.os.environ, {"QUIPU_SHARE_HOLD_FILE": str(hold)}), patch.object(publisher, "command", side_effect=RuntimeError("synthetic first lookup")) as command:
            with self.assertRaisesRegex(RuntimeError, "synthetic first lookup"):
                publisher.publish("v1.2.3", self.revision, self.root / "output")
            command.assert_called_once()
            self.assertFalse((self.root / "output").exists())

    def host_environment(self):
        host = self.root / "synthetic-host"
        host.mkdir()
        (host / "config-marker").write_text("fixture only")
        return {
            "HOME": str(host), "XDG_CONFIG_HOME": str(host),
            "XDG_DATA_HOME": str(host), "XDG_CACHE_HOME": str(host),
            **{key: "synthetic-fixture" for key in (
                "BOBBIN_SERVER", "BOBBIN_QUIPU_REMOTE", "BOBBIN_QUIPU_TOKEN",
                "QUIPU_SERVER", "QUIPU_DB", "QUIPU_AUTH_TOKEN",
                "QUIPU_AUTH_TOKEN_FILE", "GH_TOKEN", "GITHUB_TOKEN",
            )},
        }

    def test_command_isolates_host_configuration_and_policy_exception(self):
        builder = load("builder_environment_test", ROOT / "build-repository-share.py")
        private = self.root / "private"
        private.mkdir()
        probe = (
            "import json,os;from pathlib import Path;"
            "print(json.dumps({'host_config':(Path.home()/'config-marker').exists(),"
            "'inherited':[k for k in os.environ if k in "
            "['BOBBIN_SERVER','QUIPU_SERVER','QUIPU_DB','QUIPU_AUTH_TOKEN',"
            "'QUIPU_AUTH_TOKEN_FILE','GH_TOKEN','GITHUB_TOKEN'] or k.startswith('BOBBIN_QUIPU_')],"
            "'homes':[os.environ[k] for k in ['HOME','XDG_CONFIG_HOME','XDG_DATA_HOME','XDG_CACHE_HOME']]}))"
        )
        with patch.dict(os.environ, self.host_environment()):
            # The explicit policy-helper exception still sees synthetic host config.
            control = json.loads(builder.command([sys.executable, "-I", "-c", probe], env=dict(os.environ), cwd=private))
            self.assertTrue(control["host_config"])
            self.assertTrue(control["inherited"])
            result = json.loads(builder.command([sys.executable, "-I", "-c", probe], cwd=private))
        self.assertFalse(result["host_config"])
        self.assertEqual(result["inherited"], [])
        self.assertEqual(len(set(result["homes"])), 4)
        for directory in result["homes"]:
            self.assertTrue(Path(directory).is_relative_to(private))
            self.assertTrue(Path(directory).is_dir())

    def test_mcp_child_isolates_host_configuration(self):
        builder = load("builder_mcp_environment_test", ROOT / "build-repository-share.py")
        child = self.root / "fixture-mcp"
        child.write_text(
            "#!" + sys.executable + "\n"
            "import json,os,sys\nfrom pathlib import Path\n"
            "for line in sys.stdin:\n"
            " r=json.loads(line)\n"
            " if 'id' not in r:continue\n"
            " isolated=not (Path.home()/'config-marker').exists() and not any(k in os.environ for k in ['QUIPU_SERVER','GH_TOKEN','BOBBIN_QUIPU_TOKEN'])\n"
            " result={} if r['id']==0 else {'content':[{'type':'text','text':json.dumps({'isolated':isolated})}]}\n"
            " print(json.dumps({'jsonrpc':'2.0','id':r['id'],'result':result}),flush=True)\n"
        )
        child.chmod(0o700)
        with patch.dict(os.environ, self.host_environment()):
            (result,) = builder.local_mcp(child, self.root / "fixture.db", [("fixture", {})])
        self.assertEqual(result, {"isolated": True})


    def add_alignment(self):
        data = (ROOT.parent / "docs/knowledge/alignments.ttl").read_bytes()
        self.assertEqual(hashlib.sha256(data).hexdigest(), publisher.ALIGNMENTS_SHA256)
        (self.stage / "alignments.ttl").write_bytes(data)
        path = self.stage / "manifest.json"
        manifest = json.loads(path.read_text())
        manifest.update(files={"alignments": "alignments.ttl"}, alignments_hash="sha256:" + publisher.ALIGNMENTS_SHA256)
        path.write_text(json.dumps(manifest))
        return data

    def test_alignment_export_archive_independent_readback(self):
        builder = load("builder_alignment_test", ROOT / "build-repository-share.py")
        data = self.add_alignment()
        calls = []
        native_manifest = (self.stage / "manifest.json").read_text()
        (self.stage / "alignments.ttl").unlink()

        def native_fixture(args):
            # Synthetic native transport: this proves argv and envelope plumbing,
            # not execution of an admitted native engine artifact.
            calls.append(args)
            self.assertEqual(args[args.index("--alignments") + 1], ROOT.parent / "docs/knowledge/alignments.ttl")
            self.assertEqual(args[args.index("--output") + 1], self.stage)
            (self.stage / "alignments.ttl").write_bytes(Path(args[args.index("--alignments") + 1]).read_bytes())
            (self.stage / "manifest.json").write_text(native_manifest)

        builder.export_share(native_fixture, "fixture-quipu", ROOT.parent,
                             self.root / "fixture.db", "CONSTRUCT {} WHERE {}", self.stage)
        self.assertEqual(len(calls), 1)
        self.assertEqual((self.stage / "alignments.ttl").read_bytes(), data)
        self.prepare()
        verifier.verify(self.root, "v1.2.3", self.revision)
        other = self.root / "alignment-second.tar.gz"
        publisher.package(self.stage, other)
        self.assertEqual(self.archive.read_bytes(), other.read_bytes())

    def test_native_alignment_digest_requires_its_sha256_prefix(self):
        self.add_alignment()
        path = self.stage / "manifest.json"
        manifest = json.loads(path.read_text())
        manifest["alignments_hash"] = publisher.ALIGNMENTS_SHA256
        path.write_text(json.dumps(manifest))
        with self.assertRaises(ValueError):
            publisher.check_share(self.stage)
        builder = load("bare_alignment_refusal", ROOT / "build-repository-share.py")
        with self.assertRaises(ValueError):
            builder.export_share(lambda args: None, "fixture-quipu", ROOT.parent,
                                 self.root / "fixture.db", "CONSTRUCT {} WHERE {}", self.stage)

    def test_alignment_member_manifest_and_hash_are_one_binding(self):
        data = self.add_alignment()
        path = self.stage / "manifest.json"
        original = path.read_text()
        for field, value in (("files", {}), ("files", {"alignments": "foreign.ttl"}),
                             ("alignments_hash", None), ("alignments_hash", "0" * 64)):
            manifest = json.loads(original)
            manifest[field] = value
            path.write_text(json.dumps(manifest))
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                publisher.check_share(self.stage)
        path.write_text(original)
        member = self.stage / "alignments.ttl"
        for foreign in (data + b"# modified\n", b"# foreign empty carrier\n",
                        b"<https://example.org/a> <https://example.org/p> <https://example.org/b> .\n"):
            member.write_bytes(foreign)
            # Even a self-consistent foreign hash is not the reviewed carrier.
            manifest = json.loads(original)
            manifest["alignments_hash"] = "sha256:" + hashlib.sha256(foreign).hexdigest()
            path.write_text(json.dumps(manifest))
            with self.subTest(foreign=foreign), self.assertRaises(ValueError):
                publisher.check_share(self.stage)
        path.write_text(original)
        member.unlink()
        with self.assertRaises(ValueError):
            publisher.check_share(self.stage)

    def test_alignment_unsafe_stage_members_refuse(self):
        self.add_alignment()
        member = self.stage / "alignments.ttl"
        member.unlink()
        member.symlink_to(self.root / "absent")
        with self.assertRaises(ValueError):
            publisher.check_share(self.stage)
        member.unlink()
        os.mkfifo(member)
        with self.assertRaises(ValueError):
            publisher.check_share(self.stage)
        member.unlink()
        member.write_bytes(b"x" * (publisher.MAX_ALIGNMENT_BYTES + 1))
        with self.assertRaises(ValueError):
            publisher.check_share(self.stage)

    def test_alignment_input_status_and_special_files_refuse(self):
        builder = load("builder_input_refusal_test", ROOT / "build-repository-share.py")
        source = self.root / "source"
        knowledge = source / "docs/knowledge"
        knowledge.mkdir(parents=True)
        for name in ("alignments.ttl", "alignment-status.json"):
            (knowledge / name).write_bytes((ROOT.parent / "docs/knowledge" / name).read_bytes())
        carrier = knowledge / "alignments.ttl"
        status_path = knowledge / "alignment-status.json"
        original = status_path.read_text()
        for field, value in (("status", "approved"), ("approved_record_count", 1),
                             ("carrier_sha256", "0" * 64)):
            status = json.loads(original)
            status[field] = value
            status_path.write_text(json.dumps(status))
            with self.subTest(field=field), self.assertRaises(ValueError):
                builder.alignment_carrier(source)
        status_path.write_text(original)
        carrier.unlink()
        carrier.symlink_to(ROOT.parent / "docs/knowledge/alignments.ttl")
        with self.assertRaises(ValueError):
            builder.alignment_carrier(source)
        carrier.unlink()
        os.mkfifo(carrier)
        with self.assertRaises(ValueError):
            builder.alignment_carrier(source)

    def test_alignment_provenance_without_carrier_refuses(self):
        with self.assertRaisesRegex(ValueError, "new repository build omitted"):
            publisher.alignment_provenance(self.stage)
        self.prepare()
        self.proof_path.write_text(json.dumps({**self.proof, "alignments_sha256": publisher.ALIGNMENTS_SHA256}))
        with self.assertRaisesRegex(ValueError, "alignment provenance"):
            verifier.verify(self.root, "v1.2.3", self.revision)

    def test_alignment_provenance_must_match_verified_member(self):
        self.add_alignment()
        self.prepare()
        for value in (None, "f" * 64):
            proof = dict(self.proof)
            if value is None:
                proof.pop("alignments_sha256")
            else:
                proof["alignments_sha256"] = value
            self.proof_path.write_text(json.dumps(proof))
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "alignment provenance"):
                verifier.verify(self.root, "v1.2.3", self.revision)

    def test_alignment_archive_paths_duplicates_links_and_size_refuse(self):
        self.add_alignment()
        self.prepare()
        original = self.archive.read_bytes()
        for name, kind, size in (("../alignments.ttl", tarfile.REGTYPE, 1),
                                 ("/alignments.ttl", tarfile.REGTYPE, 1),
                                 ("alignments.ttl", tarfile.SYMTYPE, 0),
                                 ("alignments.ttl", tarfile.REGTYPE, 1),
                                 ("alignments.ttl", tarfile.REGTYPE, publisher.MAX_ALIGNMENT_BYTES + 1)):
            with tarfile.open(fileobj=io.BytesIO(original)) as source:
                entries = [(m, source.extractfile(m).read()) for m in source.getmembers()
                           if m.name != "alignments.ttl" or (name == "alignments.ttl" and kind == tarfile.REGTYPE and size == 1)]
            with tarfile.open(self.archive, "w:gz") as archive:
                for metadata, content in entries:
                    archive.addfile(metadata, io.BytesIO(content))
                extra = tarfile.TarInfo(name)
                extra.type, extra.size, extra.linkname = kind, size, "manifest.json"
                archive.addfile(extra, io.BytesIO(b"x" * size) if size else None)
            sha = publisher.digest(self.archive)
            self.archive.with_name(self.archive.name + ".sha256").write_text(sha + "  " + self.archive.name + "\n")
            self.proof_path.write_text(json.dumps({**self.proof, "archive_sha256": sha}))
            with self.subTest(name=name, kind=kind, size=size), self.assertRaisesRegex(ValueError, "unsafe archive"):
                verifier.verify(self.root, "v1.2.3", self.revision)

    def test_native_export_missing_binding_refuses_without_repair(self):
        builder = load("builder_alignment_refusal_test", ROOT / "build-repository-share.py")
        self.add_alignment()
        manifest = self.stage / "manifest.json"
        original = manifest.read_text()
        for mutation in ("missing", "declaration", "hash", "bytes"):
            self.add_alignment()
            def native_fixture(args):
                if mutation == "missing":
                    (self.stage / "alignments.ttl").unlink()
                elif mutation == "bytes":
                    (self.stage / "alignments.ttl").write_bytes(b"x" * 401)
                else:
                    value = json.loads(original)
                    value["files" if mutation == "declaration" else "alignments_hash"] = {} if mutation == "declaration" else "0" * 64
                    manifest.write_text(json.dumps(value))
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                builder.export_share(native_fixture, "fixture-quipu", ROOT.parent,
                                     self.root / "fixture.db", "CONSTRUCT {} WHERE {}", self.stage)

    def test_wait_is_bounded(self):
        calls, pauses = [], []

        class Result:
            returncode = 1

        def run(args, **kwargs):
            calls.append(args)
            return Result()

        with self.assertRaisesRegex(ValueError, "bounded"):
            verifier.wait("v1.2.3", self.revision, attempts=2, pause=pauses.append, run=run)
        self.assertEqual(len(calls), 2)
        self.assertEqual(pauses, [30])

    def staged_downloads(self, *reads):
        """Synthetic gh: each read exits 0 with only the named assets."""
        folders = []

        def download(args, **kwargs):
            folder = Path(args[args.index("--dir") + 1])
            # An earlier read must never complete a later one.
            self.assertEqual(list(folder.iterdir()), [])
            patterns = [args[i + 1] for i, arg in enumerate(args) if arg == "--pattern"]
            self.assertEqual(patterns, list(ASSETS))
            for name in reads[len(folders)]:
                shutil.copyfile(self.root / name, folder / name)
            folders.append(folder)
            return SimpleNamespace(returncode=0)

        return download, folders

    def test_verifier_names_every_missing_asset(self):
        self.prepare()
        for present in [(), *PARTIAL_SETS]:
            folder = Path(tempfile.mkdtemp(dir=self.root))
            for name in present:
                shutil.copyfile(self.root / name, folder / name)
            missing = [name for name in ASSETS if name not in present]
            with self.subTest(present=present), self.assertRaises(verifier.IncompleteSet) as refusal:
                verifier.verify(folder, "v1.2.3", self.revision)
            self.assertEqual(str(refusal.exception),
                             "incomplete repository pendant asset set; missing: " + ", ".join(missing))

    def test_polling_retries_each_partial_set_until_complete(self):
        self.prepare()
        for present in PARTIAL_SETS:
            download, folders = self.staged_downloads(present, ASSETS)
            pauses = []
            with self.subTest(present=present):
                proof = verifier.wait("v1.2.3", self.revision, attempts=3, pause=pauses.append, run=download)
                self.assertEqual(proof["archive_sha256"], publisher.digest(self.archive))
                self.assertEqual(len(folders), 2)
                self.assertEqual(pauses, [30])

    def test_polling_complete_set_never_pauses(self):
        self.prepare()
        download, folders = self.staged_downloads(ASSETS)
        verifier.wait("v1.2.3", self.revision, attempts=3, run=download,
                      pause=lambda _: self.fail("complete set paused"))
        self.assertEqual(len(folders), 1)

    def test_polling_persistent_partial_set_is_bounded_and_named(self):
        self.prepare()
        for present in PARTIAL_SETS:
            download, folders = self.staged_downloads(present, present, present)
            pauses = []
            missing = ", ".join(name for name in ASSETS if name not in present)
            with self.subTest(present=present), self.assertRaises(ValueError) as refusal:
                verifier.wait("v1.2.3", self.revision, attempts=3, pause=pauses.append, run=download)
            self.assertTrue(str(refusal.exception).endswith("asset set; missing: " + missing))
            self.assertIn("bounded", str(refusal.exception))
            self.assertEqual(len(folders), 3)
            self.assertEqual(pauses, [30, 30])

    def test_polling_never_combines_assets_from_two_reads(self):
        self.prepare()
        download, folders = self.staged_downloads(ASSETS[:1], ASSETS[1:])
        with self.assertRaisesRegex(ValueError, "incomplete"):
            verifier.wait("v1.2.3", self.revision, attempts=2, pause=lambda _: None, run=download)
        self.assertEqual(len(folders), 2)

    def test_polling_refuses_complete_invalid_set_without_retry(self):
        self.prepare()
        wrong = "f" * 64
        cases = [
            ("wrong tag", self.proof_path, json.dumps({**self.proof, "release_tag": "v9.9.9"}), "provenance mismatch"),
            ("provenance digest", self.proof_path, json.dumps({**self.proof, "archive_sha256": wrong}), "provenance mismatch"),
            ("engine digest", self.proof_path, json.dumps({**self.proof, "quipu_sha256": "short"}), "engine/indexer digest"),
            ("checksum", self.root / ASSETS[1], wrong + "  " + ASSETS[0] + "\n", "archive checksum"),
            ("empty checksum", self.root / ASSETS[1], "", "archive checksum"),
            ("archive bytes", self.archive, "corrupt", "archive checksum"),
        ]
        for name, path, content, refusal in cases:
            original = path.read_bytes()
            path.write_text(content)
            # The first read is partial, so the refusal comes from inside a poll.
            download, folders = self.staged_downloads(ASSETS[:2], ASSETS, ASSETS)
            pauses = []
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, refusal):
                verifier.wait("v1.2.3", self.revision, attempts=3, pause=pauses.append, run=download)
            self.assertEqual((len(folders), pauses), (2, [30]))
            path.write_bytes(original)

    def test_completion_event_refuses_partial_set_without_retry(self):
        self.prepare()
        original_wait = verifier.wait
        for present in PARTIAL_SETS:
            download, folders = self.staged_downloads(present)

            def one_read(tag, revision, **kwargs):
                return original_wait(tag, revision, run=download,
                                     pause=lambda _: self.fail("event receiver slept"), **kwargs)

            with self.subTest(present=present), \
                    patch.object(verifier.subprocess, "check_output", return_value=self.revision), \
                    patch.object(verifier, "wait", side_effect=one_read):
                with self.assertRaisesRegex(ValueError, "incomplete repository pendant asset set"):
                    verifier.verify_published_event(self.publication_event())
            self.assertEqual(len(folders), 1)

    def publication_event(self):
        return {"action": publisher.PUBLISHED_EVENT,
                "repository": {"full_name": publisher.EVENT_REPOSITORY},
                "client_payload": {"schema": "quipu.repository-share-published/v1",
                                   "release_tag": "v1.2.3", "source_revision": self.revision,
                                   "archive_sha256": publisher.digest(self.archive)}}

    def event_readback(self, event, *, corrupt=False):
        original_wait = verifier.wait
        calls = []

        def download(args, **kwargs):
            calls.append(args)
            folder = Path(args[args.index("--dir") + 1])
            for path in (self.archive, self.proof_path,
                         self.archive.with_name(self.archive.name + ".sha256")):
                shutil.copyfile(path, folder / path.name)
            if corrupt:
                (folder / self.archive.name).write_bytes(b"corrupt public asset")
            return SimpleNamespace(returncode=0)

        def one_read(tag, revision, **kwargs):
            self.assertEqual(kwargs, {"attempts": 1})
            return original_wait(tag, revision, run=download, **kwargs)

        with patch.object(verifier.subprocess, "check_output", return_value=self.revision + "\n"), \
                patch.object(verifier, "wait", side_effect=one_read):
            result = verifier.verify_published_event(event)
        self.assertEqual(len(calls), 1)
        return result

    def test_completion_event_reads_real_trio_once(self):
        self.prepare()
        result = self.event_readback(self.publication_event())
        self.assertEqual(result["source_revision"], self.revision)

    def test_completion_event_refuses_corrupt_public_bytes(self):
        self.prepare()
        with self.assertRaisesRegex(ValueError, "checksum"):
            self.event_readback(self.publication_event(), corrupt=True)

    def test_completion_event_refuses_changed_digest(self):
        self.prepare()
        event = self.publication_event()
        event["client_payload"]["archive_sha256"] = "f" * 64
        with self.assertRaisesRegex(ValueError, "event archive digest"):
            self.event_readback(event)

    def test_completion_event_rejects_identity_before_lookup(self):
        self.prepare()
        mutations = [("action", "unrelated"), ("repository", {"full_name": "other/project"}),
                     ("client_payload", None)]
        for key, value in mutations:
            with self.subTest(key=key), patch.object(verifier.subprocess, "check_output") as lookup, \
                    patch.object(verifier, "wait") as read:
                with self.assertRaises(ValueError):
                    verifier.verify_published_event({**self.publication_event(), key: value})
                lookup.assert_not_called()
                read.assert_not_called()
        for key, value in [("schema", "other"), ("release_tag", "v1.2.3;echo injected"),
                           ("release_tag", None), ("source_revision", "main"),
                           ("source_revision", []), ("archive_sha256", "invalid")]:
            event = self.publication_event()
            event["client_payload"][key] = value
            with self.subTest(key=key, value=value), \
                    patch.object(verifier.subprocess, "check_output") as lookup:
                with self.assertRaises(ValueError):
                    verifier.verify_published_event(event)
                lookup.assert_not_called()

    def test_completion_event_refuses_wrong_tag_commit_before_download(self):
        self.prepare()
        with patch.object(verifier.subprocess, "check_output", return_value="f" * 40), \
                patch.object(verifier, "wait") as read:
            with self.assertRaisesRegex(ValueError, "does not match release tag"):
                verifier.verify_published_event(self.publication_event())
            read.assert_not_called()

    def test_completion_event_absent_assets_never_sleeps_or_retries(self):
        self.prepare()
        original_wait = verifier.wait
        calls = []

        def missing(args, **kwargs):
            calls.append(args)
            return SimpleNamespace(returncode=1)

        def one_read(tag, revision, **kwargs):
            return original_wait(tag, revision, run=missing,
                                 pause=lambda _: self.fail("event receiver slept"), **kwargs)

        with patch.object(verifier.subprocess, "check_output", return_value=self.revision), \
                patch.object(verifier, "wait", side_effect=one_read):
            with self.assertRaisesRegex(ValueError, "unverified"):
                verifier.verify_published_event(self.publication_event())
        self.assertEqual(len(calls), 1)

    def run_fixture_publication(self, *, corrupt=False, dispatch_fails=False, present=(), downloaded=ASSETS):
        self.add_alignment()
        tooling = self.root / "tooling"
        tooling.mkdir(exist_ok=True)
        binary = self.root / "quipu"
        binary.write_bytes(b"fixture engine")
        server = self.root / "quipu-server"
        server.write_bytes(b"fixture server")
        bobbin = self.root / "bobbin"
        bobbin.write_bytes(b"fixture indexer")
        output = Path(tempfile.mkdtemp(dir=self.root)) / "output"
        events = []

        def build(revision, source, tooling, binary, bobbin, stage):
            shutil.copytree(self.stage, stage)

        builder = SimpleNamespace(build=build)
        spec = SimpleNamespace(loader=SimpleNamespace(exec_module=lambda module: None))

        def command(args, *, input=None):
            args = [str(arg) for arg in args]
            if args[0] == "git":
                return "" if "status" in args else self.revision + "\n"
            if args[:3] == ["gh", "release", "view"]:
                return json.dumps({"assets": [{"name": name} for name in present]})
            if args[:3] == ["gh", "release", "upload"]:
                events.append("upload")
                return ""
            if args[:3] == ["gh", "release", "download"]:
                events.append("download")
                folder = Path(args[args.index("--dir") + 1])
                for name in downloaded:
                    shutil.copyfile(output / name, folder / name)
                if corrupt:
                    next(folder.iterdir()).write_bytes(b"wrong bytes")
                return ""
            self.assertEqual(args, ["gh", "api", "--method", "POST",
                                    "repos/intigraph/shantytown/dispatches", "--input", "-"])
            events.append("dispatch")
            delivery = json.loads((output / "delivery.json").read_text())
            self.assertTrue(delivery["published_and_read_back"])
            self.assertEqual(set(delivery["assets"]), set(delivery["asset_sha256"]))
            payload = json.loads(input)
            self.assertEqual(payload, json.loads((output / "verification-event.started.json").read_text()))
            self.assertEqual(payload["client_payload"]["source_revision"], self.revision)
            self.assertEqual(payload["client_payload"]["archive_sha256"], delivery["archive_sha256"])
            if dispatch_fails:
                raise subprocess.CalledProcessError(1, args)
            return ""

        environment = {"QUIPU_SHARE_ENGINE_BIN": str(binary), "QUIPU_SHARE_ENGINE_SOURCE": str(tooling),
                       "QUIPU_SHARE_ENGINE_REVISION": self.revision,
                       "QUIPU_SHARE_ENGINE_BIN_SHA256": publisher.digest(binary),
                       "QUIPU_SHARE_ENGINE_SERVER_SHA256": publisher.digest(server),
                       "QUIPU_SHARE_BOBBIN": str(bobbin), "QUIPU_SHARE_BOBBIN_SHA256": publisher.digest(bobbin)}
        with patch.dict(os.environ, environment), patch.object(publisher, "held", return_value=False), \
                patch.object(publisher, "command", side_effect=command), \
                patch.object(publisher.importlib.util, "spec_from_file_location", return_value=spec), \
                patch.object(publisher.importlib.util, "module_from_spec", return_value=builder):
            try:
                receipt = publisher.publish("v1.2.3", self.revision, output)
            except (ValueError, subprocess.CalledProcessError):
                self.assertFalse((output / "verification-event.accepted.json").exists())
                if present:
                    # Refused before anything is retained, uploaded or signalled.
                    self.assertEqual(events, [])
                    self.assertFalse(output.exists())
                elif corrupt or downloaded != ASSETS:
                    self.assertEqual(events, ["upload", "download"])
                    self.assertFalse((output / "delivery.json").exists())
                else:
                    self.assertEqual(events, ["upload", "download", "dispatch"])
                    self.assertTrue((output / "delivery.json").exists())
                    self.assertTrue((output / "verification-event.started.json").exists())
                raise
        self.assertEqual(events, ["download", "dispatch"] if present else ["upload", "download", "dispatch"])
        self.assertTrue((output / "verification-event.accepted.json").exists())
        return receipt

    def test_publisher_signals_only_after_real_trio_readback_and_receipt(self):
        self.assertTrue(self.run_fixture_publication()["published_and_read_back"])

    def test_publisher_refuses_each_partial_set_before_upload(self):
        for present in PARTIAL_SETS:
            # An unrelated release asset must not hide or complete the set.
            with self.subTest(present=present), self.assertRaisesRegex(ValueError, "partial publication"):
                self.run_fixture_publication(present=(*present, "unrelated.whl"))

    def test_publisher_reads_back_complete_set_without_upload(self):
        self.assertTrue(self.run_fixture_publication(present=ASSETS)["published_and_read_back"])

    def test_publisher_names_missing_assets_before_comparing_bytes(self):
        for downloaded in [(), *PARTIAL_SETS]:
            with self.subTest(downloaded=downloaded):
                with self.assertRaises(ValueError) as refusal:
                    self.run_fixture_publication(downloaded=downloaded, corrupt=downloaded == ASSETS[:1])
                missing = [name for name in ASSETS if name not in downloaded]
                self.assertEqual(str(refusal.exception),
                                 "incomplete repository pendant asset set; missing: " + ", ".join(missing))

    def test_publisher_does_not_signal_corrupt_readback(self):
        with self.assertRaisesRegex(ValueError, "differs"):
            self.run_fixture_publication(corrupt=True)

    def test_dispatch_failure_retains_delivery_and_never_reuploads(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_fixture_publication(dispatch_fails=True)


def load_tests(loader, tests, pattern):
    provider_tests = load("repository_embedding_controls", ROOT / "test-repository-share-embedding.py")
    tests.addTests(loader.loadTestsFromModule(provider_tests))
    return tests


class CommandStderr(unittest.TestCase):
    """A failed tool's own stderr must reach this process's stderr."""

    def run_command(self, code):
        import contextlib
        import io
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            try:
                return publisher.command([sys.executable, "-c", code]), err.getvalue(), None
            except subprocess.CalledProcessError as error:
                return None, err.getvalue(), error

    def test_failed_command_surfaces_its_stderr_and_still_raises(self):
        out, err, error = self.run_command(
            "import sys; sys.stderr.write('HTTP 422: asset name already exists'); sys.exit(3)")
        self.assertIsNotNone(error)
        self.assertEqual(error.returncode, 3)
        self.assertIn("HTTP 422: asset name already exists", err)
        self.assertIn("exited 3", err)

    def test_failed_command_stderr_is_bounded(self):
        _, err, error = self.run_command("import sys; sys.stderr.write('x' * 20000 + 'TAIL'); sys.exit(1)")
        self.assertIsNotNone(error)
        self.assertIn("TAIL", err)
        self.assertLess(len(err), 8500)

    def test_success_returns_stdout_and_stays_quiet(self):
        out, err, error = self.run_command("print('ok')")
        self.assertIsNone(error)
        self.assertEqual(out, "ok\n")
        self.assertEqual(err, "")


if __name__ == "__main__":
    unittest.main()
