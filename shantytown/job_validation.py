"""Run repository checks against committed source, without the projected job kit."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import argparse
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib

from .pr_preflight import Refused, require_clean_source


# Complete suites measured 1027 s and 1346 s with 8 workers on a shared laptop;
# the old 900 s cut them at about 93% and never produced a result. Twice the
# slowest measured run leaves room for a busier host.
DEFAULT_TIMEOUT = 2700
# The exit status timeout(1) uses, so a cut run never reads as a test failure
# (1) or an unproved validation (2).
LIMIT_EXIT = 124
# How long the check's process group gets to exit on TERM before KILL.
_GRACE = 5.0


class LimitReached(Refused):
    """A validation run hit its limit; nothing it produced is a test outcome."""

    def __init__(self, stage, limit):
        super().__init__(
            f"validation limit reached: {stage} ran past {limit:g} seconds and its whole "
            "process tree was ended; no test outcome is taken from a cut run. Raise the "
            "limit with --timeout SECONDS or `timeout` under [tool.shantytown.validation] "
            "in pyproject.toml")
        self.limit = limit


def _group_alive(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # macOS answers EPERM for a group whose only members are zombies.
        return False
    return True


def _signal_group(pgid, sig):
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _end_group(process):
    """End every process in the check's own group, then reap the leader.

    subprocess.run(timeout=...) ends only the direct child. pytest and its
    workers below it kept running in a clone the caller then deleted, filling
    the log with FileNotFoundError and holding CPU on a shared host."""
    pgid = process.pid
    if process.poll() is not None and not _group_alive(pgid):
        return
    _signal_group(pgid, signal.SIGTERM)
    deadline = time.monotonic() + _GRACE
    while time.monotonic() < deadline:
        if process.poll() is not None and not _group_alive(pgid):
            return
        time.sleep(0.05)
    _signal_group(pgid, signal.SIGKILL)
    process.wait()


def _tee(stream, sink):
    for line in iter(stream.readline, b""):
        text = line.decode("utf-8", "replace")
        sink.append(text)
        sys.stdout.write(text)
        sys.stdout.flush()
    stream.close()


def _run_bounded(command, *, timeout, stage, transcript=None, **kwargs):
    # A new session makes the command lead its own process group, so the group
    # can be ended as a whole on Linux and macOS alike.
    reader = None
    if transcript is not None:
        # A focused run is judged on what it printed as well as its exit
        # status: a Godot script that failed to parse exited 0 and published.
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    process = subprocess.Popen(command, start_new_session=True, **kwargs)
    if transcript is not None:
        reader = threading.Thread(target=_tee, args=(process.stdout, transcript), daemon=True)
        reader.start()
    try:
        return process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        raise LimitReached(stage, timeout) from None
    finally:
        # On every exit path (the limit, an interrupt, a normal exit that left
        # workers behind) nothing of the check may outlive the clone it runs in.
        _end_group(process)
        if reader is not None:
            # A process that left the group can still hold the pipe open.
            reader.join(timeout=_GRACE)


# Output that shows a focused command proved nothing: the code under test did
# not load, or no test ran. Each entry is (signature named in the refusal,
# pattern, pattern whose presence shows tests did run elsewhere in the output).
_NO_TEST_SIGNATURES = (
    ("Godot 'Parse Error'", re.compile(r"\bParse Error\b"), None),
    ("Godot 'Failed to load script'", re.compile(r"Failed to load script"), None),
    ("Python compile error", re.compile(r"^\s*(?:SyntaxError|IndentationError|TabError): ", re.M), None),
    ("pytest 'no tests ran'", re.compile(r"^=* ?no tests ran\b", re.M), None),
    ("unittest 'Ran 0 tests'", re.compile(r"^Ran 0 tests\b", re.M), None),
    # `go test ./...` prints [no test files] for every package without tests,
    # so it refuses only when no package reported a result.
    ("go 'no test files'", re.compile(r"\[no test files\]"), re.compile(r"^(?:ok|FAIL)\s", re.M)),
    ("go 'no tests to run'", re.compile(r"\bno tests to run\b"), None),
    # `cargo test <filter>` that matches nothing prints "running 0 tests" and
    # "test result: ok. 0 passed" and exits 0; doc-test and empty targets print
    # it beside targets that ran, so only a run where no target ran refuses.
    ("cargo 'running 0 tests'", re.compile(r"^running 0 tests?$", re.M),
     re.compile(r"^running [1-9]\d* tests?$", re.M)),
)


def _no_test_signature(output, records):
    """Name what shows that a focused run executed no test, or return None."""
    for record in records:
        if record["status"] == 5:
            return "pytest exit 5 (no tests collected)"
    if records and not any(r["when"] == "call" for record in records for r in record["reports"]):
        return "pytest ran zero tests"
    if records:
        # pytest ran a test, so its output is its own: a -v run prints test ids,
        # and this module's own ids name "Parse Error", which refused a pass.
        return None
    for name, pattern, ran in _NO_TEST_SIGNATURES:
        match = pattern.search(output)
        if match and not (ran and ran.search(output)):
            line = output[output.rfind("\n", 0, match.start()) + 1:].split("\n", 1)[0].strip()
            return f"{name}: {line[:200]}"
    return None


def _declared_limit(checkout):
    manifest = checkout / "pyproject.toml"
    if not manifest.exists():
        return None
    try:
        value = tomllib.loads(manifest.read_text()).get("tool", {}).get(
            "shantytown", {}).get("validation", {}).get("timeout")
    except (ValueError, AttributeError) as error:
        raise Refused(f"invalid repository validation configuration: {error}") from error
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise Refused("validation timeout must be a positive number of seconds")
    return value


# Let the wrapper finish its other checks while retaining pytest failures in a
# receipt. A non-pytest failure must never be excused by a shared test failure.
_PYTEST_PLUGIN = r'''
import json
import os
import sys
from pathlib import Path
import uuid

_reports = []
_selected = []

try:
    import pytest
except ImportError:  # the plugin is only ever loaded by pytest itself
    pytest = None

if pytest is not None:
    @pytest.hookimpl(hookwrapper=True)
    def pytest_cmdline_main(config):
        # Before xdist sizes the run: an explicit -n above the job's share is cut to it.
        cap = int(os.environ.get("ST_VALIDATION_MAX_WORKERS") or 0)
        if cap > 0 and hasattr(config.option, "maxprocesses"):
            current = config.option.maxprocesses
            config.option.maxprocesses = min(current, cap) if current else cap
            asked = getattr(config.option, "numprocesses", None)
            if isinstance(asked, int) and asked > cap:
                sys.stderr.write(f"st validation: -n {asked} capped to {cap} workers, "
                                 "the job's share of the host\n")
        yield

def pytest_collection_modifyitems(session, config, items):
    wanted = json.loads(os.environ.get("ST_VALIDATION_IDS", "null"))
    if wanted is not None:
        kept = [item for item in items if item.nodeid in wanted]
        config.hook.pytest_deselected(items=[item for item in items if item not in kept])
        items[:] = kept
    _selected.extend(item.nodeid for item in items)

def pytest_runtest_logreport(report):
    _reports.append({"id": report.nodeid, "when": report.when, "outcome": report.outcome})

def pytest_sessionfinish(session, exitstatus):
    receipt = {"status": int(exitstatus), "selected": _selected, "reports": _reports}
    Path(os.environ["ST_VALIDATION_RECEIPTS"], str(uuid.uuid4()) + ".json").write_text(json.dumps(receipt))
    if int(exitstatus) == 1 or (int(exitstatus) == 5 and os.environ.get("ST_VALIDATION_IDS") != "null"):
        session.exitstatus = 0
'''


def _test_share_env(temp, env):
    """Workers and pytest temp for one validation run, set after any preparation.

    `temp` is this run's own folder, removed when validate() ends. Inside a job
    the worker cap is the job's share (test_share.validation_workers) and also
    caps an explicit -n.
    """
    from . import test_share
    values = {test_share.TEMPROOT_ENV: str(temp)}
    workers = test_share.validation_workers(env)
    if workers:
        values[test_share.WORKERS_ENV] = str(workers)
        values["ST_VALIDATION_MAX_WORKERS"] = str(workers)
    return values


def _added_line(command, added):
    """The job's command as it was given, and each setting st added to its run."""
    shown = " ".join(command) if isinstance(command, (list, tuple)) else str(command)
    parts = [f"{key}={value}" for key, value in sorted(added.items())]
    if "ST_VALIDATION_MAX_WORKERS" in added:
        parts.append(f"an explicit pytest -n above {added['ST_VALIDATION_MAX_WORKERS']} "
                     "is cut to it (the job's share of the host)")
    return f"Check command as given: {shown}\nst added: " + "; ".join(parts)


