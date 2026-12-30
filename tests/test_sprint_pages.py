"""Exercise the portable input without provisioning a runtime."""
import json
from pathlib import Path

import pytest
import yaml

from shantytown import tooling, weekly_retro


ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "sprint-pages"


def test_sprint_pages_portable_source(tmp_path, monkeypatch):
    manifest = json.dumps({
        "version": 1,
        "skills": json.loads((SKILL / "skills.json").read_text()),
        "instructions": "Offline example",
        "mcpServers": {},
    })
    monkeypatch.delenv("SHANTY_SKILL_SOURCE_ROOT", raising=False)
    with pytest.raises(tooling.ToolingError, match="root is not configured"):
        tooling.parse(manifest, "urn:example:tools", root=tmp_path)

    monkeypatch.setenv("SHANTY_SKILL_SOURCE_ROOT", str(ROOT))
    parsed = tooling.parse(manifest, "urn:example:tools", root=tmp_path)
    directory = Path(parsed.skills["sprint-pages"])
    assert directory == SKILL
    _, header, body = (directory / "SKILL.md").read_text().split("---", 2)
    assert yaml.safe_load(header)["name"] == directory.name
    assert (directory / "assets/page.html").is_file()
    # A sample that the weekly reader ignores would silently stall delivery.
    note, = (part for part in body.split("`") if part.startswith("Report URL:"))
    assert weekly_retro._report_url(note) == "https://example.org/2030-04-12-retro-search.html"
