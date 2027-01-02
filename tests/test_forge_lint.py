"""The same offline scan runs over callers and test fixtures in CI."""
from pathlib import Path
import subprocess
import sys

import pytest


LINT = Path(__file__).resolve().parents[1] / "scripts" / "forge_lint.py"


def test_tracked_comparisons_fail(tmp_path):
    def lint():
        return subprocess.run([sys.executable, LINT], cwd=tmp_path, capture_output=True, text=True)

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    caller = tmp_path / "caller.py"
    caller.write_text('forge = "github"\n# provider names in comments and data are fine\n')
    subprocess.run(["git", "add", "caller.py"], cwd=tmp_path, check=True)
    assert lint().returncode == 0
    caller.write_text('if forge == ' + '"GitHub": pass\n'
                      '"forgejo"' + ' != forge\n'
                      'match name:\n    case ' + '"gitlab": pass\n')
    result = lint()
    assert result.returncode == 1
    assert [row.split(":")[:2] for row in result.stdout.splitlines()] == [
        ["caller.py", str(line)] for line in (1, 2, 4)]


@pytest.mark.parametrize("forge", ["github", "forgejo"])
@pytest.mark.parametrize("push", [True, False, None])
def test_writer_decision(monkeypatch, forge, push):
    from types import SimpleNamespace
    from shantytown import publication_providers as providers

    repo = "owner/name"
    req = SimpleNamespace(repo=repo, forge=forge)
    info = dict(full_name=repo, private=True, internal=False, visibility="private",
                permissions=dict(push=push))
    monkeypatch.setattr(providers, "_writer_target", lambda *args: info)
    reason, warning = providers.provider_for(forge).writer_permission(
        req, info, root=None, cfg=None, checkout="local")
    assert reason == ("target repository denies push permission" if push is False else "")
    assert warning == ({"forgejo": "publication writer push permission UNKNOWN"}.get(forge)
                       if push is None else None)


@pytest.mark.parametrize("forge", ["gitlab", "unconfigured", None, []])
def test_unknown_forge_never_borrows_a_client(forge):
    from shantytown import ephemeral, forge_lifecycle, publication_providers, publication_text

    with pytest.raises(publication_text.Refused, match="unsupported forge"):
        publication_providers.provider_for(forge)
    with pytest.raises(ephemeral.Refused, match="unknown job forge"):
        forge_lifecycle.api({"forge": forge}, pytest.fail)


def test_literal_membership_fails_but_iteration_and_registry_pass(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    caller = tmp_path / "caller.py"
    caller.write_text(
        'for forge in ("github", "forgejo"): pass\n'
        'names = [name for name in ["gitlab"]]\n'
        'if forge in providers.SUPPORTED: pass\n'
        'if forge in (None, providers.DEFAULT): pass\n'
        '# forge in ("github",)\n'
        'text = \'forge not in {"forgejo"}\'\n'
        'if rec.get("forge") in (None, "github"): pass\n'
        'if forge not in {\n    "Forgejo",\n}: pass\n'
        'if name in ["other", "gitlab"]: pass\n')
    subprocess.run(["git", "add", "caller.py"], cwd=tmp_path, check=True)
    result = subprocess.run([sys.executable, LINT], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 1
    assert [row.split(":")[:2] for row in result.stdout.splitlines()] == [
        ["caller.py", str(line)] for line in (7, 8, 11)]
