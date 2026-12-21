"""Check the everyday page and the original source ledger separately."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "research_handoff.py"
PAGE = dict(goal="复现结果", best_result="3/3", lesson="保留失败对照", next_step="验证留出集")


def write(root, fields, expected=0):
    r = subprocess.run([sys.executable, str(TOOL), str(root)], input=json.dumps(fields),
                       text=True, capture_output=True)
    assert r.returncode == expected, r.stderr
    return root / ".aris/autoresearch_state.json"


def test_archive_once_and_replace_only_the_front_page(tmp_path):
    target = tmp_path / ".aris/autoresearch_state.json"
    target.parent.mkdir()
    original = json.dumps(dict(history=["trial"] * 2500), indent=2).encode() + b"\n"
    target.write_bytes(original)
    write(tmp_path, PAGE)
    result = json.loads(target.read_bytes())
    assert all(result[k] == value for k, value in PAGE.items())
    backup = tmp_path / result["archive"]
    assert backup.read_bytes() == original
    assert len(target.read_text().splitlines()) <= 10
    write(tmp_path, {**PAGE, "next_step": "复核"})
    previous = target.read_bytes()
    write(tmp_path, {**PAGE, "next_step": "复核"})
    assert target.read_bytes() == previous and json.loads(previous)["next_step"] == "复核"
    assert list(backup.parent.iterdir()) == [backup] and backup.read_bytes() == original


def test_invalid_handoff_keeps_previous(tmp_path):
    target = write(tmp_path, PAGE)
    before = target.read_bytes()
    for fields in ({}, {**PAGE, "lesson": ""}, {**PAGE, "best_result": "x" * 401}):
        write(tmp_path, fields, 2)
        assert target.read_bytes() == before
    target.write_text("{unfinished")
    write(tmp_path, PAGE, 2)
    assert target.read_text() == "{unfinished"


@pytest.mark.skipif(sys.platform == "win32", reason="symlink privileges")
def test_handoff_does_not_follow_redirected_state(tmp_path):
    target = write(tmp_path, PAGE)
    other = tmp_path / "original"
    target.rename(other)
    target.symlink_to(other)
    write(tmp_path, {**PAGE, "lesson": "other"}, 2)
    assert json.loads(other.read_bytes())["lesson"] == PAGE["lesson"]
