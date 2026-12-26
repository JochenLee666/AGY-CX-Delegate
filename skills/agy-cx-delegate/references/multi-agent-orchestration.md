# Multi-Agent Orchestration Blueprints (`/swarm`, `invoke_subagent`, `run_workflow`)

Load this reference when scaling Codex delegation beyond a single sequential orchestrator session.

All three patterns rely on two concurrency guarantees built into `../scripts/codex_worker.py`:
1. **Per-thread lock-free registry**: Each `thread_id` writes to its own `<skill_root>/.state/threads/<thread_id>.json`, eliminating cross-worker write races on Windows. Filter later via `threads --owner <prefix>`.
2. **Auto-isolated `--run-dir`**: Omitting `--run-dir` allocates a unique `%TEMP%\agy-cx-delegate\<stamp>-<owner>-<pid>-<rand>` folder so parallel workers never clobber `events.jsonl` or `reply.md`.

---

## Choosing the Right Orchestrator

| Pattern | Best For | Workspace Isolation & Model Tier |
| :--- | :--- | :--- |
| **Direct async `codex_worker.py`** | 1–2 decoupled Codex tasks (default cheapest path—avoids Swarm coordinator/board/monitor overhead) | Main Default agent (`High`/`Medium`); zero extra Gemini workers |
| **`invoke_subagent`** (`self`, `Model: "flash"`) | Offloading 1–2 independent Codex-driving streams so multi-round rework does not clutter main context | Parallel editors: `Workspace:"share"` or `"branch"`; use `Model: "flash"` for thin Codex relays |
| **`/swarm`** | Large tasks splitting into **3+ genuinely independent workstreams** needing a shared board (max 1 active Swarm per 5h window, 2–3 workers typical) | Authors: `workspace:"share"` or `"branch"`; Verifiers: `inherit`; **never add `monitor`; pin `codex-*` relay workers to `flash`/low tier** |
| **`run_workflow`** | Programmatic fan-out/fan-in pipelines or deterministic code-driven `Codex implement → Gemini JSON-schema review → auto-resume rework` loops | `workspace="branch"` for parallel agent editors, or isolated git worktrees / `--worktree` for direct subprocess Codex runs |

---

## Pattern A — `/swarm` Heterogeneous Swarm (Gemini Coordinator + Codex Workers + Gemini Verifier)

**Quota & Anti-Bloat Hard Rules (MANDATORY)**:
1. **No concurrent Swarms & NO `monitor`**: Never run two Swarms across projects in the same 5-hour quota window; skip `/swarm` altogether for 1–2 small tasks. **Never spawn a `monitor` worker** (user rule overrides the built-in `/swarm` default to prevent idle polling drain).
2. **Tiered worker models (do NOT inherit `XHigh`/`High` blindly)**: Explicitly pass a lightweight `model` (check `swarm{action:"models"}` for available `flash`/low tier) when adding **`codex-*` relay workers**. Local Codex (`gpt-6.3-astra`) already performs the deep engineering reasoning—running a Gemini `XHigh` wrapper solely to invoke `codex_worker.py` wastes quota without improving code quality. Reserve `High`/`Medium` only for the Coordinator or pure-Gemini complex verifiers.
3. **Batching & Visual Isolation inside workers**: Because Antigravity does not mount MCP/rules into Swarm workers, include exact `agy-fast --cli` commands (`node "$HOME/.gemini/config/plugins/agy-fast/dist/mcp-server.mjs" --cli ...`, if `agy-fast` is installed) in each worker's brief so workers do not degrade into 30–70 serial `read_file`/`edit_file` turns. Never let `High`/`XHigh` workers read `.png`/`.jpg` screenshots directly—delegate screenshot inspection to a `flash` `research` subagent returning text-only findings.
4. **Immediate teardown**: Once deliverables land, `kill` **every** worker so no idle process remains.

**Core rule**: In `/swarm`, the Coordinator stays light and **never runs `codex_worker.py` itself**. Spawn `codex-*` workers (pinned to `flash`/low tier) to drive Codex, and pair them with Gemini `verifier` workers.

1. **Generate the exact worker snippet** (critical because Antigravity does **not** mount global rules/MCP into Swarm workers, and workers start cold):
   ```powershell
   python "<skill_dir>/scripts/codex_worker.py" worker-brief --owner "swarm:backend" --title "Audit backend" --reasoning-effort xhigh
   ```
