"""Incremental scrub: same bytes as a full scrub, without cleaning old records again.

Every case compares the incremental derivative with a separate full scrub of the same
raw bytes. Synthetic transcripts only.
"""
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SCRUB = SCRIPTS / "st-history-scrub.sh"
TOKEN = "ghp_" + "A" * 22
KEY = ("-----BEGIN " + "OPENSSH PRIVATE KEY-----\n" + "c3ludGhldGljLWtleS1ib2R5\n" * 4
       + "-----END " + "OPENSSH PRIVATE KEY-----")


def line(**record):
    return json.dumps(record).encode() + b"\n"


BASE = (line(text="first") + line(text=f"token {TOKEN}") + line(text=KEY)
        + line(type="custom_tool_call_output", output="tool output"))


class Archive:
    def __init__(self, root, script=SCRUB):
        self.root, self.script = root, script
        self.raw, self.out = root / "raw", root / "out"
        self.source = self.raw / "tester/a.jsonl"
        self.derived = self.out / "tester/a.jsonl"
        self.marker = self.out / "tester/a.jsonl.scrub-policy"
        self.source.parent.mkdir(parents=True)

    def scrub(self, *args, **extra):
        env = dict(os.environ, ST_HISTORY_DIR=str(self.raw),
                   ST_HISTORY_SCRUBBED_DIR=str(self.out), **extra)
        return subprocess.run([str(self.script), "--agent", "tester", *args], env=env,
                              capture_output=True, text=True, timeout=60)

    def opened(self, tmp_path):
        """Run a scrub; return its result and the transcript files it opened."""
        hook, log = tmp_path / "audit", tmp_path / "audit/opened"
        hook.mkdir(exist_ok=True)
        (hook / "sitecustomize.py").write_text(
            "import os, sys\n"
            f"fd = os.open({str(log)!r}, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)\n"
            "def note(event, args):\n"
            "    if event == 'open' and str(args[0]).endswith('.jsonl'):\n"
            "        os.write(fd, os.fsencode(args[0]) + b'\\n')\n"
            "sys.addaudithook(note)\n")
        result = self.scrub(PYTHONPATH=str(hook))
        return result, set(log.read_text().splitlines())

    def cleaned(self, *args):
        result = self.scrub(*args)
        assert result.returncode == 0, result.stdout + result.stderr
        return int(re.search(r"(\d+) record\(s\) cleaned", result.stdout)[1])


@pytest.fixture
def archive(tmp_path):
    result = Archive(tmp_path / "live")
    result.source.write_bytes(BASE)
    assert result.cleaned() == 4
    return result


def full(tmp_path, raw):
    reference = Archive(tmp_path / f"full-{len(list(tmp_path.iterdir()))}")
    reference.source.write_bytes(raw)
    reference.cleaned("--full")
    return reference.derived.read_bytes()


def test_append_cleans_only_the_new_records(archive, tmp_path):
    for number in range(3):
        with archive.source.open("ab") as stream:
            stream.write(line(text=f"new {number} {TOKEN}"))
        assert archive.cleaned() == 1
        assert archive.derived.read_bytes() == full(tmp_path, archive.source.read_bytes())
    assert TOKEN.encode() not in archive.derived.read_bytes()


def random_record(rng, number):
    return rng.choice([
        lambda: line(text=f"plain {number} \u00e9\u2028"),
        lambda: line(text=f"token {number} {TOKEN}"),
        lambda: line(text=f"{number} {KEY}"),
        lambda: line(type="tool_result", content=f"result {number}"),
        lambda: line(role="user", toolUseResult={"stdout": TOKEN}, number=number),
        lambda: b"not json %d\n" % number,
        lambda: b"\n",
        lambda: b'{"carriage": 1}\r\n',
    ])()


