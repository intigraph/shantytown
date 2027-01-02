"""Execute the publication and identity gates without a release API writer."""
import copy
import os
from pathlib import Path
import subprocess
import shlex
import sys
import tomllib

import pytest
import yaml


WORKFLOW = Path(__file__).parents[1] / ".github/workflows/release.yml"


def test_release_job_timeouts():
    # 40 is reserve, not a budget to spend: the suite in one process grew until it
    # used all of it and a finished release stayed a draft. Raising the limit again
    # only moves that day; see release_test_problems.
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    assert {name: job["timeout-minutes"] for name, job in jobs.items()} == {
        "release-please": 25,
        "release": 40,
        "pypi-backfill": 25,
        "pypi-not-registered": 25,
        "pypi": 25,
        "notify-tap": 5,
    }


CI = WORKFLOW.with_name("ci.yml")
PYPROJECT = WORKFLOW.parents[2] / "pyproject.toml"
# Spelled out, not only compared with ci.yml: a path, -k, -m, --ignore or --deselect
# added to both files alike would leave them equal and still leave tests out.
FULL_SUITE = "python -m pytest -q -n auto --dist loadfile"


def test_step(workflow, job):
    """The job's one step named Test, and its position."""
    steps = workflow["jobs"][job]["steps"]
    (index,) = [i for i, step in enumerate(steps) if step.get("name") == "Test"]
    return index, steps[index]


test_step.__test__ = False  # A helper; pytest would collect it by its name.


def release_test_problems(release, ci, pyproject):
    """Every way the release gate no longer runs the whole suite as CI runs it."""
    problems = []
    index, gate = test_step(release, "release")
    _, reference = test_step(ci, "test")
    if gate.get("run") != reference.get("run"):
        problems.append("the release and CI test commands differ")
    for name, workflow, job, step in (("release", release, "release", gate),
                                      ("ci", ci, "test", reference)):
        if step.get("run") != FULL_SUITE:
            problems.append(f"{name}: not the full-suite command")
        # A condition, a tolerated failure, another folder or an environment such as
        # PYTEST_ADDOPTS changes what the same command proves.
        if set(step) != {"name", "run"}:
            problems.append(f"{name}: the test step carries extra keys")
        for scope in (workflow, workflow["jobs"][job]):
            if any(key.startswith("PYTEST") for key in scope.get("env") or {}):
                problems.append(f"{name}: a pytest setting in the environment")
            if "defaults" in scope or "continue-on-error" in scope:
                problems.append(f"{name}: defaults or a tolerated failure around the test step")

    steps = release["jobs"]["release"]["steps"]
    publish = [i for i, step in enumerate(steps) if step.get("name") == "Publish the release"]
    if len(publish) != 1 or publish[0] < index:
        problems.append("publication does not wait for the tests")
    elif "if" in steps[publish[0]]:
        problems.append("publication has its own condition and can follow a red suite")

    # `-n auto` needs pytest-xdist, which only the test extra brings.
    installs = "\n".join(step.get("run", "") for step in steps[:index])
    if '".[test]"' not in installs:
        problems.append("the release job does not install the test extra")
    if not any(name.startswith("pytest-xdist")
               for name in pyproject["project"]["optional-dependencies"]["test"]):
        problems.append("the test extra has no pytest-xdist")
    python = [step["with"]["python-version"] for step in steps[:index]
              if step.get("uses", "").startswith("actions/setup-python@")]
    matrix = ci["jobs"]["test"]["strategy"]["matrix"]["python-version"]
    if len(python) != 1 or python[0] not in matrix:
        problems.append("the release Python version is not one CI tests")

    options = pyproject["tool"]["pytest"]["ini_options"]
    if options.get("testpaths") != ["tests"] or "addopts" in options:
        problems.append("the pytest configuration narrows the suite")
    return problems


def release_test_inputs():
    return (yaml.safe_load(WORKFLOW.read_text()), yaml.safe_load(CI.read_text()),
            tomllib.loads(PYPROJECT.read_text()))