2. **Spawn isolated `codex-*` author workers + shared `verifier` worker**:
   - Give each concurrent coding worker `workspace: "share"` (or `"branch"` for full clone isolation), non-overlapping file ownership, and a **lightweight `model`** (`flash`/low tier).
   - Paste the `worker-brief` output + `agy-fast --cli` snippet + your concrete spec into each worker's `brief`.
   - Keep `verifier` on `workspace: "inherit"` (or inspect each worker's branch/diff directly); offload any screenshot checks to a `flash` `research` subagent.
3. **Board handoff & rework loop**:
   - `codex-backend` runs `codex_worker.py start --cwd <its_own_cwd> --owner "swarm:backend" ...`, inspects diff, runs tests, commits on its share branch, and posts `@verifier [done] <summary> (thread_id=<uuid>, branch=<name>)`.
   - `verifier` audits the diff and runs independent checks. If defects exist, `verifier` posts `@codex-backend fix: <numbered defect list>` referencing the post `#seq`.
   - `codex-backend` invokes `codex_worker.py resume --thread <uuid> ...` to fix and repost `[done]`.
4. **Land and kill ALL workers**: Merge/cherry-pick each `share`/`branch` worker's commits into the primary working copy before calling `swarm{action:"kill"}` on every worker (killing deletes isolated workspaces).

---

## Pattern B — `invoke_subagent` Feature Delegation

Use `invoke_subagent` strictly with built-in `TypeName: "self"` (never `define_subagent` or custom plugin agents, which incur higher quota rates; never `research`, which is read-only). For thin Codex-driving delegation, pass `Model: "flash"` so the wrapper stays cheap while Codex does the heavy engineering:

- Set `Workspace: "share"` or `"branch"` whenever two subagents edit code concurrently.
- Include in the subagent `Prompt`:
  1. The path to `agy-cx-delegate` `SKILL.md` (or the output of `codex_worker.py worker-brief --owner "subagent:<role>"`).
  2. Exact scope, guardrails, and isolated test requirements (plus instruction to offload any image inspection to `research` with `Model: "flash"`).
  3. Completion contract: run Stages 2–4 autonomously (including up to 2 internal diff-review/rework rounds) and return only a concise plain-language summary with `thread_id`, modified files, and independent verification evidence.

---

## Pattern C — `run_workflow` Programmatic Implement-Review-Rework Pipeline

`run_workflow` executes in local Python 3, so you can drive `codex_worker.py` directly via `asyncio.create_subprocess_exec` while using `await agent(..., schema=...)` for strict JSON-schema Gemini code review.

> **Permission rule**: `run_workflow` cannot prompt for interactive approvals—always pass `--approve-for-me` (or `--sandbox read-only` for audits).

```python
import asyncio, json, os, sys, tempfile

WORKER = os.path.expanduser(r"~/.gemini/config/skills/agy-cx-delegate/scripts/codex_worker.py")
CWD = WORKSPACES[0]

REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "passed": {"type": "boolean"},
        "summary": {"type": "string"},
        "issues": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["passed", "summary", "issues"],
}

async def run_codex_turn(mode, prompt_text, *, title=None, thread_id=None, effort="xhigh"):
    fd, pfile = tempfile.mkstemp(prefix="wf_codex_", suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(prompt_text)
    cmd = [sys.executable, "-u", WORKER, mode, "--cwd", CWD, "--owner", "workflow",
           "--approve-for-me", "--reasoning-effort", effort, "--prompt-file", pfile]
    if title and mode == "start":
        cmd += ["--title", title]
    if thread_id and mode == "resume":
        cmd += ["--thread", thread_id]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    out, err = await proc.communicate()
    os.remove(pfile)
    if proc.returncode != 0:
        raise RuntimeError(f"codex_worker failed ({proc.returncode}): {err.decode('utf-8', 'replace')}")
    return json.loads(out.decode("utf-8"))

phase("Codex Implement")
res = await run_codex_turn("start", args["spec"], title=args.get("title", "workflow-task"), effort="xhigh")
tid = res["thread_id"]
log(f"Started Codex thread {tid} in {res['elapsed_sec']}s")

phase("Gemini Independent Review & Auto-Rework")
for round_idx in range(1, 3):
    review = await agent(
        f"Independently inspect git status, git diff, and {res['out_file']} against the spec:\n"
        f"{args['spec']}\nRun relevant tests. Return passed=true only if zero defects remain.",
        schema=REVIEW_SCHEMA,
        role=f"Review round {round_idx}",
    )
    log(f"Review #{round_idx}: passed={review['passed']} — {review['summary']}")
    if review["passed"]:
        break
    rework = "Fix these independent review findings and add regression tests:\n" + "\n".join(
        f"{i+1}. {item}" for i, item in enumerate(review["issues"])
    )
    res = await run_codex_turn("resume", rework, thread_id=tid, effort="xhigh")

print(json.dumps({"thread_id": tid, "passed": review["passed"], "summary": review["summary"]}, ensure_ascii=False))
```

For multi-module fan-out inside `run_workflow`, either:
- Combine `asyncio.gather(...)` over independent modules using separate git worktrees (`--cwd <worktree>` or `--worktree`), OR
- Use `await parallel(items, lambda item: agent(..., workspace="branch", role=...))` where each Gemini workflow agent drives its own `codex_worker.py` inside its isolated branch workspace.
- For zero-LLM-overhead automated review gates inside `run_workflow`, invoke `codex_worker.py review --base <ref>` via subprocess (auto-shards diffs `> 90KB` sequentially; add `--plan-only` to inspect the shard plan first) and branch directly on its stdout JSON fields `review_verdict == "PASS"`, `p0_count == 0`, and `coverage_complete is True` (with `prefetch["unreviewed_files"]` for any `--max-shards` overflow, and `quota_exceeded is True` to trigger the isolated blind `Gemini 4 Neon` `XHigh` fallback).
