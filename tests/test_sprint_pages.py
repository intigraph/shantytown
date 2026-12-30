"""Exercise the portable input without provisioning a runtime."""
import json
import re
import shutil
from pathlib import Path
from urllib.parse import unquote, urlsplit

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


def test_staged_sprint_pages_links_and_mobile_layout(tmp_path):
    # A receiver has the skill alone, without the repository's docs tree.
    staged = shutil.copytree(SKILL, tmp_path / SKILL.name)
    for source in staged.rglob("*"):
        if not source.is_file():
            continue
        source.chmod(0o644)
        if source.suffix == ".md":
            links = re.findall(r"\]\(([^)]+)\)", source.read_text())
        elif source.suffix == ".html":
            html = source.read_text()
            assert 'content="width=device-width, initial-scale=1"' in html
            assert "overflow-wrap: anywhere" in html
            assert "max-width: 100%" in html
            links = re.findall(r"""(?:href|src)\s*=\s*["']([^"']+)["']""", html)
        else:
            continue
        assert links, source
        for link in links:
            url = urlsplit(link)
            if url.scheme:
                assert link.startswith("https://github.com/intigraph/shantytown/blob/main/docs/")
                assert (ROOT / link.split("/blob/main/")[1]).is_file()
                continue
            assert not url.netloc and not url.path.startswith("/")
            target = (source.parent / unquote(url.path)).resolve()
            assert target.is_relative_to(staged) and target.is_file(), (source, link)

    assets = staged / "assets"
    assert 'href="index.html"' in (assets / "page.html").read_text()
    assert 'href="page.html"' in (assets / "index.html").read_text()
