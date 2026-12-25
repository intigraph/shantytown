"""Environment and repository-variable names carrying the deployment's prefix.

Each one left in shipped source must be listed here with the reason it stays;
the general denylist lint lives elsewhere. This test only pins the prefix the
review found still in use.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KEPT = {
    # Read only to tell a host still setting the old name to use the new one.
    "AEGIS_PREPUSH_LINT_TIMEOUT": "legacy name, honoured with a rename notice",
    # Set beside the new name on the refresh lease: deployed refreshers read
    # only this one, and without it re-entered refresh and exited 0 unchanged.
    "AEGIS_NATIVE_SOURCE_REFRESH_FD": "kept compatibility name, set with the new one",
    # Workflow fallback, so a value already held under the old variable name
    # (repository or organization level) keeps the gate path.
    "AEGIS_SERVICE_ADMISSION_GATE": "kept compatibility variable, read after the new one",
}


def _names():
    found = {}
    for top in ("shantytown", "scripts", ".github", "docs"):
        for path in (ROOT / top).rglob("*"):
            if path.suffix not in {".py", ".sh", ".yml", ".yaml", ".md", ".toml"}:
                continue
            for name in re.findall(r"\bAEGIS_[A-Z0-9_]+", path.read_text(errors="replace")):
                found.setdefault(name, set()).add(str(path.relative_to(ROOT)))
    return found


def test_every_prefixed_name_in_shipped_source_is_listed_as_kept():
    unlisted = {n: sorted(p) for n, p in _names().items() if n not in KEPT}
    assert unlisted == {}



def test_admission_workflow_reads_the_new_variable_then_the_kept_one():
    text = (ROOT / ".github/workflows/service-admission.yml").read_text()
    assert ("ADMISSION_GATE: ${{ vars.SERVICE_ADMISSION_GATE || vars.AEGIS_SERVICE_ADMISSION_GATE }}"
            in text)


def test_kept_names_are_documented_as_kept():
    text = (ROOT / "docs/configuration.md").read_text()
    for name in ("AEGIS_NATIVE_SOURCE_REFRESH_FD", "AEGIS_SERVICE_ADMISSION_GATE"):
        assert name in text