@pytest.mark.parametrize("seed", range(4))
def test_any_sequence_of_changes_equals_a_full_scrub(tmp_path, seed):
    rng, archive, raw = random.Random(seed), Archive(tmp_path / "live"), b""
    steps = ["append", "half", "append", "truncate", "append", "rewrite", "half", "append"]
    rng.shuffle(steps)
    for number, step in enumerate(steps):
        added = b"".join(random_record(rng, 10 * number + i) for i in range(rng.randint(1, 4)))
        if step == "truncate":
            raw = raw[:rng.randint(0, len(raw))]
        elif step == "rewrite":
            raw = raw.replace(b"plain", b"other") + added
        elif step == "half":
            raw += added + (partial := line(text=f"half {TOKEN} {KEY}"))[:rng.randint(1, len(partial))]
        else:
            raw += added
        # Capture publishes a new file; an in-place write is covered too.
        target = archive.source
        if rng.random() < .5:
            target = target.with_suffix(".new")
        target.write_bytes(raw)
        target.replace(archive.source)
        archive.cleaned()
        derived = archive.derived.read_bytes()
        assert derived == full(tmp_path, raw), (seed, number, step)
        assert TOKEN.encode() not in derived and b"c3ludG" not in derived
        assert (mode(archive.derived), mode(archive.derived.parent)) == (0o600, 0o700)


def test_append_extends_the_derivative_in_place(archive, tmp_path):
    inode = archive.derived.stat().st_ino
    archive.source.write_bytes(BASE + line(text="more"))
    assert archive.cleaned() == 1
    assert archive.derived.stat().st_ino == inode
    # A rewrite must not be patched into the old file: readers keep a whole one.
    archive.source.write_bytes(line(text="rewritten"))
    archive.cleaned()
    assert archive.derived.stat().st_ino != inode


@pytest.mark.parametrize("shape", ["hardlink", "public"])
def test_shared_derivative_is_replaced_and_not_changed_in_place(archive, tmp_path, shape):
    old = archive.derived.read_bytes()
    other = tmp_path / "other"
    if shape == "hardlink":
        os.link(archive.derived, other)
    else:
        archive.derived.chmod(0o644)
    archive.source.write_bytes(BASE + line(text="more"))
    assert archive.cleaned() == 1
    assert archive.derived.read_bytes() == full(tmp_path, archive.source.read_bytes())
    assert mode(archive.derived) == 0o600
    assert shape == "public" or other.read_bytes() == old


@pytest.mark.parametrize("written", ["part of the append", "append without its record"])
def test_interrupted_append_is_completed_by_the_next_run(archive, tmp_path, written):
    marker = archive.marker.read_bytes()
    archive.source.write_bytes(BASE + line(text="more"))
    archive.cleaned()
    archive.marker.write_bytes(marker)
    if written == "part of the append":
        os.truncate(archive.derived, archive.derived.stat().st_size - 5)
    assert archive.cleaned() == 1
    assert archive.derived.read_bytes() == full(tmp_path, archive.source.read_bytes())


def disk_calls(archive, tmp_path):
    """Run a scrub; return its fsync and replace calls in order."""
    hook, log = tmp_path / "audit", tmp_path / "audit/calls"
    hook.mkdir(exist_ok=True)
    (hook / "sitecustomize.py").write_text(
        "import json, os\n"
        f"log = os.open({str(log)!r}, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)\n"
        "fsync, replace = os.fsync, os.replace\n"
        "def note(*call): os.write(log, json.dumps(call).encode() + b'\\n')\n"
        "def noted_fsync(fd):\n"
        "    info = os.fstat(fd); fsync(fd); note('fsync', info.st_ino, info.st_size)\n"
        "def noted_replace(old, new):\n"
        "    replace(old, new); note('replace', os.stat(new).st_ino, str(new))\n"
        "os.fsync, os.replace = noted_fsync, noted_replace\n")
    result = archive.scrub(PYTHONPATH=str(hook))
    assert result.returncode == 0, result.stdout + result.stderr
    return [json.loads(call) for call in log.read_text().splitlines()]


@pytest.mark.parametrize("shape", ["append", "full", "hardlink", "relocated-full"])
def test_derivative_is_on_the_disk_before_its_record(archive, tmp_path, shape):
    archive.source.write_bytes(BASE + line(text="more"))
    if shape == "hardlink":
        os.link(archive.derived, tmp_path / "other")
    elif shape == "relocated-full":
        relocate(archive, tmp_path)
    if "full" in shape:
        archive.marker.unlink()
    calls = disk_calls(archive, tmp_path)
    leaf = archive.derived.resolve()
    record = calls.index(["replace", archive.marker.stat().st_ino, str(archive.marker)])
    # The size shows that the buffered bytes were written before the fsync.
    synced = calls.index(["fsync", leaf.stat().st_ino, leaf.stat().st_size])
    assert synced < record
    if shape != "append":
        # A new file also needs its name on the disk, in its own directory.
        named = calls.index(["replace", leaf.stat().st_ino, str(leaf)])
        directory = [i for i, call in enumerate(calls)
                     if call[:2] == ["fsync", leaf.parent.stat().st_ino]]
        assert synced < named < directory[0] < record