def test_release_runs_the_whole_suite_as_ci_does():
    assert release_test_problems(*release_test_inputs()) == []


def _run(release, ci, command):
    test_step(release, "release")[1]["run"] = command
    if ci:
        test_step(ci, "test")[1]["run"] = command


@pytest.mark.parametrize("change,problem", [
    (lambda r, c, p: _run(r, None, "python -m pytest -q"), "commands differ"),
    (lambda r, c, p: _run(r, None, FULL_SUITE + " -k 'not slow'"), "commands differ"),
    (lambda r, c, p: test_step(c, "test")[1].update(run=FULL_SUITE + " --maxfail 1"),
     "commands differ"),
    # Both files changed alike: equal, and still not the whole suite.
    (lambda r, c, p: _run(r, c, FULL_SUITE + " --ignore tests/test_spawn.py"),
     "release: not the full-suite command"),
    (lambda r, c, p: _run(r, c, FULL_SUITE + " tests/test_cli.py"),
     "release: not the full-suite command"),
    (lambda r, c, p: _run(r, c, FULL_SUITE + " || true"), "release: not the full-suite command"),
    (lambda r, c, p: test_step(r, "release")[1].update(env={"PYTEST_ADDOPTS": "-k cli"}),
     "release: the test step carries extra keys"),
    (lambda r, c, p: test_step(r, "release")[1].update({"continue-on-error": True}),
     "release: the test step carries extra keys"),
    (lambda r, c, p: test_step(r, "release")[1].update({"if": "false"}),
     "release: the test step carries extra keys"),
    (lambda r, c, p: r["jobs"]["release"]["env"].update(PYTEST_ADDOPTS="-k cli"),
     "release: a pytest setting"),
    (lambda r, c, p: r.update(env={"PYTEST_ADDOPTS": "-k cli"}), "release: a pytest setting"),
    (lambda r, c, p: r["jobs"]["release"].update(
        defaults={"run": {"working-directory": "tests"}}), "release: defaults"),
    (lambda r, c, p: r["jobs"]["release"]["steps"].append(
        r["jobs"]["release"]["steps"].pop(test_step(r, "release")[0])),
     "publication does not wait"),
    (lambda r, c, p: r["jobs"]["release"]["steps"][-1].update({"if": "always()"}),
     "publication has its own condition"),
    (lambda r, c, p: [step.update(run="python -m pip install -e . pytest")
                      for step in r["jobs"]["release"]["steps"] if step.get("name") == "Install"],
     "does not install the test extra"),
    (lambda r, c, p: p["project"]["optional-dependencies"].update(test=["pytest"]),
     "no pytest-xdist"),
    (lambda r, c, p: c["jobs"]["test"]["strategy"]["matrix"].update({"python-version": ["3.14"]}),
     "Python version"),
    (lambda r, c, p: p["tool"]["pytest"]["ini_options"].update(testpaths=["tests/unit"]),
     "narrows the suite"),
    (lambda r, c, p: p["tool"]["pytest"]["ini_options"].update(addopts="-m 'not slow'"),
     "narrows the suite"),
])
def test_release_test_drift_is_reported(change, problem):
    inputs = copy.deepcopy(release_test_inputs())
    change(*inputs)
    assert any(problem in found for found in release_test_problems(*inputs))


def step_script(name):
    """Read a literal shell block without adding a YAML runtime dependency."""
    lines = WORKFLOW.read_text().splitlines()
    start = lines.index(f"      - name: {name}")
    run = next(i for i in range(start + 1, len(lines)) if lines[i] == "        run: |")
    block = []
    for line in lines[run + 1:]:
        if line and not line.startswith("          "):
            break
        block.append(line[10:] if line else "")
    return "\n".join(block) + "\n"


