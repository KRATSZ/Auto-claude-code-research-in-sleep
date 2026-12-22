import csv
import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile

import pytest


TOOLS = Path(__file__).resolve().parents[1] / "tools"


def call(tool, *args, cwd=None, expected=0):
    result = subprocess.run([sys.executable, str(TOOLS / f"{tool}.py"), *map(str, args)], cwd=cwd,
                            capture_output=True, text=True)
    assert result.returncode == expected, (result.stdout, result.stderr)
    return result.stdout.strip()


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def dump(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def data():
    archive = os.environ.get("ARIS_REAL_IRIS_ARCHIVE")
    if not archive:
        training = [([1, 1, 1, 1], "a"), ([5, 5, 5, 5], "b"), ([9, 9, 9, 9], "c")]
        return training, training * 3
    with ZipFile(archive) as bundle:
        rows = [row for row in csv.reader(bundle.read("iris.data").decode().splitlines()) if row]
    groups = {label: [(list(map(float, row[:-1])), label) for row in rows if row[-1] == label]
              for label in sorted({row[-1] for row in rows})}
    return ([pair for rows in groups.values() for pair in rows[:35]],
            [pair for rows in groups.values() for pair in rows[35:45]])


@pytest.mark.skipif(os.name != "posix", reason="worktree controller uses POSIX file locks")
def test_real_baseline_tree_and_next_round_seed(tmp_path):
    repo = tmp_path / "candidate"
    wiki = tmp_path / "research-wiki"
    evaluator = tmp_path / "scorer"
    repo.mkdir()
    evaluator.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "ARIS Test")
    git(repo, "config", "user.email", "aris@example.invalid")
    git(repo, "config", "commit.gpgsign", "false")
    call("research_wiki", "init", wiki)
    training, development = data()
    inputs = tmp_path / "worker-input.json"
    dump(inputs, {"training": training, "queries": [x for x, _ in development]})
    labels = [y for _, y in development]
    dump(evaluator / "labels.json", labels)
    (repo / "fit.py").write_text('''import json, sys
from pathlib import Path
from statistics import mean

data = json.loads(Path(sys.argv[1]).read_text())
mode = Path(__file__).with_name('config.txt').read_text().strip()
groups = {y: [x for x, yy in data['training'] if y == yy] for _, y in data['training']}
centers = {y: tuple(map(mean, zip(*rows))) for y, rows in groups.items()}
axes = {'raw': range(4), 'sepal': range(2), 'petal': range(2, 4)}
if mode == 'constant':
    predictions = [min(groups)] * len(data['queries'])
else:
    predictions = [min(centers, key=lambda y: sum((x[i] - centers[y][i]) ** 2 for i in axes[mode]))
                   for x in data['queries']]
Path(sys.argv[2]).write_text(json.dumps(predictions))
print('Measured', len(predictions), 'queries using', mode)
''', encoding="utf-8")
    (repo / "config.txt").write_text("raw", encoding="utf-8")
    git(repo, "add", "fit.py", "config.txt")
    git(repo, "commit", "-qm", "Existing nearest centroid baseline")
    baseline = tmp_path / "baseline.py"
    baseline.write_text('''import json, subprocess, sys
from pathlib import Path

subprocess.run([sys.executable, sys.argv[1], sys.argv[2], 'baseline-predictions.json'],
               check=True, stdout=sys.stderr)
truth = json.loads(Path(sys.argv[3]).read_text())
pred = json.loads(Path('baseline-predictions.json').read_text())
failures = [{'row': i, 'expected': y, 'observed': p} for i, (y, p) in enumerate(zip(truth, pred)) if y != p]
print(json.dumps({'metrics': {'accuracy': (len(truth)-len(failures))/len(truth)}, 'bad_cases': failures}))
''', encoding="utf-8")
    baseline_plan = tmp_path / "probe-plan.json"
    dump(baseline_plan, {"scope": "Iris development split" if len(labels) == 30 else "labeled fixture split",
                         "inputs": [str(inputs), str(evaluator / "labels.json")],
                         "baselines": [{"id": "centroid", "command": [sys.executable, str(baseline),
                             str(repo / "fit.py"), str(inputs), str(evaluator / "labels.json")], "repeats": 2}]})
    probe = Path(call("data_probe", "--plan", baseline_plan, "--wiki", wiki, "--id", "raw-baseline", "--cwd", tmp_path))
    measured = load(probe)
    samples = measured["baselines"]["centroid"]["runs"]
    assert measured["usable"] and len(samples) == 2
    if len(labels) == 30:
        assert samples[0]["metrics"] == {"accuracy": 28 / 30}
        assert len(samples[0]["bad_cases"]) == 2
    (evaluator / "eval.py").write_text('''import json, sys
from pathlib import Path
y = json.loads(Path('labels.json').read_text())
p = json.loads(Path(sys.argv[1]).read_text())
assert len(y) == len(p)
print(json.dumps({'accuracy': sum(a == b for a, b in zip(y, p))/len(y)}))
''', encoding="utf-8")
    dump(evaluator / "evaluation.json", {"entrypoint": "eval.py", "protocol": "fixed development split",
        "baseline": samples[0]["metrics"], "primary_metric": "accuracy", "direction": "maximize",
        "minimum_improvement": 0.01, "timeout_seconds": 5})
    pin = call("eval_contract", "freeze", evaluator)
    spec = tmp_path / "SPEC.md"
    spec.write_text("Compare model routes on the frozen development set.", encoding="utf-8")
    review = tmp_path / "KILL_ARGUMENT.json"
    # Review transport fixture. This test measures a real baseline when an archive is supplied;
    # it does not claim that any model was contacted or that a research idea passed review.
    dump(review, {"audit_skill": "kill-argument", "verdict": "PASS", "review_independence": "cross-family",
                  "acceptance_status": "accepted", "executor_model": "codex-gpt-6-astra", "executor_family": "openai",
                  "reviewer_model": "claude-opus-5-5", "reviewer_family": "anthropic", "trace_path": "fixture",
                  "audited_input_hashes": {"SPEC.md": f"sha256:{sha(spec)}"}})
    init_args = ("--repo", repo, "--wiki", wiki, "--probe", probe, "--spec", spec, "--review", review,
                 "--evaluator", evaluator, "--expect-sha256", pin, "--budget", 6)
    state = tmp_path / "round"
    call("tree_search", "init", state, "--id", "round-one", *init_args)

    def allocate(i):
        return json.loads(call("tree_search", "draft", state, "--route", f"route-{i}",
                               "--hypothesis", f"Route {i} can improve the baseline", "--change", f"Change {i}"))

    with ThreadPoolExecutor(max_workers=4) as pool:
        drafts = list(pool.map(allocate, range(4)))
    assert len({node["node_id"] for node in drafts}) == 4
    assert len({node["worktree"] for node in drafts}) == 4
    assert all(node["parent_id"] == "root" for node in drafts)

    def fit(node, mode, *, status=0):
        path = Path(node["worktree"])
        (path / "config.txt").write_text(mode, encoding="utf-8")
        git(path, "add", "config.txt")
        git(path, "commit", "--allow-empty", "-qm", node["node_id"])
        output = tmp_path / (node["node_id"] + ".json")
        log = tmp_path / (node["node_id"] + ".log")
        with log.open("w") as handle:
            fit = subprocess.run([sys.executable, path / "fit.py", inputs, output], cwd=path,
                                 stdout=handle, stderr=subprocess.STDOUT)
        assert fit.returncode == status
        return node, output, log

    with ThreadPoolExecutor(max_workers=4) as pool:
        fits = list(pool.map(lambda pair: fit(pair[0], pair[1], status=pair[2]),
                            zip(drafts, ("constant", "raw", "sepal", "invalid"), (0, 0, 0, 1))))
    scored = []
    for node, artifact, log in fits:
        if artifact.exists():
            scored.append(json.loads(call("tree_search", "score", state, node["node_id"],
                                         "--artifact", artifact, "--log", log)))
        else:
            failed = json.loads(call("tree_search", "fail", state, node["node_id"], "--log", log))
    assert failed["status"] == "error" and failed["score"] is None
    improved = json.loads(call("tree_search", "improve", state, "--hypothesis", "Change one distance rule",
                               "--change", "Try petal-only distance"))
    before = load(state / "tree.json")
    contenders = [n for n in before["nodes"].values() if n["status"] == "scored"]
    assert improved["parent_id"] == max(contenders, key=lambda row: row["score"])["node_id"]
    debug = json.loads(call("tree_search", "debug", state, "--parent", failed["node_id"],
                            "--hypothesis", "Fix the invalid configuration", "--change", "Restore a valid distance rule"))
    assert debug["parent_id"] == failed["node_id"]
    for item in (fit(improved, "petal"), fit(debug, "sepal")):
        node, artifact, log = item
        call("tree_search", "score", state, node["node_id"], "--artifact", artifact, "--log", log)
    call("tree_search", "draft", state, "--route", "overflow", "--hypothesis", "More", "--change", "More", expected=2)
    call("tree_search", "close", state)
    packet = tmp_path / "packet.json"
    packet_pin = call("dream_consolidate", "packet", state, "--out", packet)
    evidence = load(packet)
    assert len(evidence["nodes"]) == 6 and any("KeyError" in row["log_excerpt"] for row in evidence["nodes"])
    assert all(row["contract_sha256"] == pin for row in (n["record"] for n in evidence["nodes"]))
    sources = [scored[0]["node_id"], failed["node_id"]]
    notes = tmp_path / "notes.json"
    report = {"packet_sha256": packet_pin, "lessons": [{"id": "control", "sources": sources,
        "observation": "Both cited approaches missed the baseline target, with different evidence",
        "scope": "This round", "counterevidence": "One attempt was unscored", "confidence": "tentative"}],
        "seeds": [{"id": "recombine", "sources": sources, "mechanism_a": "Constant rule as a fallback",
                   "mechanism_b": "Distance decision on confident cases", "why_distant": "Fixed versus distance rule",
                   "hypothesis": "A fallback can handle ties in distance", "test": "Compare tie cases under the same split",
                   "falsifier": "Fallback adds errors to the tie cases"}]}
    dump(notes, {**report, "packet_sha256": "0" * 64})
    call("dream_consolidate", "consolidate", state, "--notes", notes, expected=2)
    dump(notes, report)
    pool = Path(call("dream_consolidate", "consolidate", state, "--notes", notes))
    assert "round-one/recombine" in (pool / "dream_pool.md").read_text()
    assert "Both cited approaches" in (wiki / "query_pack.md").read_text()
    assert len(list((wiki / "trials").glob("*.json"))) == 6
    next_round = tmp_path / "next-round"
    call("tree_search", "init", next_round, "--id", "round-two", *init_args)
    next_node = json.loads(call("tree_search", "draft", next_round, "--route", "hybrid",
                               "--change", "Add a fallback for ties", "--seed", "round-one/recombine"))
    assert next_node["hypothesis"] == report["seeds"][0]["hypothesis"]
    spec.write_text("Changed after review", encoding="utf-8")
    call("tree_search", "init", tmp_path / "stale", "--id", "round-three", *init_args, expected=2)


