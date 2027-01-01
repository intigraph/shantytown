"""The hold list: a pattern that matches nothing guards nothing."""
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
LIST = REPO / ".github" / "hold-paths.txt"
PATTERNS = [line for line in LIST.read_text().splitlines() if line.strip() and not line.startswith("#")]

#: One entry per class the list exists for. A renamed file fails here, by name.
CLASSES = {
    "the list and its reader": [".github/hold-paths.txt", "shantytown/pr_hold.py",
                                "shantytown/pr_preflight.py"],
    "permissions and deny rules": ["shantytown/ephemeral.py", "shantytown/runtime.py",
                                   "shantytown/harness.py", "shantytown/provision.py",
                                   "shantytown/workspace_kit.py", "shantytown/read_only_job.py"],
    "spawn, dispatch, apply": ["shantytown/spawn_preflight.py", "shantytown/dispatch.py",
                               "shantytown/job_apply.py", "shantytown/job_apply_attended.py",
                               "shantytown/job_launch.py", "scripts/st-job-launcher"],
    "credentials": ["shantytown/credentials.py", "shantytown/crew_credentials.py",
                    "shantytown/quipu_auth.py", "shantytown/job_forgejo_auth.py"],
    "stop and admission gates": ["shantytown/stop_policy.py", "shantytown/stop_event.py",
                                 "shantytown/feed_check.py", "shantytown/host_admission.py",
                                 "shantytown/pr_auto_merge.py"],
    "guards": ["shantytown/guard.py", "shantytown/publication_text.py",
               "scripts/pre-push-scrub-guard.sh"],
    "graph reads of every pane": ["shantytown/seeds_plate.py", "shantytown/directive_rank.py",
                                  "shantytown/haul_snapshot.py", "shantytown/anchor.py",
                                  "shantytown/session_anchor.py", "shantytown/quipu.py"],
    "what the automatic update checks": [".github/workflows/ci.yml"],
}


def tracked(*args):
    done = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z", *args],
                          capture_output=True, text=True, check=True)
    return {name for name in done.stdout.split("\0") if name}


def matched(patterns, tmp_path):
    source = tmp_path / "patterns"
    source.write_text("\n".join(patterns) + "\n")
    return tracked("--cached", "--ignored", f"--exclude-from={source}")


def test_every_pattern_matches_a_file(tmp_path):
    assert PATTERNS
    assert [p for p in PATTERNS if not matched([p], tmp_path)] == []
    assert matched(["/shantytown/no_such_file.py"], tmp_path) == set()


@pytest.mark.parametrize("name", CLASSES)
def test_the_files_of_each_class_are_on_the_list(name, tmp_path):
    assert set(CLASSES[name]) - matched(PATTERNS, tmp_path) == set()


def test_ordinary_work_is_not_on_the_list(tmp_path):
    """The list is only worth having while most files are not on it."""
    held = matched(PATTERNS, tmp_path)
    assert not {"README.md", "CHANGELOG.md", "pyproject.toml", "docs/cli.md",
                "shantytown/cli.py", "shantytown/notify.py"} & held
    assert len(held) < len(tracked("shantytown")) / 4
