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


def test_weekly_plan_accounts_for_idle_epics_and_lane_limits():
    skill = " ".join((SKILL / "SKILL.md").read_text().split())
    assert "Every seven days, prepare the next plan before the current sprint ends" in skill
    assert "Reject a current jobs list as a plan" in skill
    assert "authoritative roadmap" in skill and "all open epics" in skill
    assert "[worked example](planning.md)" in skill
    example = (SKILL / "planning.md").read_text()
    rejected, draft = example.split("## Review draft")
    assert "Current jobs:" in rejected and "Keyboard" not in rejected
    rows = [line.strip("|").split("|") for line in draft.splitlines()
            if line.startswith("| ")][2:]
    totals = {"Data": 0, "Web": 0}
    decisions = {}
    for row in rows:
        rank, epic, priority, lane, owner, dates, needs, counts, decision, days = (
            cell.strip() for cell in row
        )
        assert all((rank, priority, owner, dates, needs))
        done, total = map(int, counts.split("/"))
        assert 0 <= done <= total
        totals[lane] += int(days)
        decisions[epic] = decision
        assert f"{epic} exits" in draft
    assert len(rows) == 3
    assert decisions == {
        "Export": "Commit proof",
        "Keyboard": "Stretch delivery and proof",
        "Search": "Omit on hold",
    }
    assert totals == {"Data": 2, "Web": 3}


def test_private_plan_fits_startup_snapshot(monkeypatch):
    from shantytown import job_context

    skill = " ".join((SKILL / "SKILL.md").read_text().split())
    assert "four-node cap" in skill and "at most three additional nodes" in skill
    assert "do not launch" in skill and "stable item ID ascending" in skill
    example = (SKILL / "planning.md").read_text()
    public, private = example.split("## Private review exercise")
    assert "both score +1 and proof-a wins by ID" in private
    assert "Mark the packet UNKNOWN" in private
    packet, = re.findall(r"```text\n(.*?)```", private, re.S)
    item, *flags = packet.splitlines()
    assert item == "--item proof-a"
    nodes = re.findall(r"^--quipu-node (https://example\.invalid/\S+)$", packet, re.M)
    assert len(flags) == len(set(nodes)) == job_context.MAX_NODES - 1
    assert nodes == re.findall(r"^- `([^`]+)`", private, re.M)
    for page in [public, *(p.read_text() for p in (SKILL / "assets").glob("*.html"))]:
        assert "--quipu-node" not in page and "example.invalid" not in page

    onto = "https://example.invalid/work/"
    monkeypatch.setenv("SHANTY_ONTO_NS", onto)
    monkeypatch.setenv("QUIPU_SERVER", "https://example.invalid")

    def ask(server, name, params, task, timeout):
        return {"rows": [], "truncated": False}

    snapshot = job_context.collect(None, "proof-a", nodes, ask=ask)
    assert [n["iri"] for n in snapshot["nodes"]] == [onto + "proof-a", *nodes]
    overflow = job_context.collect(None, "proof-a", [*nodes, onto + "extra"], ask=ask)
    assert overflow["state"] == "UNKNOWN" and not overflow["nodes"]