@pytest.fixture
def search(tmp_path, request):
    if os.name != "posix":
        pytest.skip("worktree controller uses POSIX file locks")
    repo, wiki, evaluator, state = [tmp_path / name for name in ("repo", "wiki", "eval", "round")]
    repo.mkdir()
    evaluator.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "ARIS Test")
    git(repo, "config", "user.email", "aris@example.invalid")
    git(repo, "config", "commit.gpgsign", "false")
    (repo / "value").write_text("4")
    git(repo, "add", "value")
    git(repo, "commit", "-qm", "incumbent")
    old = git(repo, "rev-parse", "HEAD")
    call("research_wiki", "init", wiki)
    plan = tmp_path / "probe.json"
    dump(plan, dict(scope="fixed input", inputs=[str(repo / "value")], baselines=[dict(
        id="old", command=[sys.executable, "-c",
            "import json; print(json.dumps(dict(metrics=dict(x=int(open('value').read())), bad_cases=[])))"])]))
    probe = call("data_probe", "--plan", plan, "--wiki", wiki, "--id", "probe", "--cwd", repo)
    spec = tmp_path / "SPEC.md"
    spec.write_text("Compare two commits")
    review = tmp_path / "review.json"
    dump(review, dict(audit_skill="kill-argument", verdict="PASS", review_independence="cross-family",
        acceptance_status="accepted", executor_model="gpt-6", executor_family="openai",
        reviewer_model="claude-opus-5-5", reviewer_family="anthropic", trace_path="fixture",
        audited_input_hashes={spec.name: "sha256:" + sha(spec)}))
    (evaluator / "run.py").write_text(f'''from pathlib import Path
import subprocess, sys
rev, seed, out = sys.argv[1:]
value = subprocess.check_output(["git", "-C", {str(repo)!r}, "show", rev + ":value"])
Path(out).write_text(str(int(value) + int(seed)))
''')
    (evaluator / "eval.py").write_text(
        "import json, sys; print(json.dumps(dict(x=int(open(sys.argv[1]).read()))))")
    dump(evaluator / "evaluation.json", dict(entrypoint="eval.py", protocol="paired fixture",
        baseline={"x": 4}, direction="maximize", primary_metric="x", minimum_improvement=1, timeout_seconds=8,
        confirmation=dict(incumbent=old, seeds=[10, 11, 12], search_seeds=[0], runner="run.py")))
    pin = call("eval_contract", "freeze", evaluator)
    options = getattr(request, "param", [])
    if "--auto-core" in options:
        (tmp_path / ".aris").mkdir()
        dump(tmp_path / ".aris/reviewer.json", dict(backend="claude-code", model="claude-opus-5-5"))
        options = [*options, "--project", tmp_path]
    call("tree_search", "init", state, "--id", "one", "--repo", repo, "--wiki", wiki, "--probe", probe,
         "--spec", spec, "--review", review, "--evaluator", evaluator, "--expect-sha256", pin,
         "--budget", 9, "--session", "initial", "--model", "gpt-6", *options)

    def draft(name, session="initial", expected=0):
        output = call("tree_search", "draft", state, "--route", name, "--session", session,
                      "--hypothesis", "Test a rule", "--change", "Replace value", expected=expected)
        return json.loads(output) if not expected else None

    def submit(node, value, observed=None, tokens=None):
        path = Path(node["worktree"])
        (path / "value").write_text(str(value))
        git(path, "commit", "-qam", "try method", "--allow-empty")
        prediction = tmp_path / (node["node_id"] + ".txt")
        prediction.write_text(str(value if observed is None else observed))
        return json.loads(call("tree_search", "score", state, node["node_id"],
                               "--log", prediction, "--artifact", prediction,
                               *(["--generated-tokens", tokens] if tokens is not None else [])))
    return state, wiki, draft, submit