@pytest.mark.parametrize("draft,expected", [("true", 0), ("false", 1), ("UNKNOWN", 1)])
def test_automated_publication_requires_confirmed_draft(tmp_path, draft, expected):
    fixture = tmp_path / "bin"
    fixture.mkdir()
    gh = fixture / "gh"
    gh.write_text('#!/bin/bash\nprintf "%s\\n" "$*" >> "$CALL_LOG"\n'
                  'if [[ "$1 $2" == "release view" ]]; then\n'
                  ' [[ "$DRAFT" == UNKNOWN ]] && exit 1\n'
                  ' echo "$DRAFT"\nfi\n')
    gh.chmod(0o755)
    env = dict(os.environ, PATH=f"{fixture}:{os.environ['PATH']}",
               CALL_LOG=str(tmp_path / "calls"), DRAFT=draft,
               GITHUB_REF="refs/heads/main", RELEASE_TAG="v0.4.1",
               GITHUB_REPOSITORY="example/project")
    result = subprocess.run(["bash", "-euo", "pipefail", "-c",
                             step_script("Publish the release")], cwd=tmp_path,
                            env=env, capture_output=True, text=True)
    assert result.returncode == expected
    calls = (tmp_path / "calls").read_text().splitlines()
    assert calls[0].startswith("release view v0.4.1 ")
    if draft == "true":
        assert calls[1].startswith("release upload v0.4.1 ")
        assert calls[2].endswith("--draft=false")
    else:
        assert len(calls) == 1


@pytest.mark.parametrize("tag,sha,ok", [("v0.4.1", "HEAD", True),
                                        ("v0.4.2", "HEAD", False),
                                        ("v0.4.1", "wrong-sha", False)])
@pytest.mark.parametrize("automated", [False, True])
def test_tag_and_trigger_identity_gate(tmp_path, tag, sha, ok, automated):
    fixture = tmp_path / "bin"
    fixture.mkdir()
    # Keep the selected interpreter's stdlib binding; copying its binary alone
    # can make a standalone Python installation unable to import encodings.
    python = fixture / "python"
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o755)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "0.4.1"\n')
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=Fixture",
                    "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture"], check=True)
    head = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    env = dict(os.environ, PATH=f"{fixture}:{os.environ['PATH']}", RELEASE_TAG=tag,
               GITHUB_REF=f"refs/tags/{tag}", GITHUB_SHA=head if sha == "HEAD" else sha,
               RELEASE_SHA=head)

    def accepts():
        result = subprocess.run(["bash", "-euo", "pipefail", "-c",
                                 step_script("Tag matches the declared version")],
                                cwd=tmp_path, env=env, capture_output=True)
        return result.returncode == 0

    if automated:
        env.update(GITHUB_REF="refs/heads/main", RELEASE_SHA=env["GITHUB_SHA"], GITHUB_SHA=head)
    assert accepts() == ok
    if ok:
        # Keep the checkout on the tag while simulating a subsequent main push.
        later = subprocess.check_output(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
             "commit-tree", "HEAD^{tree}", "-p", head, "-m", "later push"],
            cwd=tmp_path, text=True).strip()
        env["GITHUB_SHA"] = later
        assert accepts() == automated
        if automated:
            env["RELEASE_SHA"] = ""
            assert not accepts()
            env.update(RELEASE_SHA=head, GITHUB_SHA="missing")
            assert not accepts()


def test_release_commit_is_forwarded_to_tag_check():
    import yaml

    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    assert jobs["release-please"]["outputs"]["release_sha"] == "${{ steps.release.outputs.sha }}"
    gate = next(step for step in jobs["release"]["steps"]
                if step.get("name") == "Tag matches the declared version")
    assert gate["env"]["RELEASE_SHA"] == "${{ needs.release-please.outputs.release_sha }}"


def job_block(name):
    """One top-level job's literal lines, ending at the next job key."""
    lines = WORKFLOW.read_text().splitlines()
    start = lines.index(f"  {name}:")
    block = []
    for line in lines[start + 1:]:
        if line.startswith("  ") and not line.startswith("   ") and line.rstrip().endswith(":"):
            break
        block.append(line)
    return "\n".join(block)


