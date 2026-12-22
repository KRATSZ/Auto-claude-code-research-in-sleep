#!/usr/bin/env python3
"""Bounded research branches backed by Git worktrees and the frozen evaluator."""

from __future__ import annotations

import argparse
from contextlib import contextmanager, redirect_stdout
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

try:
    import fcntl
except ImportError:
    fcntl = None

from data_probe import identifier, nonempty_file, read_json, required_text, verify_probe
from eval_contract import (confirm, file_digest, fingerprint, require_digest, score,
                           verify_confirmation, write_once_json)
from iteration_log import recovery_action
import search_recovery
from provenance import assert_cross_family, model_family
from research_wiki import record_trial


TERMINAL = {"scored", "error"}


def git(repo, *args):
    result = subprocess.run(["git", "-C", str(repo), *map(str, args)], capture_output=True, text=True)
    if result.returncode:
        raise ValueError(f"git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout.strip()


@contextmanager
def lock(state):
    if fcntl is None:
        raise ValueError("this controller requires POSIX file locking")
    with (state / ".lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def save(state, tree):
    with tempfile.TemporaryDirectory(dir=state) as staging:
        pending = Path(staging) / "tree.json"
        pending.write_text(json.dumps(tree, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        pending.replace(state / "tree.json")


def copy_evidence(source, destination, expected):
    source = nonempty_file(source)
    with tempfile.TemporaryDirectory(dir=destination.parent) as staging:
        pending = Path(staging) / "evidence"
        shutil.copyfile(source, pending)
        if file_digest(pending) != expected:
            raise ValueError(f"evidence changed during capture: {source}")
        try:
            os.link(pending, destination)
        except FileExistsError:
            if expected != file_digest(nonempty_file(destination)):
                raise ValueError(f"attempt already has different evidence: {destination}") from None


def init(args):
    identifier(args.id)
    if args.budget < 1:
        raise ValueError("the search budget must be positive")
    repo = Path(git(args.repo.resolve(), "rev-parse", "--show-toplevel"))
    wiki = args.wiki.resolve()
    if not (wiki / "experiments").is_dir():
        raise ValueError("initialize the topic's research wiki first")
    probe_path = nonempty_file(args.probe).resolve()
    if wiki / "probes" not in probe_path.parents:
        raise ValueError("use a probe from this topic wiki")
    verify_probe(probe_path)
    spec_path = nonempty_file(args.spec).resolve()
    spec_digest = file_digest(spec_path)
    review_path = nonempty_file(args.review).resolve()
    review = read_json(review_path)
    author, reviewer = (model_family(review.get(key)) for key in ("executor_model", "reviewer_model"))
    if (review.get("audit_skill") != "kill-argument" or review.get("verdict") != "PASS" or
            review.get("review_independence") != "cross-family" or review.get("acceptance_status") != "accepted" or
            author == reviewer or {author, reviewer} & {"unknown", "deterministic"} or
            (author, reviewer) != (review.get("executor_family"), review.get("reviewer_family")) or
            not review.get("trace_path") or
            review.get("audited_input_hashes", {}).get(spec_path.name) != "sha256:" + spec_digest):
        raise ValueError("an accepted cross-family kill-argument PASS for this SPEC is required")
    evaluator = args.evaluator.resolve()
    digest, contract = fingerprint(evaluator)
    require_digest(digest, args.expect_sha256)
    root_revision = git(repo, "rev-parse", "HEAD^{commit}")
    if "confirmation" in contract and contract["confirmation"]["incumbent"] != root_revision:
        raise ValueError("start the search at the frozen incumbent commit")
    tree = dict(schema=1, round_id=args.id, repo=str(repo), wiki=str(wiki),
                evidence={str(path): file_digest(path) for path in (probe_path, spec_path, review_path)},
                evaluator=str(evaluator), contract_sha256=digest, metric=contract["primary_metric"],
                direction=contract["direction"], budget=args.budget, closed=False, nodes={},
                root=dict(node_id="root", revision=root_revision))
    if args.min_gain_per_10k is not None:
        if not math.isfinite(args.min_gain_per_10k) or args.min_gain_per_10k < 0:
            raise ValueError("minimum gain per 10k must be nonnegative and finite")
        tree["min_gain_per_10k"] = args.min_gain_per_10k
    if args.auto_core:
        auto = search_recovery.configure(args.project, args.auto_core,
                                         args.model or review["executor_model"], args.session)
        search_recovery.sources(repo, root_revision, auto["core"])
        tree["automation"] = dict(auto, spec=str(spec_path))
    args.state.mkdir(parents=True, exist_ok=True)
    with lock(args.state):
        path = args.state / "tree.json"
        if path.exists():
            existing = read_json(path)
            if (any(existing.get(key) != value for key, value in tree.items() if key not in {"nodes", "closed"})
                    or any(key in existing and key not in tree for key in ("automation", "min_gain_per_10k"))):
                raise ValueError("this directory already contains a different round")
            return existing
        if any(entry.name != ".lock" for entry in args.state.iterdir()):
            raise ValueError("use an empty state directory")
        session = required_text(args.session) if args.session else None
        tree.update(executor_model=args.model or review["executor_model"], active_session=session,
                    sessions=[session] if session else [], stale_count=0,
                    best_score=contract["baseline"][tree["metric"]], best_node="root")
        write_once_json(wiki / "search-runs" / f"{args.id}.json", {"tree": str(path)})
        save(args.state, tree)
    return tree


def ensure_worktree(tree, node):
    path = Path(node["worktree"])
    repo = tree["repo"]
    branch = node["branch_name"]
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        branches = git(repo, "branch", "--list", branch, "--format=%(refname:short)")
        if branches:
            if git(repo, "rev-parse", f"refs/heads/{branch}") != node["parent_revision"]:
                raise ValueError("existing branch has different ancestry")
            git(repo, "worktree", "add", path, branch)
        else:
            git(repo, "worktree", "add", "-b", branch, path, node["parent_revision"])
    if (path.is_symlink() or Path(git(path, "rev-parse", "--show-toplevel")).resolve() != path or
            git(path, "branch", "--show-current") != branch):
        raise ValueError("worktree does not match the allocated branch")
    common = lambda root: Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
    if common(path) != common(repo):
        raise ValueError("worktree is attached to a different repository")
    return path


def seed_for(tree, key):
    round_id, seed_id = key.split("/", 1)
    source = Path(tree["wiki"]) / "dreams" / identifier(round_id) / "round.json"
    records = read_json(nonempty_file(source))["seeds"]
    identifier(seed_id)
    found = next((seed for seed in records if seed["id"] == seed_id), None)
    if found is None:
        raise ValueError(f"seed not found: {key}")
    return found


def checked_contract(tree):
    search_recovery.verify_traces(tree)
    if any(file_digest(Path(path)) != digest for path, digest in tree["evidence"].items()):
        raise ValueError("the probe, SPEC, or review changed")
    pin, contract = fingerprint(Path(tree["evaluator"]))
    require_digest(pin, tree["contract_sha256"])
    return contract


def leader(tree):
    eligible = [n for n in tree["nodes"].values() if n["status"] == "scored"]
    rank = max if tree["direction"] == "maximize" else min
    return rank(eligible, key=lambda n: n["score"], default=None)


def end_wave(state, tree):
    """Count one completed batch, independent of the order concurrent jobs finish."""
    nodes = tree["nodes"]
    if any(n["status"] not in TERMINAL for n in nodes.values()):
        return
    contract = checked_contract(tree)
    previous = tree.get("best_score", contract["baseline"][tree["metric"]])
    best = leader(tree)
    sign = 1 if tree["direction"] == "maximize" else -1
    gain = max(0, sign * (best["score"] - previous)) if best else 0
    if gain:
        tree.update(best_score=best["score"], best_node=best["node_id"])
    waves = tree.setdefault("waves", [])
    batch = list(nodes.values())[tree.get("wave_end", 0):]
    tree["wave_end"] = len(nodes)
    counts = [n.get("generated_tokens") for n in batch] + [tree.pop("recovery_tokens", 0)]
    tokens = None if None in counts else sum(counts)
    rate = gain * 10000 / tokens if tokens else None
    failures = (tree.get("execution_failures", 0) + 1
                if all(n.get("execution_failed") for n in batch) else 0)
    tree["execution_failures"] = failures
    waves.append(dict(nodes=[n["node_id"] for n in batch], gain=gain, generated_tokens=tokens,
                      gain_per_10k=rate, execution_blocked=failures >= 2))
    if gain and (rate is None or rate >= tree.get("min_gain_per_10k", 0)):
        tree["stale_count"] = 0
        return
    tree["stale_count"] = tree.get("stale_count", 0) + 1
    action = recovery_action(tree["stale_count"])
    if action == "continue" or len(nodes) == tree["budget"]:
        return
    current = nodes.get(tree.get("best_node"), tree["root"])
    # Only objective evidence and handles cross the context boundary.
    packet = dict(action=action, round_id=tree["round_id"], repo=tree["repo"],
                  revision=current["revision"], evidence=tree["evidence"],
                  evaluator=tree["evaluator"], contract_sha256=tree["contract_sha256"],
                  metric=tree["metric"], direction=tree["direction"],
                  attempts_left=tree["budget"] - len(nodes),
                  trials=[{k: n[k] for k in ("revision", "score", "trial", "trial_sha256", "log", "log_sha256")}
                          for n in nodes.values()])
    path = state / "handoffs" / f"{len(nodes)}.json"
    write_once_json(path, packet)
    tree["handoff"] = dict(action=action, packet=str(path), sha256=file_digest(path))


def checked_packet(tree):
    pending = tree.get("handoff")
    if tree["closed"] or tree.get("closing") or not pending or pending["action"] == "stop":
        raise ValueError("no pending executor or reviewer handoff")
    checked_contract(tree)
    path = nonempty_file(pending["packet"])
    if file_digest(path) != pending["sha256"]:
        raise ValueError("handoff evidence changed")
    packet = read_json(path)
    for trial in packet["trials"]:
        for key in ("trial", "log"):
            if file_digest(nonempty_file(trial[key])) != trial[key + "_sha256"]:
                raise ValueError("a trial or log changed after the handoff")
    return pending, path, packet


def recover(state, tree):
    if "automation" not in tree:
        raise ValueError("automatic recovery was not enabled at init")
    pending, path, packet = checked_packet(tree)
    result = search_recovery.dispatch(tree, packet, path)
    checked_packet(tree)
    tree["sessions"].extend(result["sessions"])
    tree.update(active_session=result["session"], recovery_tokens=result["generated_tokens"])
    pending.update(result)
    tree.setdefault("handoffs", []).append(tree.pop("handoff"))
    save(state, tree)
    return pending


def handoff(args, tree):
    if "automation" in tree:
        raise ValueError("use recover for a pending automatic handoff")
    pending, path, packet = checked_packet(tree)
    sessions = tree.setdefault("sessions", [])
    if pending["action"] == "fresh_executor":
        if args.review or not args.session or not args.model:
            raise ValueError("the fresh executor must supply its session and model")
        session, model = required_text(args.session), required_text(args.model)
    else:
        if not args.review:
            raise ValueError("supply the completed independent architecture review")
        review = read_json(nonempty_file(args.review))
        session = required_text(review["session_id"])
        model = required_text(review["reviewer_model"])
        if model_family(model) == "deterministic":
            raise ValueError("the architecture review requires another model")
        assert_cross_family(tree["executor_model"], model)
        if (review["revision"] != packet["revision"] or review["packet_sha256"] != pending["sha256"]
                or review["status"] != "completed"):
            raise ValueError("review must cover this handoff and the exact best revision")
        required_text(review["recommendation"])
    if session in sessions:
        raise ValueError("handoff needs a new session")
    if pending["action"] == "fresh_executor":
        tree.update(executor_model=model, active_session=session)
    else:
        result = path.with_suffix(".review.json")
        write_once_json(result, review)
        pending.update(review=str(result), review_sha256=file_digest(result))
    sessions.append(session)
    pending.update(session=session, model=model)
    tree.setdefault("handoffs", []).append(tree.pop("handoff"))
    save(args.state, tree)
    return pending


def add_node(args, tree):
    nodes = tree["nodes"]
    if tree["closed"] or len(nodes) >= tree["budget"] or tree.get("closing"):
        raise ValueError("the search round is closed or has used its attempt budget")
    if tree.get("handoff"):
        raise ValueError(f"pending {tree['handoff']['action']}, see: {tree['handoff']['packet']}")
    if tree.get("active_session") and args.session != tree["active_session"]:
        raise ValueError("only the new executor session may continue")
    checked_contract(tree)
    if args.operator == "draft":
        parent = tree["root"]
        if any(n["operator"] == "draft" and n["route"].casefold() == args.route.strip().casefold()
               for n in nodes.values()):
            raise ValueError("Draft needs a new technical route")
    elif args.operator == "improve":
        parent = leader(tree)
        if not parent:
            raise ValueError("Improve needs a scored parent")
    else:
        parent = nodes[args.parent]
        if parent["status"] != "error":
            raise ValueError("Debug needs a failed parent")
    pending = [n for n in nodes.values() if n["status"] not in TERMINAL]
    if len(pending) >= 5:
        raise ValueError("complete an active branch before allocating a sixth worktree")

    node_id = f"n{len(nodes) + 1:03d}"
    route = required_text(args.route) if args.operator == "draft" else parent["route"]
    seed = seed_for(tree, args.seed) if args.operator == "draft" and args.seed else None
    hypothesis = required_text(args.hypothesis or (seed["hypothesis"] if seed else ""))
    node = dict(node_id=node_id, parent_id=parent["node_id"], parent_revision=parent["revision"],
                branch_name=f"aris/{tree['round_id']}/{node_id}", route=route,
                hypothesis=hypothesis, change=required_text(args.change),
                operator=args.operator, score=None, status="provisioning",
                worktree=str(args.state / "worktrees" / node_id))
    if args.operator == "draft" and args.seed:
        node["seed"] = args.seed
    nodes[node_id] = node
    save(args.state, tree)
    ensure_worktree(tree, node)
    node["status"] = "open"
    save(args.state, tree)
    return node


def finish(args, tree):
    node = tree["nodes"][args.node]
    if node["status"] != "open" or tree["closed"]:
        raise ValueError("attempt is not open")
    workspace = ensure_worktree(tree, node)
    if git(workspace, "status", "--porcelain", "--untracked-files=normal"):
        raise ValueError("commit the candidate changes before recording the result")
    revision = git(workspace, "rev-parse", "HEAD")
    if git(workspace, "merge-base", node["parent_revision"], revision) != node["parent_revision"]:
        raise ValueError("candidate revision no longer descends from the recorded parent")
    if args.command == "score" and revision == node["parent_revision"]:
        raise ValueError("commit the candidate change before scoring")
    output = args.state / "attempts" / args.node
    output.mkdir(parents=True, exist_ok=True)
    if args.generated_tokens is not None and args.generated_tokens < 0:
        raise ValueError("generated tokens cannot be negative")
    cases = [required_text(case) for case in args.failed_case]
    definition = dict(revision=revision, kind=args.command, cause=required_text(args.cause),
                      cause_status=args.cause_status, log=file_digest(nonempty_file(args.log)))
    if args.generated_tokens is not None:
        definition["generated_tokens"] = args.generated_tokens
    if cases:
        definition["failed_cases"] = cases
    if args.command == "score":
        definition["artifact"] = file_digest(nonempty_file(args.artifact))
    write_once_json(output / "submission.json", definition)
    log = output / "run.log"
    copy_evidence(args.log, log, definition["log"])
    receipt = None
    value = None
    if args.command == "score":
        artifact = output / "predictions"
        copy_evidence(args.artifact, artifact, definition["artifact"])
        receipt = output / "score.json"
        if receipt.is_file():
            result = read_json(receipt)
            if (result["contract_sha256"] != tree["contract_sha256"] or
                    result["artifact_sha256"] != definition["artifact"]):
                raise ValueError("existing score receipt does not match the original submission")
        else:
            result = score(Path(tree["evaluator"]), tree["contract_sha256"], artifact, receipt)
        if result["status"] != "error":
            value = result["metrics"][tree["metric"]]
    with redirect_stdout(sys.stderr):
        trial = record_trial(Path(tree["wiki"]), f"{tree['round_id']}-{args.node}", tree["contract_sha256"],
                             hypothesis=node["hypothesis"], change=node["change"],
                             scope=f"Round {tree['round_id']}; {node['route']}", cause=definition["cause"],
                             cause_status=args.cause_status, revision=revision, receipt=receipt,
                             failed_log=None if receipt else log)
    node.update(generated_tokens=args.generated_tokens, execution_failed=args.command == "fail",
                failed_cases=cases, status="error" if value is None else "scored", score=value, revision=revision,
                trial=str(trial), trial_sha256=file_digest(trial), log=str(log), log_sha256=definition["log"])
    end_wave(args.state, tree)
    save(args.state, tree)
    result = dict(node)
    if tree.get("wave_end") == len(tree["nodes"]):
        result["wave"] = tree["waves"][-1]
    if tree.get("handoff"):
        if tree.get("automation") and tree["handoff"]["action"] != "stop":
            result["recovery"] = recover(args.state, tree)
        else:
            result["handoff"] = tree["handoff"]
    return result


def close(state, tree):
    if tree["closed"]:
        search_recovery.verify_traces(tree)
        record = tree.get("record", {})
        if record.get("receipt"):
            receipt = nonempty_file(record["receipt"])
            if file_digest(receipt) != record["sha256"]:
                raise ValueError("the confirmation receipt changed")
            verify_confirmation(receipt, record["revision"])
        return tree
    if not tree["nodes"] or any(n["status"] not in TERMINAL for n in tree["nodes"].values()):
        raise ValueError("record every active attempt before closing the round")
    contract = checked_contract(tree)
    best = leader(tree)
    tree["record"] = {"status": "unconfirmed"}
    if best:
        tree["record"].update(node=best["node_id"], revision=best["revision"])
        trial = nonempty_file(best["trial"])
        if file_digest(trial) != best["trial_sha256"]:
            raise ValueError("the selected trial changed")
        observed = read_json(trial)
        outcome = observed["outcome"]
        receipt = nonempty_file(Path(tree["wiki"]) / observed["evidence"])
        if (file_digest(receipt) != observed["evidence_sha256"]
                or file_digest(nonempty_file(receipt.with_name("predictions"))) != observed["artifact_sha256"]):
            raise ValueError("the selected score or artifact changed")
        sign = 1 if tree["direction"] == "maximize" else -1
        gain = sign * (best["score"] - contract["baseline"][tree["metric"]])
        if "confirmation" in contract and outcome == "pass" and gain > 0:
            tree["closing"] = True
            save(state, tree)
            out = state / "confirmation"
            report = confirm(Path(tree["evaluator"]), tree["contract_sha256"], best["revision"], out)
            receipt = out / "confirmation.json"
            with redirect_stdout(sys.stderr):
                record = record_trial(Path(tree["wiki"]), tree["round_id"] + "-confirmation",
                    tree["contract_sha256"], hypothesis=best["hypothesis"], change=best["change"],
                    scope=f"Paired confirmation of {best['node_id']} vs {report['incumbent']}",
                    cause="Paired measurement", cause_status="unknown", revision=best["revision"],
                    receipt=receipt, failed_log=None)
            tree["record"].update(status=report["record_status"], receipt=str(receipt),
                                  sha256=file_digest(receipt), trial=str(record))
    tree.pop("closing", None)
    tree["closed"] = True
    save(state, tree)
    return tree


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("init")
    create.add_argument("state", type=Path)
    for name in ("repo", "wiki", "probe", "spec", "review", "evaluator"):
        create.add_argument(f"--{name}", type=Path, required=True)
    create.add_argument("--id", required=True)
    create.add_argument("--expect-sha256", required=True)
    create.add_argument("--budget", type=int, required=True)
    session = os.environ.get("CODEX_THREAD_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID")
    create.add_argument("--session", default=session)
    create.add_argument("--model")
    create.add_argument("--min-gain-per-10k", type=float)
    create.add_argument("--project", type=Path, default=Path.cwd())
    create.add_argument("--auto-core", action="append", metavar="FILE",
                        help="Enable live Codex + Claude recovery and include this tracked source (repeatable)")
    for action in ("draft", "improve", "debug", "resume", "status", "score", "fail", "close", "handoff", "recover"):
        command = sub.add_parser(action)
        command.add_argument("state", type=Path)
        if action in ("draft", "improve", "debug", "handoff"):
            command.add_argument("--session", default=session)
        if action == "handoff":
            command.add_argument("--model")
            command.add_argument("--review", type=Path)
        if action in ("draft", "improve", "debug"):
            command.set_defaults(operator=action)
            command.add_argument("--hypothesis", required=action != "draft")
            command.add_argument("--change", required=True)
        if action == "draft":
            command.add_argument("--route", required=True)
            command.add_argument("--seed")
        if action == "debug":
            command.add_argument("--parent", required=True)
        if action in ("resume", "score", "fail"):
            command.add_argument("node")
        if action in ("score", "fail"):
            command.add_argument("--log", required=True, type=Path)
            command.add_argument("--generated-tokens", type=int)
            command.add_argument("--failed-case", action="append", default=[], metavar="ID")
            command.add_argument("--cause", default="Unknown; further diagnostic evidence needed")
            command.add_argument("--cause-status", choices=("unknown", "tentative", "confirmed"), default="unknown")
        if action == "score":
            command.add_argument("--artifact", required=True, type=Path)
    args = parser.parse_args()
    args.state = args.state.resolve()
    try:
        if args.command == "init":
            result = init(args)
        else:
            with lock(args.state):
                tree = read_json(args.state / "tree.json")
                if args.command in ("draft", "improve", "debug"):
                    result = add_node(args, tree)
                elif args.command in ("score", "fail"):
                    result = finish(args, tree)
                elif args.command == "resume":
                    result = tree["nodes"][args.node]
                    if result["status"] == "provisioning":
                        ensure_worktree(tree, result)
                        result["status"] = "open"
                        save(args.state, tree)
                elif args.command == "handoff":
                    result = handoff(args, tree)
                elif args.command == "recover":
                    result = recover(args.state, tree)
                elif args.command == "close":
                    result = close(args.state, tree)
                else:
                    result = tree
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"TREE_ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