@pytest.mark.parametrize("true_value,expected", [(5, "confirmed"), (3, "unconfirmed")])
def test_only_paired_records_support_a_stochastic_claim(search, true_value, expected):
    state, wiki, draft, submit = search
    screen = submit(draft("finalist"), true_value, observed=10)
    claim = ("add_claim", wiki, "--slug", "win", "--name", "Win", "--evidence-threshold", 1)
    call("research_wiki", *claim, "--record-revision", screen["revision"])
    call("research_wiki", *claim, "--update-on-exist", "--record-revision", "d" * 40, expected=2)
    call("research_wiki", *claim, "--update-on-exist")
    call("research_wiki", "add_claim", wiki, "--slug", "screen", "--name", "Development result")
    call("research_wiki", "add_claim", wiki, "--slug", "other", "--name", "Wrong revision",
         "--record-revision", "a" * 40)

    def link(trial_path, code, slug="win"):
        trial = load(Path(trial_path))
        return call("research_wiki", "add_edge", wiki, "--type", "supports", "--from", "exp:run",
                    "--to", "claim:" + slug, "--trial-id", trial["trial_id"],
                    "--receipt-sha256", trial["evidence_sha256"], expected=code)

    link(screen["trial"], 2)
    link(screen["trial"], 0, "screen")
    closed = json.loads(call("tree_search", "close", state))
    assert closed["record"]["status"] == expected
    assert closed["record"]["revision"] == screen["revision"]
    assert closed == json.loads(call("tree_search", "close", state))
    assert len(list((state / "confirmation").glob("*/run.log"))) == 6
    link(closed["record"]["trial"], 0 if expected == "confirmed" else 2)
    status = json.loads(call("research_wiki", "claim_status", wiki, "--slug", "win"))
    assert status["settled"] == (expected == "confirmed")
    if expected == "confirmed":
        link(closed["record"]["trial"], 2, "other")
        for name in ("12-incumbent/score.json", "11-candidate/predictions", "pairs.json"):
            path = state / "confirmation" / name
            saved = path.read_bytes()
            path.unlink()
            call("research_wiki", "claim_status", wiki, "--slug", "win", expected=2)
            call("tree_search", "close", state, expected=2)
            path.write_bytes(saved)