def test_pypi_upload_waits_for_the_registered_publisher():
    upload, notice = job_block("pypi"), job_block("pypi-not-registered")
    assert "vars.PYPI_PUBLISHER_REGISTERED == 'true'" in upload
    assert "vars.PYPI_PUBLISHER_REGISTERED != 'true'" in notice
    # Both arms keep the same release/backfill success gate, so exactly one runs.
    gate = "(needs.release.result == 'success' || needs.pypi-backfill.result == 'success')"
    assert gate in upload and gate in notice
    # Only the upload job may mint an OIDC token; the notice job has no permissions.
    assert WORKFLOW.read_text().count("id-token: write") == 1 and "id-token: write" in upload
    assert "permissions: {}" in notice and "environment:" not in notice


def test_unregistered_publisher_skip_is_a_visible_notice():
    result = subprocess.run(["bash", "-c", step_script("Skip PyPI until the Trusted Publisher is registered")],
                            capture_output=True, text=True, check=True)
    assert result.stdout.startswith("::notice title=PyPI upload skipped::")


@pytest.mark.parametrize("state,queued", [("true", True), ("false", False),
                                         ("absent", False), ("error", False)])
def test_release_queue_guard(tmp_path, state, queued):
    fixture = tmp_path / "bin"
    fixture.mkdir()
    gh = fixture / "gh"
    gh.write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$CALL_LOG"\n'
                  '[[ "$QUEUE_STATE" == error ]] && exit 1\n'
                  '[[ "$QUEUE_STATE" == absent ]] && { echo false; exit 0; }\n'
                  'echo "$QUEUE_STATE"\n')
    gh.chmod(0o755)
    output = tmp_path / "output"
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", step_script("Check release PR merge queue")],
        env=dict(os.environ, PATH=f"{fixture}:{os.environ['PATH']}",
                 CALL_LOG=str(tmp_path / "calls"), QUEUE_STATE=state,
                 GITHUB_OUTPUT=str(output), GITHUB_REPOSITORY="example/project"),
        capture_output=True, text=True,
    )
    assert result.returncode == 0
    assert output.read_text() == f"queued={str(queued).lower()}\n"
    assert ("::notice" in result.stdout) == queued
    assert ("::warning" in result.stdout) == (state == "error")
    calls = (tmp_path / "calls").read_text()
    assert calls.startswith("api\ngraphql\n")
    assert "owner=example\n" in calls and "name=project\n" in calls
    assert 'headRefName: "release-please--branches--main--components--shantytown"' in calls
    assert 'baseRefName: "main"' in calls and "states: OPEN" in calls
    assert "isInMergeQueue" in calls


def test_release_action_skips_only_confirmed_queued_pr():
    block = job_block("release-please")
    assert "if: steps.release_queue.outputs.queued != 'true'" in block
    assert block.index("id: release_queue") < block.index("id: release\n")
    assert "releases_created: ${{ steps.release.outputs.releases_created }}" in block


def test_pendant_verification_waits_for_completion_event_not_release():
    import yaml

    release = yaml.safe_load(WORKFLOW.read_text())
    assert "repository-pendant" not in release["jobs"]
    workflow = yaml.safe_load(WORKFLOW.with_name("repository-pendant.yml").read_text())
    # PyYAML's YAML1.1 boolean key for `on` is used by the other workflow tests too.
    assert workflow[True] == {"repository_dispatch": {"types": ["repository-pendant-published"]}}
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["verify"]
    assert job["timeout-minutes"] == 5
    checkout, verify = job["steps"]
    assert "ref" not in checkout["with"]  # Never execute an event-supplied ref.
    assert checkout["with"]["fetch-depth"] == 0
    assert checkout["with"]["persist-credentials"] is False
    assert verify["run"] == 'python3 scripts/verify-repository-share.py --published-event "$GITHUB_EVENT_PATH"'
    assert "${{" not in verify["run"]  # Payload is JSON data, never shell source.