@contextmanager
def _pytest_temp():
    """A temp folder for this validation's pytest runs, removed when it ends.

    Inside the job's pytest temp root when the job has one, so a run killed before
    its cleanup still goes with the job's teardown; never under the worktree,
    whose .git and pyproject.toml would sit above every test's tmp_path.
    """
    from . import test_share
    parent = os.environ.get(test_share.TEMPROOT_ENV)
    if not parent or not Path(parent).is_dir() or Path(parent).is_symlink():
        parent = None
    with tempfile.TemporaryDirectory(prefix="st-validation-", dir=parent) as directory:
        yield Path(directory)


def _run_checks(command, checkout, scratch, *, ids=None, timeout=DEFAULT_TIMEOUT, prepare=None,
                transcript=None, temp=None):
    env = dict(os.environ)
    if prepare is None:
        manifest = checkout / "pyproject.toml"
        if manifest.exists():
            try:
                prepare = tomllib.loads(manifest.read_text()).get("tool", {}).get(
                    "shantytown", {}).get("validation", {}).get("prepare")
            except (ValueError, AttributeError) as error:
                raise Refused(f"invalid repository validation configuration: {error}") from error
    if prepare is not None:
        if not isinstance(prepare, str) or not prepare.strip():
            raise Refused("validation prepare must be a nonempty shell command")
        environment = scratch / "environment.json"
        # A separate receipt prevents an early `exit 0` from skipping the checks.
        dump = "import json, os, pathlib, sys; pathlib.Path(sys.argv[1]).write_text(json.dumps(dict(os.environ)))"
        prepared = _run_bounded(
            ["sh", "-ec", prepare + '\nexec "$@"', "validation-prepare",
             sys.executable, "-c", dump, str(environment)],
            cwd=checkout, env=env, timeout=timeout, stage="preparation")
        if prepared:
            return prepared, set(), set(), False
        if not environment.is_file():
            raise Refused("validation UNKNOWN: preparation did not export its environment")
        env = json.loads(environment.read_text())
    receipts = scratch / "receipts"
    receipts.mkdir()
    plugin = scratch / "st_validation_receipt.py"
    plugin.write_text(_PYTEST_PLUGIN)
    env["PYTHONPATH"] = str(scratch) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTEST_PLUGINS"] = ",".join(filter(None, [env.get("PYTEST_PLUGINS"), "st_validation_receipt"]))
    env["ST_VALIDATION_RECEIPTS"] = str(receipts)
    env["ST_VALIDATION_IDS"] = json.dumps(ids)
    if temp is not None:
        added = _test_share_env(temp, env)
        env.update(added)
        # An `-n 8` that quietly ran 2 workers read as a slow suite, not as st's cap.
        print(_added_line(command, added), flush=True)
    returncode = _run_bounded(command, cwd=checkout, env=env, timeout=timeout,
                              stage="the check command", transcript=transcript)
    records = [json.loads(path.read_text()) for path in receipts.glob("*.json")]
    signature = _no_test_signature("".join(transcript), records) if transcript is not None else None
    if signature and returncode:
        # The run failed by its own status, and that status is what it returns;
        # the signature only says why.
        print(f"focused validation: {signature}", file=sys.stderr)
    elif signature:
        raise Refused(f"focused validation refused: {signature}; the focused command ran no "
                      "test, so it proves nothing about the change. Make the test load and run, "
                      "then re-test")
    failures = {r["id"] for record in records for r in record["reports"] if r["outcome"] == "failed"}
    # A filtered base session may select nothing; coverage is proved across all
    # sessions below. Collection/internal errors never establish a test outcome.
    allowed = (0, 1, 5) if ids is not None else (0, 1)
    proved = all(record["status"] in allowed and
                 (record["status"] != 1 or any(r["outcome"] == "failed" for r in record["reports"]))
                 for record in records)
    calls = {r["id"] for record in records for r in record["reports"] if r["when"] == "call"}
    return returncode, failures, calls, proved