def test_stall_transfers_once_then_requires_an_independent_review(search, tmp_path):
    state, wiki, draft, submit = search
    first, second = draft("a"), draft("b")
    submit(first, 1)
    assert load(state / "tree.json")["stale_count"] == 0
    submit(second, 3)
    assert load(state / "tree.json")["stale_count"] == 1
    pending = submit(draft("c"), 4)["handoff"]
    assert pending["action"] == "fresh_executor"
    packet = load(Path(pending["packet"]))
    assert packet["attempts_left"] == 6 and "hypothesis" not in str(packet)
    draft("d", expected=2)
    call("tree_search", "handoff", state, "--session", "initial", "--model", "gpt-6", expected=2)
    call("tree_search", "handoff", state, "--session", "fresh", "--model", "gpt-6")
    draft("d", expected=2)
    pending = submit(draft("d", "fresh"), 2)["handoff"]
    assert pending["action"] == "fresh_review"
    draft("e", "fresh", expected=2)
    review = tmp_path / "architecture.json"
    data = dict(revision=packet["revision"], packet_sha256=pending["sha256"], status="completed",
                session_id="new-review", reviewer_model="claude-opus-5-5", recommendation="Change representation")
    for bad in [dict(session_id="fresh"), dict(reviewer_model="gpt-6"), dict(status="queued"),
                dict(packet_sha256="0" * 64), dict(revision="old")]:
        dump(review, {**data, **bad})
        call("tree_search", "handoff", state, "--review", review, expected=2)
    dump(review, data)
    call("tree_search", "handoff", state, "--review", review)
    assert submit(draft("e", "fresh"), 2)["handoff"]["action"] == "stop"
    draft("f", "fresh", expected=2)
    tree = json.loads(call("tree_search", "close", state))
    assert tree["budget"] == 9 and len(tree["nodes"]) == 5 and len(tree["handoffs"]) == 2
    assert not (state / "confirmation").exists()


