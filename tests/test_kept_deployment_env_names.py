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

