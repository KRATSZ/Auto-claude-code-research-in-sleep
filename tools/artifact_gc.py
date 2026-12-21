#!/usr/bin/env python3
"""Keep ARIS run artifacts under a disk cap.

Review the dry run before applying. The cache, traces and snapshots may contain
evidence. Protect references from run records, topic progress, the Wiki, the
current handoff and its archived ledger.

Order: first everything older than --max-age-days, then oldest-first until the
total is under --cap-gb.
"""
from __future__ import annotations

import argparse
import os
import shutil
import time
from pathlib import Path

DEFAULT_TARGETS = (".aris/cache", ".aris/traces", ".aris/snapshots")
CITATION_SOURCES = (".aris/runs", "research-wiki", ".aris/autoresearch_state.json",
                    ".aris/archives", ".aris/traces", "refine-logs")


def _size(p: Path) -> int:
    if p.is_file():
        return p.stat().st_size
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file() and not f.is_symlink())


def _sources(root: Path):
    yield from root.glob("*.md")
    for src in CITATION_SOURCES:
        d = root / src
        if d.is_symlink():
            d = d.resolve()
            if root.resolve() not in d.parents or not d.exists():
                raise ValueError(f"cannot verify citation source inside the project: {src}")
        if d.is_file():
            yield d
        elif d.is_dir():
            yield from (f for f in d.rglob("*") if f.suffix.lower() in
                        {".json", ".jsonl", ".md", ".yaml", ".yml", ".txt", ".html"})
    for folder in ("experiments", "idea-stage"):
        base = root / folder
        if base.is_dir() and not base.is_symlink():
            for path, dirs, files in os.walk(base):
                dirs[:] = [d for d in dirs if d not in {".git", ".venv", "venv", "node_modules", "__pycache__"}]
                wiki = "research-wiki" in Path(path).relative_to(base).parts
                for name in files:
                    if (name.lower().endswith((".md", ".html", ".txt")) or name.lower() == "progress.json"
                            or (wiki and name.lower().endswith((".json", ".jsonl", ".yaml", ".yml")))):
                        yield Path(path) / name


def _cited_names(root: Path, names: set[str]) -> set[str]:
    """Process one source at a time, including references by basename."""
    missing = names.copy()
    for source in _sources(root):
        if not missing:
            break
        if source.is_symlink() or not source.is_file():
            continue
        text = source.read_text(encoding="utf-8", errors="ignore")
        missing = {name for name in missing if name not in text}
    return names - missing


def plan(root: Path, targets=DEFAULT_TARGETS, cap_gb: float = 2.0,
         max_age_days: float = 14.0, now: float | None = None) -> dict:
    """Return {'delete': [...], 'kept_cited': [...], 'total': bytes, 'after': bytes}."""
    now = time.time() if now is None else now
    items, kept, candidates = [], [], []
    for t in targets:
        d = root / t
        if Path(t).as_posix() not in DEFAULT_TARGETS or d.resolve() != root.resolve() / t:
            raise ValueError(f"unsafe cleanup target: {t}")
        if d.is_dir():
            candidates.extend(child for child in sorted(d.iterdir()) if not child.is_symlink())
    cited = _cited_names(root, {p.name for p in candidates})
    for child in candidates:
        rel = child.relative_to(root).as_posix()
        if (child.name in cited or (child / ".git").exists()
                or (child / "confirmation.json").exists()
                or (child / ".aris-confirmations").exists()):
            kept.append(rel)
            continue
        items.append((child.stat().st_mtime, _size(child), child, rel))
    total = sum(s for _, s, _, _ in items) + sum(_size(root / k) for k in kept)
    cap = int(cap_gb * 1024 ** 3)
    delete, after = [], total
    for mtime, size, path, rel in sorted(items):  # oldest first
        if now - mtime > max_age_days * 86400 or after > cap:
            delete.append({"path": rel, "bytes": size})
            after -= size
    return {"delete": delete, "kept_cited": kept, "total": total, "after": after}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("root", nargs="?", default=".")
    ap.add_argument("--cap-gb", type=float, default=2.0)
    ap.add_argument("--max-age-days", type=float, default=14.0)
    ap.add_argument("--target", action="append", help="limit to one or more of " + ", ".join(DEFAULT_TARGETS))
    ap.add_argument("--apply", action="store_true", help="actually delete (default: dry run)")
    a = ap.parse_args()
    root = Path(a.root).resolve()
    try:
        targets = tuple(dict.fromkeys(Path(t).as_posix() for t in (a.target or DEFAULT_TARGETS)))
        p = plan(root, targets, a.cap_gb, a.max_age_days)
    except ValueError as exc:
        print(f"error: {exc}")
        return 1
    mb = lambda b: f"{b / 1024 ** 2:.0f} MB"  # noqa: E731
    for d in p["delete"]:
        print(f"{'delete' if a.apply else 'would delete'}  {d['path']}  ({mb(d['bytes'])})")
        if a.apply:
            target = root / d["path"]
            if target.resolve() != target or target.is_symlink():
                print(f"error: cleanup path changed: {target}")
                return 1
            shutil.rmtree(target) if target.is_dir() else target.unlink()
    print(f"kept (cited as evidence): {len(p['kept_cited'])}")
    print(f"{mb(p['total'])} -> {mb(p['after'])}" + ("" if a.apply else "  (dry run; add --apply)"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