def test_wave_efficiency_and_execution_failures(search, tmp_path):
    state, wiki, draft, submit = search
    a, b = draft("a"), draft("b")

    def record(node, tokens, value=None):
        wd = Path(node["worktree"])
        log = tmp_path / (node["node_id"] + ".log")
        log.write_text(str(value) if value is not None else "worker error")
        args = [state, node["node_id"], "--log", log, "--generated-tokens", tokens]
        if value is None:
            return json.loads(call("tree_search", "fail", *args))
        (wd / "value").write_text(str(value))
        git(wd, "commit", "-qam", "score")
        return json.loads(call("tree_search", "score", *args, "--artifact", log))

    assert "wave" not in record(b, 3000, 6)
    wave = record(a, 2000, 5)["wave"]
    assert (wave["gain"], wave["generated_tokens"], wave["gain_per_10k"]) == (2, 5000, 4)
    assert not record(draft("c"), 0)["wave"]["execution_blocked"]
    report = record(draft("d"), 100)
    assert report["wave"]["execution_blocked"] and report["wave"]["gain_per_10k"] == 0
    assert report["handoff"]["action"] == "fresh_executor"
    call("tree_search", "handoff", state, "--session", "new", "--model", "gpt-6")
    reset = submit(draft("e", "new"), 7)
    assert not reset["wave"]["execution_blocked"]
    assert reset["wave"]["generated_tokens"] is reset["wave"]["gain_per_10k"] is None


