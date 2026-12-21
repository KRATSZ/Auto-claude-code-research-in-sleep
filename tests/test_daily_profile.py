"""Check both real installers and the routes needed by a daily research task."""
import os
from pathlib import Path
import subprocess

import pytest


REPO = Path(__file__).resolve().parents[1]
CORE = {"research-lit", "data-probe", "eval-contract", "experiment-bridge",
        "run-experiment", "monitor-experiment", "research-review", "render-html"}
pytestmark = pytest.mark.skipif(os.name != "posix", reason="Bash symlink installers")


@pytest.fixture(params=["codex", "claude"])
def project(request, tmp_path):
    host = request.param
    root = tmp_path / "research project"
    root.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    codex = host == "codex"
    skills = root / (".agents" if codex else ".claude") / "skills"
    manifest = root / ".aris" / ("installed-skills-codex.txt" if codex else "installed-skills.txt")
    guide = root / ("AGENTS.md" if codex else "CLAUDE.md")
    pack = REPO / ("skills/skills-codex" if codex else "skills")

    def install(*options, ok=True):
        result = subprocess.run(
            ["bash", str(REPO / "tools/install_aris.sh"), str(root), "--platform", host,
             "--quiet", "--aris-repo", str(REPO), *options],
            cwd=tmp_path, env=dict(os.environ, HOME=str(home)),
            capture_output=True, text=True, timeout=60,
        )
        assert (result.returncode == 0) == ok, (result.stderr, result.stdout)
        return result

    return install, skills, manifest, guide, pack


def managed(path):
    return {line.split("\t")[1] for line in path.read_text().splitlines() if line.startswith("skill\t")}


def test_daily_keeps_full_sources_for_on_demand_routes(project):
    install, skills, manifest, guide, pack = project
    install("--daily", "--dry-run")
    assert not manifest.exists() and not guide.exists()
    install("--daily")
    assert managed(manifest) == CORE
    assert {p.parent.name for p in skills.glob("*/SKILL.md")} == CORE
    assert (skills / "shared-references").resolve() == pack / "shared-references"
    for name in CORE:
        assert (skills / name).resolve() == pack / name
    guide_text = guide.read_text()
    assert str(pack / "<skill-name>" / "SKILL.md") in guide_text
    deps = set()
    for line in (REPO / "tools/skill-groups.tsv").read_text().splitlines():
        fields = line.split("\t")
        if fields[0] == "skill" and fields[1] in CORE and fields[3] != "-":
            deps.update(fields[3].split(","))
    for name in deps | {"research-pipeline", "tree-search", "kill-argument", "dream-consolidate",
                        "result-to-claim", "research-wiki", "auto-review-loop", "experiment-audit"}:
        assert (pack / name / "SKILL.md").is_file()
    assert "## Stalled search" in (pack / "tree-search/SKILL.md").read_text()
    assert "## Confirm a record" in (skills / "eval-contract/SKILL.md").read_text()
    install("--reconcile")
    assert managed(manifest) == CORE and guide.read_text().count("Daily mode.") == 1


def test_daily_reconcile_and_restore_exact_selection(project):
    install, skills, manifest, guide, pack = project
    guide.write_text("Local decisions\n")
    install("--skills", "idea-creator,research-review,research-wiki")
    before = managed(manifest)
    private = skills / "local-skill"
    private.mkdir()
    (private / "SKILL.md").write_text("private")
    install("--daily")
    install("--reconcile")
    assert managed(manifest) == CORE
    install("--restore-skills")
    assert managed(manifest) == before
    assert (private / "SKILL.md").read_text() == "private"
    assert "Daily mode." not in guide.read_text() and "Local decisions" in guide.read_text()
    install("--restore-skills", ok=False)
    assert managed(manifest) == before


def test_daily_rejects_conflicts_and_preserves_local_files(project):
    install, skills, manifest, guide, pack = project
    install("--daily", "--skills", "tree-search", ok=False)
    assert not manifest.exists()
    private = skills / "research-lit"
    private.mkdir(parents=True, exist_ok=True)
    (private / "SKILL.md").write_text("user owned")
    install("--daily", ok=False)
    assert (private / "SKILL.md").read_text() == "user owned" and not manifest.exists()
