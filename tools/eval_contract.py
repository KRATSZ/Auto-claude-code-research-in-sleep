#!/usr/bin/env python3
"""Pin a reviewed evaluator and score a candidate's data artifact."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
from decimal import Decimal
from pathlib import Path


SHA256 = re.compile(r"[0-9a-f]{64}")
SPEC_KEYS = {"entrypoint", "protocol", "baseline", "primary_metric", "direction",
             "minimum_improvement", "timeout_seconds"}


def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_once_json(path: Path, value: dict | list) -> None:
    """Publish a complete record atomically without replacing any existing one."""
    data = json.dumps(value, ensure_ascii=True, indent=2, sort_keys=True, allow_nan=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as staging:
        pending = Path(staging) / "record.json"
        pending.write_text(data, encoding="utf-8")
        try:
            os.link(pending, path)
        except FileExistsError:
            if path.is_symlink() or path.read_bytes() != data.encode("utf-8"):
                raise ValueError(f"record already exists with different content: {path}") from None


def parse_json(data: str | bytes):
    def unique_object(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f"duplicate JSON key: {key}")
            obj[key] = value
        return obj

    return json.loads(data, object_pairs_hook=unique_object)


def finite_number(value) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def valid_metrics(metrics) -> bool:
    return (isinstance(metrics, dict) and bool(metrics) and
            all(name.strip() and finite_number(value) for name, value in metrics.items()))


def evaluator_files(root: Path):
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"evaluator must be a regular directory: {root}")
    for path in sorted(root.iterdir()):
        if path.is_symlink():
            raise ValueError(f"evaluator must contain only regular files: {path}")
        if path.is_dir():
            yield from evaluator_files(path)
        elif path.is_file():
            yield path
        else:
            raise ValueError(f"evaluator must contain only regular files: {path}")


def fingerprint(root: Path, snapshot: Path | None = None) -> tuple[str, dict]:
    inventory = {}
    for path in evaluator_files(root):
        relative = path.relative_to(root)
        if snapshot is not None:
            frozen_file = snapshot / relative
            frozen_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, frozen_file)
            frozen_file.chmod(0o444)
            path = frozen_file
        inventory[relative.as_posix()] = file_digest(path)

    spec = parse_json(((snapshot or root) / "evaluation.json").read_bytes())
    if not isinstance(spec, dict) or set(spec) - {"confirmation"} != SPEC_KEYS:
        raise ValueError("evaluation.json requires: " + ", ".join(sorted(SPEC_KEYS)))
    if "confirmation" in spec:
        plan = spec["confirmation"]
        if not isinstance(plan, dict) or set(plan) != {"runner", "incumbent", "seeds", "search_seeds"}:
            raise ValueError("confirmation requires runner, incumbent, seeds and search_seeds")
        if (not isinstance(plan["runner"], str) or plan["runner"] not in inventory
                or not plan["runner"].endswith(".py") or plan["runner"] == spec["entrypoint"]):
            raise ValueError("confirmation requires a separate frozen Python runner")
        check_revision(plan["incumbent"])
        seeds, search = plan["seeds"], plan["search_seeds"]
        if (not isinstance(seeds, list) or not 3 <= len(seeds) <= 5
                or not isinstance(search, list) or not search
                or any(type(s) is not int or not 0 <= s < 2**32 for s in seeds + search)
                or len(set(seeds)) != len(seeds) or set(seeds).intersection(search)):
            raise ValueError("freeze 3–5 distinct new seeds disjoint from the search seeds")
    entrypoint = spec["entrypoint"]
    if not isinstance(entrypoint, str) or entrypoint not in inventory or not entrypoint.endswith(".py"):
        raise ValueError("entrypoint must be a Python script inside the evaluator directory")
    if not isinstance(spec["protocol"], str) or not spec["protocol"].strip():
        raise ValueError("protocol must describe the evaluation split and environment")
    metric = spec["primary_metric"]
    if not valid_metrics(spec["baseline"]) or not isinstance(metric, str) or metric not in spec["baseline"]:
        raise ValueError("baseline must contain finite numeric metrics including primary_metric")
    if spec["direction"] not in ("maximize", "minimize"):
        raise ValueError("direction must be maximize or minimize")
    if not finite_number(spec["minimum_improvement"]) or spec["minimum_improvement"] < 0:
        raise ValueError("minimum_improvement must be a finite nonnegative number")
    if not finite_number(spec["timeout_seconds"]) or spec["timeout_seconds"] <= 0:
        raise ValueError("timeout_seconds must be a finite positive number")
    manifest = json.dumps({"schema": 1, "files": inventory}, sort_keys=True).encode("utf-8")
    return hashlib.sha256(manifest).hexdigest(), spec


def require_digest(actual: str, expected: str) -> None:
    if not SHA256.fullmatch(expected) or actual != expected:
        raise ValueError("evaluator differs from the independently recorded SHA-256 pin")


def check_revision(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", value):
        raise ValueError("use a full commit ID or SHA-256 for each revision")


def score(root: Path, expected: str, artifact: Path, output: Path) -> dict:
    if output.exists() or output.is_symlink():
        raise ValueError(f"receipt already exists: {output}; use a new attempt path")
    if artifact.is_symlink() or not artifact.is_file():
        raise ValueError("candidate artifact must be a regular file")
    if root.resolve() in output.resolve().parents:
        raise ValueError("store receipts outside the frozen evaluator directory")

    with tempfile.TemporaryDirectory(prefix="aris-eval-") as staging:
        snapshot = Path(staging) / "evaluator"
        snapshot.mkdir()
        digest, spec = fingerprint(root, snapshot)
        require_digest(digest, expected)
        candidate_input = Path(staging) / "artifact"
        shutil.copyfile(artifact, candidate_input)
        candidate_input.chmod(0o444)
        artifact_digest = file_digest(candidate_input)
        receipt = {
            "schema": 1,
            "contract_sha256": digest,
            "artifact_sha256": artifact_digest,
            "status": "error",
        }
        if "confirmation" in spec:
            receipt["record_status"] = "screening"
        try:
            result = subprocess.run(
                [sys.executable, "-E", "-s", "-B", str(snapshot / spec["entrypoint"]),
                 str(candidate_input)],
                cwd=snapshot, capture_output=True, timeout=spec["timeout_seconds"], check=False,
            )
            if result.returncode:
                if result.stderr:
                    receipt["stderr_tail"] = result.stderr[-2000:].decode("utf-8", errors="replace")
                raise ValueError(f"evaluator exited with {result.returncode}")
            require_digest(fingerprint(snapshot)[0], expected)
            if file_digest(candidate_input) != artifact_digest:
                raise ValueError("evaluator modified the input artifact")
            metrics = parse_json(result.stdout)
            baseline = spec["baseline"]
            if not valid_metrics(metrics) or metrics.keys() != baseline.keys():
                raise ValueError("evaluator must emit exactly the frozen finite numeric metrics")
            deltas = {key: Decimal(str(metrics[key])) - Decimal(str(baseline[key])) for key in metrics}
            changes = {key: float(delta) for key, delta in deltas.items()}
            if not valid_metrics(changes):
                raise ValueError("metric change is outside the supported finite range")
            gain = deltas[spec["primary_metric"]]
            if spec["direction"] == "minimize":
                gain = -gain
            passed = gain >= Decimal(str(spec["minimum_improvement"]))
            receipt.update(status="pass" if passed else "below_threshold", metrics=metrics,
                           baseline=baseline, delta=changes, primary_metric=spec["primary_metric"])
        except subprocess.TimeoutExpired:
            receipt["error"] = "evaluator timed out"
        except (OSError, ValueError) as exc:
            receipt["error"] = str(exc)
    write_once_json(output, receipt)
    return receipt


def _repeat(root, pin, plan, revision, seed, folder, timeout):
    """Run the controller's reviewed adapter once. Never relaunch an uncertain job."""
    artifact = folder / "predictions"
    receipt = folder / "score.json"
    if not receipt.exists():
        if folder.exists():
            raise ValueError(f"interrupted confirmation, inspect {folder} before authorizing a retry")
        folder.mkdir()
        with tempfile.TemporaryDirectory(prefix="aris-repeat-") as tmp:
            snapshot = Path(tmp) / "frozen"
            snapshot.mkdir()
            require_digest(fingerprint(root, snapshot)[0], pin)
            argv = [sys.executable, "-E", "-s", "-B", str(snapshot / plan["runner"]),
                    revision, str(seed), str(artifact)]
            with (folder / "run.log").open("xb") as log:
                with subprocess.Popen(argv, cwd=snapshot, stdout=log, stderr=log,
                                      start_new_session=os.name == "posix") as child:
                    try:
                        status = child.wait(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        if os.name == "posix":
                            try:
                                os.killpg(child.pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                        else:
                            child.kill()
                        raise ValueError(f"confirmation timed out in {folder}") from None
            if status:
                raise ValueError(f"confirmation runner failed in {folder} (exit {status})")
            require_digest(fingerprint(snapshot)[0], pin)
        score(root, pin, artifact, receipt)
        write_once_json(folder / "run.json", dict(revision=revision, seed=seed,
                        contract_sha256=pin, receipt_sha256=file_digest(receipt)))
    return _read_repeat(folder, pin, revision, seed)


def _read_repeat(folder, pin, revision, seed):
    artifact, receipt = folder / "predictions", folder / "score.json"
    binding = parse_json((folder / "run.json").read_bytes())
    if binding != dict(revision=revision, seed=seed, contract_sha256=pin, receipt_sha256=file_digest(receipt)):
        raise ValueError(f"changed confirmation receipt or mismatched seed in {folder}")
    result = parse_json(receipt.read_bytes())
    if (receipt.is_symlink() or artifact.is_symlink() or not isinstance(result, dict)
            or result.get("contract_sha256") != pin
            or result.get("artifact_sha256") != file_digest(artifact)
            or result.get("status") not in ("pass", "below_threshold")
            or not valid_metrics(result.get("metrics"))):
        raise ValueError(f"invalid or failed confirmation score in {folder}")
    return dict(revision=revision, metrics=result["metrics"], receipt_sha256=file_digest(receipt))


def confirm(root: Path, expected: str, candidate: str, out: Path) -> dict:
    """One locked finalist against the incumbent on the entire pre-approved seed panel."""
    digest, spec = fingerprint(root)
    require_digest(digest, expected)
    plan = spec.get("confirmation")
    if not plan:
        raise ValueError("no frozen confirmation plan, the record remains unconfirmed")
    check_revision(candidate)
    if candidate == plan["incumbent"]:
        raise ValueError("candidate and incumbent must be different revisions")
    out = out.resolve()
    if root.resolve() in (out, *out.parents) or out in root.resolve().parents:
        raise ValueError("keep confirmation evidence outside the evaluator")
    revisions = {"incumbent": plan["incumbent"], "candidate": candidate}
    selection = dict(contract_sha256=expected, **revisions, seeds=plan["seeds"],
                     primary_metric=spec["primary_metric"], direction=spec["direction"],
                     minimum_improvement=spec["minimum_improvement"])
    # A different output path must not let a second finalist see the same panel.
    lock = root.resolve().parent / ".aris-confirmations" / f"{expected}.json"
    if not lock.exists() and out.exists() and any(out.iterdir()):
        raise ValueError("interrupted or unrelated output, use a clean confirmation directory")
    write_once_json(lock, dict(out=str(out), **selection))
    write_once_json(out / "selection.json", selection)
    receipt = out / "confirmation.json"
    if receipt.exists():
        return verify_confirmation(receipt, candidate)
    rows = []
    for index, seed in enumerate(plan["seeds"]):
        pair = {"seed": seed}
        # Alternate order to avoid always giving the same arm a warm start.
        for side in (reversed(revisions) if index % 2 else revisions):
            pair[side] = _repeat(root, expected, plan, revisions[side], seed,
                                 out / f"{seed}-{side}", spec["timeout_seconds"])
        rows.append(pair)
    require_digest(fingerprint(root)[0], expected)
    write_once_json(out / "pairs.json", rows)
    report = _summarize(selection, rows, file_digest(out / "pairs.json"))
    write_once_json(receipt, report)
    return report


def _summarize(selection, rows, pairs_digest):
    key = selection["primary_metric"]
    sign = 1 if selection["direction"] == "maximize" else -1
    threshold = Decimal(str(selection["minimum_improvement"]))
    metrics = rows[0]["incumbent"]["metrics"].keys()
    means = {}
    for side in ("incumbent", "candidate"):
        means[side] = {k: statistics.mean(Decimal(str(row[side]["metrics"][k])) for row in rows)
                       for k in metrics}
    delta = {k: float(means["candidate"][k] - means["incumbent"][k]) for k in metrics}
    gains = [sign * (Decimal(str(row["candidate"]["metrics"][key])) -
                     Decimal(str(row["incumbent"]["metrics"][key]))) for row in rows]
    wins = sum(g > 0 and g >= threshold for g in gains)
    mean = statistics.mean(gains)
    ok = mean > 0 and mean >= threshold and 2 * wins > len(rows)
    if not valid_metrics(delta) or not all(finite_number(float(g)) for g in gains):
        raise ValueError("non-finite paired difference")
    return dict(schema=1, **selection, artifact_sha256=pairs_digest, wins=wins,
                baseline={k: float(v) for k, v in means["incumbent"].items()},
                metrics={k: float(v) for k, v in means["candidate"].items()}, delta=delta,
                mean_gain=float(mean), gain_sd=float(statistics.stdev(gains)),
                status="pass" if ok else "below_threshold",
                record_status="confirmed" if ok else "unconfirmed")


def verify_confirmation(receipt: Path, candidate: str) -> dict:
    """Check the complete saved comparison without ever launching work."""
    check_revision(candidate)
    out = receipt.parent
    selection = parse_json((out / "selection.json").read_bytes())
    report = parse_json(receipt.read_bytes())
    pairs = out / "pairs.json"
    if (not isinstance(selection, dict) or not isinstance(report, dict)
            or selection.get("candidate") != candidate or selection.get("incumbent") == candidate
            or pairs.is_symlink() or file_digest(pairs) != report.get("artifact_sha256")):
        raise ValueError("confirmation needs the locked revision and its original paired evidence")
    check_revision(selection.get("incumbent"))
    seeds = selection.get("seeds")
    if (not isinstance(seeds, list) or not 3 <= len(seeds) <= 5
            or any(type(s) is not int or not 0 <= s < 2**32 for s in seeds) or len(set(seeds)) != len(seeds)
            or selection.get("direction") not in ("minimize", "maximize")
            or not finite_number(selection.get("minimum_improvement")) or selection["minimum_improvement"] < 0
            or not SHA256.fullmatch(str(selection.get("contract_sha256")))):
        raise ValueError("invalid confirmation selection")
    rows = []
    for seed in seeds:
        row = {"seed": seed}
        for side in ("incumbent", "candidate"):
            row[side] = _read_repeat(out / f"{seed}-{side}", selection["contract_sha256"],
                                     selection[side], seed)
        rows.append(row)
    try:
        if (parse_json(pairs.read_bytes()) != rows
                or report != _summarize(selection, rows, file_digest(pairs))):
            raise ValueError("confirmation differs from the underlying results")
    except (KeyError, TypeError) as exc:
        raise ValueError("invalid confirmation data") from exc
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("freeze", "check", "score", "confirm"):
        command = sub.add_parser(name)
        command.add_argument("evaluator", type=Path)
        if name != "freeze":
            command.add_argument("--expect-sha256", required=True)
        if name == "score":
            command.add_argument("--artifact", type=Path, required=True)
            command.add_argument("--receipt", type=Path, required=True)
        if name == "confirm":
            command.add_argument("--candidate", required=True)
            command.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    try:
        if args.command == "confirm":
            report = confirm(args.evaluator, args.expect_sha256, args.candidate, args.out)
            print(json.dumps(report, allow_nan=False, sort_keys=True))
            return 0 if report["record_status"] == "confirmed" else 1
        if args.command == "score":
            result = score(args.evaluator, args.expect_sha256, args.artifact, args.receipt)
            print(result["status"], args.receipt)
            return 1 if result["status"] == "error" else 0
        digest, _ = fingerprint(args.evaluator)
        if args.command == "check":
            require_digest(digest, args.expect_sha256)
        print(digest)
        return 0
    except (OSError, ValueError) as exc:
        print(f"EVAL_CONTRACT_ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