@pytest.mark.parametrize("shape", ["shorter", "longer"])
def test_old_derivative_with_a_new_record_is_rebuilt(archive, tmp_path, shape):
    if shape == "longer":
        # The placeholder of a half-written line is longer than this whole record.
        archive.source.write_bytes(BASE + b'{"a"')
        archive.cleaned()
    old = archive.derived.read_bytes()
    archive.source.write_bytes(BASE + b'{"a": 1}\n')
    archive.cleaned()
    new = archive.derived.read_bytes()
    assert (len(old) > len(new)) == (shape == "longer")
    archive.derived.write_bytes(old)  # what a crash left when only the record was kept
    assert archive.cleaned() == 5
    assert archive.derived.read_bytes() == new == full(tmp_path, archive.source.read_bytes())
    assert archive.cleaned() == 0


def test_unchanged_sessions_are_judged_without_reading_them(archive, tmp_path):
    second = archive.raw / "tester/b.jsonl"
    second.write_bytes(BASE)
    archive.cleaned()
    result, opened = archive.opened(tmp_path)
    assert result.returncode == 0 and opened == set()
    # The probe can see an opened file, and only the changed session is opened.
    second.write_bytes(BASE + line(text="more"))
    result, opened = archive.opened(tmp_path)
    assert result.returncode == 0
    assert opened == {str(second), str(archive.out / "tester/b.jsonl")}


@pytest.mark.parametrize("dirty", [False, True])
def test_refused_relocation_is_checked_once_and_stays_refused(archive, tmp_path, dirty):
    target = relocate(archive, tmp_path, directory=0o775)
    if dirty:
        target.write_text(json.dumps({"text": TOKEN}) + "\n")
    archive.source.write_bytes(BASE + line(text="more"))
    expected = 2 if dirty else 1
    result, opened = archive.opened(tmp_path)
    # The transcript is not cleaned for a write that is going to be refused.
    assert result.returncode == expected and opened == {str(archive.derived)}
    result, opened = archive.opened(tmp_path)
    assert result.returncode == expected and opened == set()
    assert "need 0700" in result.stderr and "NOT CLEAN" in result.stdout
    # A kept count belongs to one exact file: new bytes are parsed again.
    target.write_text(json.dumps({"text": "clean" if dirty else TOKEN}) + "\n")
    result, opened = archive.opened(tmp_path)
    assert result.returncode == 3 - expected and opened == {str(archive.derived)}
    verdicts = archive.out / "tester/.scrub-residual.json"
    assert mode(verdicts) == 0o600 and TOKEN not in verdicts.read_text()


def test_kept_residual_count_does_not_outlive_its_policy(archive, tmp_path):
    relocate(archive, tmp_path, directory=0o775)
    archive.source.write_bytes(BASE + line(text="more"))
    assert archive.scrub().returncode == 1
    archive.script = changed_policy(tmp_path)
    assert archive.scrub().returncode == 2


def test_contaminated_unchanged_session_is_reported_at_every_run(archive):
    archive.derived.write_text(json.dumps({"text": TOKEN}) + "\n")
    for _ in range(2):
        result = archive.scrub()
        assert result.returncode == 2 and "NOT CLEAN" in result.stdout


@pytest.mark.parametrize("dirty", [False, True])
def test_hits_are_reported_when_their_count_cannot_be_kept(archive, dirty):
    (archive.out / "tester/.scrub-residual.json").mkdir()  # cannot be replaced by a file
    if dirty:
        archive.derived.write_text(json.dumps({"text": TOKEN}) + "\n")
    else:
        os.utime(archive.derived, ns=(1, 1))
    for _ in range(2):
        result = archive.scrub()
        assert result.returncode == (2 if dirty else 1)
        assert f"{archive.out / 'tester'}: {int(dirty)}\n" in result.stdout
        assert "FAILED to keep residual counts" in result.stderr


