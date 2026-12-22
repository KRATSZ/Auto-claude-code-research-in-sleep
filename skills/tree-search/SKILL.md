---
name: tree-search
description: Explore measurable research candidates in separate Git worktrees with Draft, Improve, and Debug. Keep a bounded solution tree and score every attempt with eval-contract.
---

# Bounded research tree

Use the topic's real baseline probe and reviewed `SPEC.md`. The `kill-argument` SPEC review must PASS under the actual cross-family reviewer route. Freeze scoring with [eval-contract](../eval-contract/SKILL.md) before candidate coding. Resolve `ARIS_TOOLS` as described there.

Run the controller on macOS or Linux. Use a single controller and keep the evaluator, wiki, state, and evidence in controller custody. Keep a separate held-out split and an overall attempt and compute budget. Worktrees isolate Git edits; use a separate execution identity when candidate code can write controller files.

```sh
python3 "$ARIS_TOOLS/tree_search.py" init "$ROUND" --id "$ROUND_ID" --repo "$REPO" \
  --wiki "$WIKI" --probe "$PROBE_JSON" --spec "$SPEC" --review "$KILL_ARGUMENT_JSON" \
  --evaluator "$EVALUATOR" --expect-sha256 "$PIN" --budget "$N_ATTEMPTS" \
  --session "$SESSION_ID" --model "$EXECUTOR_MODEL"
```

Allocate **3–5 distinct technical routes** from the same root with `draft "$ROUND" --route ... --hypothesis ... --change ...`. A new route changes the mechanism, representation, or algorithm family. Reserve slots for exploratory Drafts before spending the budget on improvements. Extend the strongest scored node using `improve "$ROUND" --hypothesis ... --change ...`. Use `debug "$ROUND" --parent NODE --hypothesis ... --change ...` for an observed failure with a plausible focused repair. Earlier branches remain addressable by node and commit. All three operators consume one attempt.

Use the returned worktree for candidate code. Independent runs can execute in parallel within the user-approved compute budget. Commit each change, then pass the log and data-only output to the controller using `score "$ROUND" NODE --artifact ... --log ...`. Use `fail "$ROUND" NODE --log ...` for executions without a prediction artifact. Indicate `--cause-status confirmed` only with supporting evidence. Keep logs and evaluation artifacts outside candidate worktrees. Result recording invokes the frozen scorer and the same Research Wiki ledger used by eval-contract.

`status "$ROUND"` shows parent, branch, score, status and original budget. `resume "$ROUND" NODE` recovers an interrupted worktree allocation without using another slot. For an interrupted score handoff, repeat the original submission with the same files and annotations. After all attempts finish, `close "$ROUND"` locks the best commit. With a [pre-approved confirmation plan](../eval-contract/SKILL.md#confirm-a-record) it runs the paired comparison only for an improving leader that passes the development threshold. Check `record.status` and the evidence before making a record claim. Keep final held-out testing separate. Then invoke [dream-consolidate](../dream-consolidate/SKILL.md).

Start a fresh round for the next cycle. To use a seed, add `--seed OLD_ROUND/SEED_ID` when drafting and review its hypothesis, cheapest test and falsifier first. The seed enters the trial as a hypothesis; its parent branches carry their own recorded scores.

## Stalled search

Use the actual host session on init and on every allocation (`--session`,
or the host's `CODEX_THREAD_ID` or `CLAUDE_CODE_SESSION_ID`). Finish all
members of a batch before starting the next one. Follow [stall recovery](../shared-references/external-cadence.md#experiment-stalls).

On `score` and `fail`, pass `--generated-tokens N` for additional output tokens
only (include reasoning once, exclude input and cache). Use 0 for a fixed script
and omit unknown usage. Each finished batch reports best-score gain per 10,000
generated tokens, or null for missing or zero usage. Improvement resets the
stall count. An optional `init --min-gain-per-10k X` counts slower measured
gains as stalls while keeping the best result. After two batches of execution
failures, `execution_blocked` flags a shell, tool or model check.

**Automatic Codex handoff.** Within an approved model budget, append
`--project "$PROJECT" --auto-core train.py --auto-core model.py` to init,
listing every approved core file relative to the Git root. Configure a Claude
Code reviewer in `$PROJECT/.aris/reviewer.json`.
Use only a shareable SPEC, sources, route names and optional `--failed-case ID`
values. After two stalls a clean Codex process proposes a change. After three,
a fresh Claude review of the full pinned files precedes a new Codex proposal.
Verify `recovery.proposal`, apply only validated changes and allocate with
`--session` set to `recovery.session`. The next batch includes these calls
automatically. Missing scope or failed calls leave a pending handoff. Inspect
`status "$ROUND"` and use `recover "$ROUND"` to retry within budget.
Four stalls stop either mode. Never execute returned commands blindly.

**Manual handoff** applies without `--auto-core`. Read `handoff` after
`score` or `fail` and on resume.

* Two stalled batches trigger `fresh_executor`. End the old executor's turn.
  Start a clean host session from the saved packet and pinned files only.
  Have that session run `handoff "$ROUND" --session "$NEW_ID" --model "$MODEL"`
  with `tree_search.py`. Never resume a compacted conversation as the new executor.
* Three trigger `fresh_review`. Start a new independent cross-family review.
  Provide the complete core code at the packet revision and the failure cases.
  Verify the actual review scope, session and model against its trace. Supply
  the completed result with `handoff "$ROUND" --review "$REVIEW_JSON"`.
  The JSON object requires `session_id`, `reviewer_model`, `status` set to
  `completed`, `packet_sha256` from the pending handoff, `revision` from the
  packet and a concrete structural `recommendation` with a decisive test.
* Four trigger `stop`. Close the round. Stop sooner if the budget runs out.

The host launches sessions and validates their identities. The controller
blocks new allocations until the required handoff succeeds. If a launch or
review is unavailable, leave it pending or close the round within budget.
