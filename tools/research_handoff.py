#!/usr/bin/env python3
"""Keep one short project handoff. Read four factual fields as JSON from stdin."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile

FIELDS = ("goal", "best_result", "lesson", "next_step")


def save(root: Path, fields: dict) -> Path:
    if not isinstance(fields, dict) or set(fields) != set(FIELDS):
        raise ValueError("provide exactly " + ", ".join(FIELDS))
    page = {}
    for key in FIELDS:
        value = fields[key]
        if not isinstance(value, str) or not value.strip() or len(value) > 400:
            raise ValueError(f"{key} requires 1–400 characters")
        page[key] = " ".join(value.split())

    directory = root / ".aris"
    target = directory / "autoresearch_state.json"
    archives = directory / "archives"
    if any(p.is_symlink() for p in (directory, target, archives)):
        raise ValueError("handoff and archive paths must be local, regular paths")
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        before = target.read_bytes() if target.exists() else None
        if before is not None:
            old = json.loads(before)
            # Archive a legacy ledger once. Subsequent small updates reuse its pointer.
            if isinstance(old, dict) and set(old) in (set(FIELDS) | {"updated_at"},
                                                       set(FIELDS) | {"updated_at", "archive"}):
                if "archive" in old:
                    page["archive"] = old["archive"]
                if all(page[k] == old[k] for k in FIELDS):
                    return target
            else:
                digest = hashlib.sha256(before).hexdigest()
                archives.mkdir(exist_ok=True)
                backup = archives / f"autoresearch_state-{digest[:16]}.json"
                snapshot = Path(tmp) / "original"
                snapshot.write_bytes(before)
                snapshot.chmod(0o600)
                try:
                    os.link(snapshot, backup)
                except FileExistsError:
                    pass
                if backup.is_symlink() or backup.read_bytes() != before:
                    raise ValueError("history copy does not match the original")
                page["archive"] = backup.relative_to(root).as_posix()
        page["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        pending = Path(tmp) / "current"
        pending.write_text(json.dumps(page, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        pending.chmod(0o600)
        if (target.read_bytes() if target.exists() else None) != before:
            raise ValueError("project state changed during the update")
        pending.replace(target)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    args = parser.parse_args()
    try:
        print(save(args.project.resolve(), json.load(sys.stdin)))
    except (ValueError, OSError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
