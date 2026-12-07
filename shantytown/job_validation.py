"""Run repository checks against committed source, without the projected job kit."""
from __future__ import annotations

from pathlib import Path
import argparse
import json
import os
import subprocess
import sys
import tempfile
import tomllib

from .pr_preflight import Refused, require_clean_source


# Let the wrapper finish its other checks while retaining pytest failures in a
# receipt. A non-pytest failure must never be excused by a shared test failure.
_PYTEST_PLUGIN = r'''
import json
import os
from pathlib import Path
import uuid

_reports = []
_selected = []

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


def _run_checks(command, checkout, scratch, *, ids=None, timeout=900, prepare=None):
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
        prepared = subprocess.run(
            ["sh", "-ec", prepare + '\nexec "$@"', "validation-prepare",
             sys.executable, "-c", dump, str(environment)],
            cwd=checkout, env=env, timeout=timeout)
        if prepared.returncode:
            return prepared.returncode, set(), set(), False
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
    result = subprocess.run(command, cwd=checkout, env=env, timeout=timeout)
    records = [json.loads(path.read_text()) for path in receipts.glob("*.json")]
    failures = {r["id"] for record in records for r in record["reports"] if r["outcome"] == "failed"}
    # A filtered base session may select nothing; coverage is proved across all
    # sessions below. Collection/internal errors never establish a test outcome.
    allowed = (0, 1, 5) if ids is not None else (0, 1)
    proved = all(record["status"] in allowed and
                 (record["status"] != 1 or any(r["outcome"] == "failed" for r in record["reports"]))
                 for record in records)
    calls = {r["id"] for record in records for r in record["reports"] if r["when"] == "call"}
    return result.returncode, failures, calls, proved


def validate(workspace, command, *, base_ref=None, timeout=900, prepare=None):
    """Validate the exact candidate in a disposable local clone, preserving failures.

    Provisioned hooks may be read-only and instruction blocks need not satisfy
    a repository's prose lint. Neither belongs to the candidate being checked.
    A clone retains tracked harness files from the candidate itself, so those
    files still receive the repository's ordinary checks.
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
    with tempfile.TemporaryDirectory(prefix="validation-", dir=scratch) as directory:
        checkout = Path(directory) / "source"
        subprocess.run(["git", "clone", "--quiet", "--shared", "--no-checkout",
                        str(workspace), str(checkout)], check=True)
        subprocess.run(["git", "-C", str(checkout), "checkout", "--quiet", "--detach", head],
                       check=True)
        print(f"Validating committed source {head} (projected kit excluded)", flush=True)
        candidate_scratch = Path(directory) / "candidate-receipts"
        candidate_scratch.mkdir()
        options = {"prepare": prepare} if prepare is not None else {}
        code, failures, _, proved = _run_checks(command, checkout, candidate_scratch, timeout=timeout, **options)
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
    parser.add_argument("--timeout", type=float, default=900, help="seconds per validation run")
    parser.add_argument('--focused', action='store_true',
                        help='publish a draft checkpoint immediately after passing focused checks')
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command
    if command[:1] == ["--"]:
        command.pop(0)
    try:
        status = validate(Path.cwd(), command, base_ref=args.base_ref,
                          timeout=args.timeout, prepare=args.prepare)
        if status == 0 and args.focused:
            head = subprocess.run(['git', 'rev-parse', 'HEAD'], capture_output=True,
                                  text=True, check=True).stdout.strip()
            return subprocess.run(['st', 'agent', 'spawn', '--publish', '--head', head],
                                  check=False).returncode
        return status
    except (Refused, OSError, subprocess.SubprocessError) as error:
        print(f"validation unproved: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
