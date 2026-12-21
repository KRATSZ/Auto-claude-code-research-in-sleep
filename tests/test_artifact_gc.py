"""tools/artifact_gc.py: cap, age, cited-evidence protection, dry run."""
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import artifact_gc as gc  # noqa: E402

TOOL = Path(__file__).resolve().parents[1] / "tools" / "artifact_gc.py"


def _blob(path: Path, size: int, age_days: float):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    t = time.time() - age_days * 86400
    os.utime(path, (t, t))


def test_old_items_deleted_new_kept(tmp_path):
    _blob(tmp_path / ".aris/cache/old.bin", 10, 30)
    _blob(tmp_path / ".aris/cache/new.bin", 10, 1)
    p = gc.plan(tmp_path)
    assert [d["path"] for d in p["delete"]] == [".aris/cache/old.bin"]


def test_cap_deletes_oldest_first(tmp_path):
    for i, age in enumerate((3, 2, 1)):
        _blob(tmp_path / f".aris/traces/t{i}.log", 1024 ** 2, age)
    p = gc.plan(tmp_path, cap_gb=1.5 / 1024)  # 1.5 MB cap, 3 MB present
    assert [d["path"] for d in p["delete"]] == [".aris/traces/t0.log", ".aris/traces/t1.log"]


def test_cited_evidence_is_never_deleted(tmp_path):
    _blob(tmp_path / ".aris/cache/receipt-run7", 10, 99)
    (tmp_path / "research-wiki/trials").mkdir(parents=True)
    (tmp_path / "research-wiki/trials/t1.md").write_text("artifact: .aris/cache/receipt-run7")
    p = gc.plan(tmp_path, cap_gb=0)
    assert p["delete"] == [] and p["kept_cited"] == [".aris/cache/receipt-run7"]


def test_untargeted_dirs_untouched(tmp_path):
    _blob(tmp_path / ".aris/runs/r1.json", 10, 99)
    _blob(tmp_path / "experiments/x.bin", 10, 99)
    assert gc.plan(tmp_path, cap_gb=0)["delete"] == []


def test_cli_dry_run_then_apply(tmp_path):
    f = tmp_path / ".aris/cache/old"
    _blob(f, 10, 30)
    out = subprocess.run([sys.executable, str(TOOL), str(tmp_path)],
                         capture_output=True, text=True, check=True).stdout
    assert "would delete" in out and f.exists()
    subprocess.run([sys.executable, str(TOOL), str(tmp_path), "--apply"], check=True,
                   capture_output=True)
    assert not f.exists()


def test_cli_rejects_escaping_target(tmp_path):
    r = subprocess.run([sys.executable, str(TOOL), str(tmp_path), "--target", "../x"],
                       capture_output=True, text=True)
    assert r.returncode == 1


def test_cleanup_cannot_target_original_data(tmp_path):
    for name in ("research-wiki", "src", ".aris", ".aris/archives"):
        path = tmp_path / name / "original"
        _blob(path, 10, 60)
        result = subprocess.run([sys.executable, str(TOOL), str(tmp_path),
                                 "--target", name, "--apply"], capture_output=True)
        assert result.returncode == 1 and path.read_bytes() == b"x" * 10


def test_referenced_cache_survives_handoff_and_topic_references(tmp_path):
    paths = [".aris/autoresearch_state.json", ".aris/archives/previous.json",
             ".aris/traces/task/review.json", "MANIFEST.md", "experiments/x/progress.md",
             "idea-stage/y/RESEARCH_BRIEF.md", "experiments/x/research-wiki/trials/a.json",
             "experiments/x/research-wiki/overview.md", "idea-stage/y/research-wiki/claims/result.md",
             "experiments/topic/notes.md", "refine-logs/dataset/audit.md", "experiments/topic/results.html"]
    for index, path in enumerate(paths):
        child = f".aris/cache/source-{index}"
        _blob(tmp_path / child / "data", 8, 99)
        ref = tmp_path / path
        ref.parent.mkdir(parents=True, exist_ok=True)
        ref.write_text(f'"{child}/data"')
    for child in (".git/HEAD", "confirmation.json", ".aris-confirmations/lock"):
        _blob(tmp_path / ".aris/cache" / child.split("/")[0] / child, 1, 99)
    result = gc.plan(tmp_path, targets=(".aris/cache",), cap_gb=0)
    assert len(result["kept_cited"]) == len(paths) + 3
    assert not result["delete"]


def test_cleanup_refuses_symlinked_cache_parent(tmp_path):
    import pytest
    if os.name != "posix":
        pytest.skip("symlink privileges")
    _blob(tmp_path / "other/cache/old", 10, 30)
    (tmp_path / ".aris").symlink_to(tmp_path / "other", target_is_directory=True)
    command = [sys.executable, str(TOOL), str(tmp_path), "--apply", "--target"]
    for target in (".aris/cache", "."):
        assert subprocess.run([*command, target], capture_output=True).returncode == 1
    assert (tmp_path / "other/cache/old").exists()


def test_linked_topic_wiki_keeps_cited_artifacts(tmp_path):
    import pytest
    if os.name != "posix":
        pytest.skip("symlink privileges")
    _blob(tmp_path / ".aris/cache/result-7", 10, 60)
    wiki = tmp_path / "wiki-content"
    wiki.mkdir()
    (wiki / "trial.md").write_text(".aris/cache/result-7")
    (tmp_path / "research-wiki").symlink_to(wiki, target_is_directory=True)
    assert not gc.plan(tmp_path, cap_gb=0)["delete"]