@pytest.mark.parametrize("change", ["rewrite-same-length", "rewrite-and-grow", "truncate", "empty"])
def test_changed_source_falls_back_to_a_full_scrub(archive, tmp_path, change):
    rewritten = BASE.replace(b"first", b"other")
    body = {"rewrite-same-length": rewritten,
            "rewrite-and-grow": rewritten + line(text="more"),
            "truncate": b"".join(BASE.splitlines(True)[:2]),
            "empty": b""}[change]
    before = archive.source.stat()
    archive.source.write_bytes(body)
    # An unchanged modification time must not hide the change.
    os.utime(archive.source, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert archive.cleaned() == body.count(b"\n")
    assert archive.derived.read_bytes() == full(tmp_path, body)
    assert b"first" not in archive.derived.read_bytes() or change == "truncate"


def changed_policy(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(SCRIPTS / "history_archive.py", scripts)
    changed = scripts / SCRUB.name
    changed.write_text(SCRUB.read_text().replace(
        'PATS = [\n', 'PATS = [\n    ("new", re.compile(rb"first")),\n'))
    changed.chmod(0o755)
    return changed


def test_policy_change_cleans_every_record_again(archive, tmp_path):
    assert b"first" in archive.derived.read_bytes()
    archive.script = changed_policy(tmp_path)
    assert archive.cleaned() == 4
    assert b"first" not in archive.derived.read_bytes()
    assert b"[REDACTED:new:" in archive.derived.read_bytes()


def test_private_key_record_cut_at_every_byte_never_leaks(tmp_path):
    record = line(text="before " + KEY + " after")
    # Header, body, footer and both sides of the final newline.
    cuts = [record.index(b"PRIVATE"), record.index(b"c3ludG") + 5, record.index(b"END") + 2,
            len(record) - 1, len(record)]
    for number, cut in enumerate(cuts):
        archive = Archive(tmp_path / f"cut-{number}")
        for raw in (BASE + record[:cut], BASE + record, BASE + record + line(text="later")):
            archive.source.write_bytes(raw)
            archive.cleaned()
            derived = archive.derived.read_bytes()
            assert b"c3ludG" not in derived
            assert derived == full(tmp_path, raw)


def test_private_key_over_physical_lines_is_removed(archive, tmp_path):
    raw = BASE
    for part in KEY.encode().splitlines(True) + [b"\n", line(text="later")]:
        raw += part
        archive.source.write_bytes(raw)
        archive.cleaned()
        assert b"c3ludG" not in archive.derived.read_bytes()
        assert archive.derived.read_bytes() == full(tmp_path, raw)


def test_incomplete_line_is_cleaned_when_the_rest_arrives(archive, tmp_path):
    record = line(text=f"late {TOKEN}")
    archive.source.write_bytes(BASE + record[:-9])
    archive.cleaned()
    assert archive.derived.read_bytes().endswith(b'{"type":"omitted_unparseable_record"}\n')
    archive.source.write_bytes(BASE + record)
    assert archive.cleaned() == 1
    derived = archive.derived.read_bytes()
    assert b"omitted_unparseable_record" not in derived and b"late [REDACTED:ghp:" in derived
    assert derived == full(tmp_path, BASE + record)


@pytest.mark.parametrize("damage", ["derivative", "marker-json", "marker-field", "marker-gone"])
def test_unproven_earlier_output_is_not_extended(archive, tmp_path, damage):
    if damage == "derivative":
        archive.derived.write_bytes(archive.derived.read_bytes().replace(b"first", b"wrong"))
    elif damage == "marker-json":
        archive.marker.write_text("{")
    elif damage == "marker-field":
        state = json.loads(archive.marker.read_text())
        archive.marker.write_text(json.dumps({**state, "raw_bytes": "10"}))
    else:
        archive.marker.unlink()
    raw = BASE + line(text="more")
    archive.source.write_bytes(raw)
    assert archive.cleaned() == 5
    assert archive.derived.read_bytes() == full(tmp_path, raw)


def test_marker_holds_no_transcript_text(archive):
    text = archive.marker.read_text()
    assert "first" not in text and TOKEN not in text
    assert archive.marker.stat().st_mode & 0o777 == 0o600


# --- relocated derivatives ----------------------------------------------------

def relocate(archive, tmp_path, *, directory=0o700, file=0o600, suffix=False):
    data = archive.derived.read_bytes()
    name = "a.jsonl" + (".recaptured-" + hashlib.sha256(data).hexdigest()[:12] if suffix else "")
    target = tmp_path / "cold/tester" / name
    target.parent.mkdir(parents=True)
    target.write_bytes(data)
    target.chmod(file)
    target.parent.chmod(directory)
    archive.derived.unlink()
    archive.derived.symlink_to(target)
    return target


def mode(path):
    return path.stat().st_mode & 0o777


def test_incremental_scrub_updates_a_relocated_derivative(archive, tmp_path):
    target = relocate(archive, tmp_path)
    archive.source.write_bytes(BASE + line(text="more"))
    assert archive.cleaned() == 1
    assert archive.derived.is_symlink()
    assert target.read_bytes() == full(tmp_path, archive.source.read_bytes())


@pytest.mark.parametrize("suffix", [False, True])
@pytest.mark.parametrize("modes,reason", [
    ({"directory": 0o775}, "target directory mode is 0775"),
    ({"file": 0o664}, "target file mode is 0664"),
])
def test_public_relocation_refuses_with_its_reason_until_explicit_repair(
        archive, tmp_path, modes, reason, suffix):
    target = relocate(archive, tmp_path, suffix=suffix, **modes)
    before = mode(target), mode(target.parent), target.read_bytes()
    archive.source.write_bytes(BASE + line(text="more"))
    for args in ((), ("--full",)):
        refused = archive.scrub(*args)
        assert refused.returncode == 1
        assert reason in refused.stderr and "1 file(s) failed" in refused.stdout
        assert (mode(target), mode(target.parent), target.read_bytes()) == before
    link = os.readlink(archive.derived)
    assert archive.cleaned("--repair-relocations") == 5, "a public copy is rebuilt, not reused"
    assert (mode(target), mode(target.parent)) == (0o600, 0o700)
    assert os.readlink(archive.derived) == link
    assert target.read_bytes() == full(tmp_path, archive.source.read_bytes())
    # The ordinary stop path now works with no further repair.
    archive.source.write_bytes(archive.source.read_bytes() + line(text="again"))
    assert archive.cleaned() == 1


@pytest.mark.parametrize("fault", ["name", "directory-name", "hardlink", "digest", "raw"])
def test_repair_changes_no_mode_when_the_layout_is_wrong(archive, tmp_path, fault):
    target = relocate(archive, tmp_path, directory=0o775, file=0o664, suffix=fault == "digest")
    if fault == "name":
        target = target.rename(target.with_name("other.jsonl"))
    elif fault == "directory-name":
        target = target.parent.rename(tmp_path / "cold/other") / target.name
    elif fault == "hardlink":
        os.link(target, tmp_path / "second")
    elif fault == "digest":
        target.write_bytes(b"changed\n")
    else:
        target = archive.source
        target.chmod(0o664)
        target.parent.chmod(0o775)
    archive.derived.unlink()
    archive.derived.symlink_to(target)
    before = mode(target), mode(target.parent), target.read_bytes()
    result = archive.scrub("--repair-relocations")
    assert result.returncode != 0 and "FAILED scrub" in result.stderr
    assert (mode(target), mode(target.parent), target.read_bytes()) == before


def test_one_refused_file_does_not_stop_the_other_sessions(archive, tmp_path):
    relocate(archive, tmp_path, directory=0o775)
    archive.source.write_bytes(BASE + line(text="more"))
    (archive.raw / "tester/b.jsonl").write_bytes(line(text=TOKEN))
    result = archive.scrub()
    assert result.returncode == 1, "a refused file must keep the run failed"
    assert "scrubbed 1 file(s)" in result.stdout
    assert b"[REDACTED:ghp:" in (archive.out / "tester/b.jsonl").read_bytes()
    assert TOKEN not in result.stdout + result.stderr


def test_worker_runs_the_hook_at_lower_priority(tmp_path):
    hook = tmp_path / "hook"
    # Bare `nice` printing the niceness is GNU coreutils; BSD `nice` prints usage.
    hook.write_text(f'#!/bin/sh\necho "nice=$({sys.executable} -c \'import os; print(os.nice(0))\')"\n')
    hook.chmod(0o700)
    subprocess.run([sys.executable, str(SCRIPTS / "history_worker.py"), str(tmp_path), str(hook)],
                   check=True, timeout=10)
    assert (tmp_path / "worker.log").read_text() == f"nice={min(19, os.nice(0) + 10)}\n"