@pytest.mark.parametrize("search", [["--min-gain-per-10k", 2]], indirect=True)
def test_slow_gain_keeps_the_best_result(search):
    state, wiki, draft, submit = search
    assert submit(draft("a"), 5, tokens=10000)["wave"]["gain_per_10k"] == 1
    assert submit(draft("b"), 6, tokens=10000)["handoff"]["action"] == "fresh_executor"
    assert load(state / "tree.json")["best_score"] == 6


@pytest.mark.parametrize("search", [["--auto-core", "value"]], indirect=True)
def test_automatic_recovery_requires_fresh_evidence(search, tmp_path, monkeypatch):
    state, wiki, draft, submit = search
    fake = tmp_path / "codex"
    fake.write_text(f"""#!/usr/bin/env python3
import sys, json, os
assert '--ephemeral' in sys.argv and 'resume' not in sys.argv
assert 'CODEX_THREAD_ID' not in os.environ
prompt = sys.stdin.read()
assert 'Test a rule' not in prompt and 'Replace value' not in prompt
assert '"value": "4"' in prompt
answer = dict(recommendation='Try a new representation',test='Compare paired results',
              candidate='new code',reviewed={{'value': '4'}})
mode = os.getenv('BAD_REPLY')
if mode == 'partial': answer['reviewed']={{}}
if mode == 'blank': answer['candidate']='  '
if mode == 'crash': sys.exit(1)
print(json.dumps(dict(type='thread.started',thread_id=os.getenv('IDENTITY','new'))))
print(json.dumps(dict(type='item.completed',item=dict(type='agent_message',text=json.dumps(answer)))))
print(json.dumps(dict(type='turn.completed',usage=dict(input_tokens=300,output_tokens=None if mode == "no-usage" else 23,reasoning_output_tokens=9))))
""")
    fake.chmod(0o755)
    monkeypatch.setenv("ARIS_CODEX_BIN", str(fake))
    monkeypatch.setenv("CODEX_THREAD_ID", "initial")
    submit(draft("a"), 3)
    b = draft("b")
    monkeypatch.setenv("IDENTITY", "initial")
    wd = Path(b["worktree"])
    (wd / "value").write_text("2")
    git(wd, "commit", "-qam", "test")
    call("tree_search", "score", state, b["node_id"], "--artifact", wd / "value",
         "--log", wd / "value", expected=2)
    assert load(state / "tree.json")["handoff"]["action"] == "fresh_executor"
    draft("blocked", expected=2)
    monkeypatch.delenv("IDENTITY")
    for mode in ("partial", "blank", "crash", "no-usage"):
        monkeypatch.setenv("BAD_REPLY", mode)
        call("tree_search", "recover", state, expected=2)
    monkeypatch.delenv("BAD_REPLY")
    out = json.loads(call("tree_search", "recover", state))
    assert out["session"] == "new" and out["generated_tokens"] == 23
    assert out["trace_sha256"] == sha(Path(out["trace"]))
    draft("blocked", expected=2)
    trace = Path(out["trace"])
    original = trace.read_bytes()
    trace.write_text("{}")
    draft("tampered", "new", expected=2)
    trace.write_bytes(original)
    wave = submit(draft("recovered", "new"), 5, tokens=0)["wave"]
    assert wave["gain"] == 1 and wave["generated_tokens"] == 23
    trace.unlink()
    call("tree_search", "close", state, expected=2)