def validate(workspace, command, *, base_ref=None, timeout=None, prepare=None, focused=False):
    """Validate the exact candidate in a disposable local clone, preserving failures.

    Provisioned hooks may be read-only and instruction blocks need not satisfy
    a repository's prose lint. Neither belongs to the candidate being checked.
    A clone retains tracked harness files from the candidate itself, so those
    files still receive the repository's ordinary checks.

    The limit per run is `timeout` when given, else the candidate's declared
    [tool.shantytown.validation] timeout, else DEFAULT_TIMEOUT.

    A `focused` run is also refused when its output shows that no test ran:
    zero pytest tests, or a parse, compile or load error (_NO_TEST_SIGNATURES).
    """
    workspace = Path(workspace).resolve()
    if not command:
        raise Refused("validation needs a command after --")
    require_clean_source(workspace)

    def git(*args):
        result = subprocess.run(["git", "-C", str(workspace), *args],
                                capture_output=True, text=True, check=True)
        return result.stdout.strip()

    head = git("rev-parse", "HEAD")
    scratch = workspace / ".work"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="validation-", dir=scratch) as directory, \
            _pytest_temp() as temp:
        checkout = Path(directory) / "source"
        subprocess.run(["git", "clone", "--quiet", "--shared", "--no-checkout",
                        str(workspace), str(checkout)], check=True)
        subprocess.run(["git", "-C", str(checkout), "checkout", "--quiet", "--detach", head],
                       check=True)
        if timeout is None:
            timeout = _declared_limit(checkout) or DEFAULT_TIMEOUT
        print(f"Validating committed source {head} (projected kit excluded, limit {timeout:g} s)",
              flush=True)
        candidate_scratch = Path(directory) / "candidate-receipts"
        candidate_scratch.mkdir()
        options = {"prepare": prepare} if prepare is not None else {}
        options["temp"] = temp
        code, failures, _, proved = _run_checks(command, checkout, candidate_scratch, timeout=timeout,
                                                transcript=[] if focused else None, **options)
        if code:
            return code
        if not proved:
            raise Refused("validation UNKNOWN: pytest session did not complete normally")
        dirty = subprocess.run(["git", "-C", str(checkout), "status", "--porcelain",
                                "--untracked-files=no"], capture_output=True, text=True,
                               check=True)
        if dirty.stdout:
            raise Refused("validation changed tracked source; apply the fix in your worktree and re-test")
        if failures:
            if base_ref is None:
                raise Refused("validation UNKNOWN: failing tests need --base-ref <PR/target branch>")
            base = git("merge-base", head, base_ref)
            base_checkout = Path(directory) / "base"
            subprocess.run(["git", "clone", "--quiet", "--shared", "--no-checkout",
                            str(workspace), str(base_checkout)], check=True)
            subprocess.run(["git", "-C", str(base_checkout), "checkout", "--quiet", "--detach", base], check=True)
            base_scratch = Path(directory) / "base-receipts"
            base_scratch.mkdir()
            print(f"Comparing exact failing test IDs on base {base}", flush=True)
            base_code, base_failures, calls, base_proved = _run_checks(
                command, base_checkout, base_scratch, ids=sorted(failures), timeout=timeout, **options)
            base_dirty = subprocess.run(
                ["git", "-C", str(base_checkout), "status", "--porcelain", "--untracked-files=no"],
                capture_output=True, text=True, check=True)
            if base_dirty.stdout:
                raise Refused("validation UNKNOWN: base checks changed tracked source")
            for nodeid in sorted(failures):
                classification = ("pre-existing on base" if nodeid in base_failures else
                                  "new failure" if nodeid in calls else "UNKNOWN on base")
                print(f"{classification}: {nodeid}", flush=True)
            if base_code or not base_proved or not failures <= (base_failures | calls):
                raise Refused("validation UNKNOWN: base comparison incomplete or failed to start")
            if failures - base_failures:
                raise Refused("validation found new failures")
            print("All failures pre-existing on base; publication eligible, CI stays the judge", flush=True)
    require_clean_source(workspace)
    if git("rev-parse", "HEAD") != head:
        raise Refused("candidate HEAD moved during validation; re-test")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-ref", help="PR base/target branch (compare at merge-base)")
    parser.add_argument("--prepare", help="shell command to prepare dependencies and export check environment")
    parser.add_argument("--timeout", type=float, default=None,
                        help="seconds per validation run (default: the repository's "
                             f"[tool.shantytown.validation] timeout, else {DEFAULT_TIMEOUT})")
    parser.add_argument('--focused', action='store_true',
                        help='publish a draft checkpoint immediately after passing focused checks')
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command
    if command[:1] == ["--"]:
        command.pop(0)
    try:
        status = validate(Path.cwd(), command, base_ref=args.base_ref,
                          timeout=args.timeout, prepare=args.prepare, focused=args.focused)
        if status == 0 and args.focused:
            head = subprocess.run(['git', 'rev-parse', 'HEAD'], capture_output=True,
                                  text=True, check=True).stdout.strip()
            return subprocess.run(['st', 'agent', 'spawn', '--publish', '--head', head],
                                  check=False).returncode
        return status
    except LimitReached as error:
        print(f"validation unproved: {error}", file=sys.stderr)
        return LIMIT_EXIT
    except (Refused, OSError, subprocess.SubprocessError) as error:
        print(f"validation unproved: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
