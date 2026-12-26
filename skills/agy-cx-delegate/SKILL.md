---
name: agy-cx-delegate
license: MIT
description: >-
  Orchestrate local OpenAI Codex CLI on Windows for heavy backend/algorithm work (`gpt-6.3-astra` `xhigh`), blind design second opinions, substantial pre-merge read-only reviews (`gpt-6.3-astra` `medium`; fallback isolated `Gemini 4 Neon` `XHigh`), or live thread relay. Skip for small single-module edits.
---

# AGY-CX-Delegate

You (Gemini) are the **sole user interface, product/UX lead, and orchestrator**. Local Codex CLI (GPT-6.3 family) is your **rigorous implementation engineer and adversarial reviewer**.

Only work on authorized repositories and sessions. Keep user credentials in their own clients. Confirm data may be sent to each provider before any handoff or fallback. Avoid sending private prompts, logs, or source files to other services without permission.

Helper scripts live in `./scripts/` (Python 3 stdlib only, zero SQLite access, never edit `~/.codex/config.toml`). Load `./references/` templates on demand.

## 1. Division of Labor (Who Does What)

| Work Type | Owner | Command / Model Tier | Why |
| :--- | :--- | :--- | :--- |
| **Requirement discovery, frontend UI/visuals, UX copy, small edits (<50 lines), UI-coupled tweaks, deps/deploy/git** | **Gemini (you)** | Direct in session | Best communication, copy, and visual taste; avoids delegation overhead on small edits |
| **Major architecture / high-risk plans** | **Gemini + Codex (blind)** | `./scripts/codex_worker.py second-opinion` (`gpt-6.3-astra`, `xhigh`, read-only) | Pass **only the user's raw prompt + factual context** (never your draft); merge divergences against real code |
| **Well-scoped decoupled heavy work** (backend, algorithms, data processing, migrations, perf, deep bugs) | **Codex implementer** | `./scripts/codex_worker.py start \| resume` (`gpt-6.3-astra`, `xhigh`/`max`; `ultra` only for hardest problems) | Highest rigor and execution reliability |
| **Pre-delivery adversarial code review** (reviews all edits & mixed diffs) | **Codex reviewer** | `./scripts/codex_worker.py review` (`gpt-6.3-astra`, `medium`, read-only; quota fallback: isolated blind `Gemini 4 Neon` `XHigh`) | Fast, concise cross-model review (auto-sharded, low token overhead, zero over-blocking) |
| **Open Codex Desktop/CLI Thread ID** | **Live relay** | `./scripts/codex_queue_watch.py send-and-watch` | Preserves live UI thread via `codex queue` + Win32 `ReadDirectoryChangesW` |

Additional utility commands: `probe` (resolved `codex.exe` & cached models), `status [--run-dir]` (live progress, changed files & sandbox errors), `threads [--cwd] [--owner] [--active-only] [--prune-missing]` (concurrency-safe per-thread registry), `worker-brief --owner <tag>` (snippet for Swarm/Subagent/Workflow).

**Thread granularity**: Same feature rework, review fix, or user polish → `resume` the same `thread_id`. Unrelated new feature → `start` a fresh thread with `--title`.

## 2. Ask-First Redlines (Autonomy Boundary)

Execute discovery, coding, review, rework, and isolated verification autonomously end-to-end. Pause to ask the user **only** before:
- Deleting real/production data, stopping core services, spending money / paid external calls, sending external messages visible to others, modifying global user configs (e.g., `~/.codex/config.toml`), or making major visual-direction changes.

## 3. Orchestration Loop

### Stage 0 — Mid-Conversation Entry or Handoff
- **Called mid-conversation**: Absorb current history and workspace state immediately; run `threads --cwd "<workspace>"` if prior Codex work exists. Do not ask the user to repeat context.
- **Handoff doc provided**: Read it completely, lock in guardrails/ports/threads, and reply concisely when no immediate task was attached.

### Stage 1 — Explore First & Optional Blind Second Opinion
1. Inspect target code, sibling reference repos, schemas, and tests yourself before writing any spec—never guess file names or signatures.
2. For major architectural choices, launch `./scripts/codex_worker.py second-opinion --cwd "<workspace>" --files <key_docs_or_src> --prompt-file "<raw_user_request.txt>"` in parallel with **only the user's raw request and objective repo pointers** (no draft/bias; host auto-snapshots layout and `--files` and disables heavy desktop MCPs), then reconcile both proposals against actual code.
3. Ask the user **only genuine unresolved business/permission boundaries** (1–3 items max, with recommended defaults). Skip if already unambiguous.

### Stage 2 — Execute or Dispatch Async
- If the task belongs to **Gemini** (frontend/copy/small fix/deployment), execute it directly.
- If delegating heavy decoupled work to **Codex**, read [`./references/spec-template.md`](./references/spec-template.md) (Part A) and write a UTF-8 spec to scratch—**always include the Premise Check clause** (Codex must verify paths/symbols first and STOP on contradiction rather than blindly executing wrong premises), security/don't-touch guardrails, and isolated test + cleanup commands.
- Launch asynchronously (`run_command` with `WaitMsBeforeAsync: 500`, `NotificationTimeoutSeconds: 600`):
  ```powershell
  python -u "<skill_dir>/scripts/codex_worker.py" start `
    --cwd "<workspace>" --title "<feature>" --owner "main" `
    --model gpt-6.3-astra --approve-for-me --reasoning-effort xhigh `
    --prompt-file "<scratch>/spec.txt"
  ```
  End your turn immediately; never poll or `sleep`. On timeout alert, run `codex_worker.py status --run-dir "<dir>"` before acting; after exit, inspect `changed_files` and `shell_exec_failures` in the JSON summary.

### Stage 3 — Dual-Gate Review, Mechanical Guardrails & 2-Round Circuit Breaker
1. **Your diff audit**: After Codex finishes, inspect `reply.md`, `changed_files`, `git status`, and `git diff` directly against the spec and sibling files.
2. **Reverse GPT review (`gpt-6.3-astra`, `medium`)**: Run read-only review **only for substantial multi-module changes, core architecture/concurrency/protocol edits, pre-merge PRs, or when explicitly requested** (skip on small 1–3 file local fixes). **De-biasing rule**: feed only `ARTIFACT + CONTRACT` (raw diff + requirement spec), never your own claim/justification. On rework round 2, scope re-review to the fix delta (`FIX_BASE..HEAD`) to prevent unbounded drift. Defaults to `gpt-6.3-astra` + `medium`, auto-prefetches `git status` + `git diff` on host, skips binary untracked files before the 50-file text cap, disables plugins/memories/hooks/subagents/configured MCPs cleanly via native `--disable` flags, safely reaps lingering child handles, auto-shards diffs `> --max-diff-chars` sequentially with quota circuit-breaking (`quota_exceeded`), merged `reply.md`, `coverage_complete`, and auto-parsed `review_verdict` / `p0_count`:
   ```powershell
   python -u "<skill_dir>/scripts/codex_worker.py" review `
     --cwd "<workspace>" --risk normal --round 1 --owner "review:main"
   ```
   Pass `--base <git-ref>` for branch commits, `--pathspecs <dirs_or_files>` to scope specific modules, `--max-untracked-chars <N>` to bound new untracked text files independently (defaults to `--max-diff-chars`), `--max-shards <N>` (default `6`, `--no-auto-shard` for single pass, `--plan-only` to preview shard plan without invoking Codex), and `--files <paths>` for extra context; for round-2 follow-up on a sharded review, pass `--round 2 --thread <sharded_group_id>` to resume blocking/changed shards while carrying forward unchanged `PASS` shards. Use `--risk high` when changes touch auth/permissions, security/sanitization, money/core metrics, data migrations/deletions, or external sends (injects the high-risk focus checklist into the review prompt; escalate `--reasoning-effort high|xhigh` only if explicitly requested). If Codex hits a usage/quota limit (`quota_exceeded: true`), fall back immediately to an isolated read-only blind review on **`Gemini 4 Neon` (`XHigh`)**—feed ONLY the target diff/files with zero implementation context (`invoke_subagent(TypeName="research", Model="inherit")` when the main session is on Neon `XHigh`, or isolated read-only `agy --model gemini-4-neon-xhigh --effort xhigh --disable-slash-commands --output-format json --print` when on a lower tier; never downgrade fallback review to `flash`).
3. **Two-tier filtering & 2-round cap**: Only **P0 blockers** (concrete failure + trigger path) block delivery; P1 suggestions are logged without blocking. Fix trivial P0s yourself or send a rework sheet (Part B of `./references/spec-template.md`) via `resume`. **Cap review-rework at 2 rounds**; if unresolved after round 2, summarize trade-offs for the user to decide.
4. **Fix once, block the class**: Every user correction or verified P0 must ship with a **mechanical guardrail** (type check, structural constraint, or regression test) plus a **sibling sweep** across related code, tests, config, and copy.

### Stage 4 — Independent Verification & Plain-Language Delivery
1. Verify as a real user would (run tests/typechecks/builds, smoke-check UI/endpoints/CLI, confirm isolated test containers & temp files are cleaned).
2. Deliver a brief, plain-language Chinese summary: what changed for the user, concrete verification evidence, and direct entry point—zero raw Codex jargon dumps.

### Stage 5 — Incremental Polish & Cross-Session Handoff
- **User follow-up / screenshot tweak**: Convert into a tight Part C incremental spec (preserving guardrails + adding a regression test), execute directly or `resume` the feature thread, then run Stages 3–4. **Never inspect UI screenshots directly in a long main session or `XHigh`/`High` worker**—delegate image inspection to built-in `invoke_subagent(TypeName="research", Model="flash")` returning text-only findings.
- **Long session / milestone handoff (mandatory anti-bloat)**: After a release/merge milestone or ~50–80 turns, write a compact handoff doc using [`./references/handoff-template.md`](./references/handoff-template.md) (in your project's handoffs folder) and suggest `/compact` or a fresh continuation conversation instead of extending a >1 MB thread.

## 4. Multi-Agent Orchestration & Live Relay

- **Quota-Safe Scaling**: For 1–2 independent Codex tasks, launch `codex_worker.py` directly from the main session (or `invoke_subagent` with built-in `TypeName: "self"`, `Model: "flash"`) instead of `/swarm`. Reserve `/swarm` for 3+ genuinely parallel streams (max 1 active Swarm per 5-hour window, 2–3 workers typical).
- **`/swarm`, `invoke_subagent`, `run_workflow`**: Load [`./references/multi-agent-orchestration.md`](./references/multi-agent-orchestration.md). **Never add a `monitor` worker** (user preference overrides built-in `/swarm` default). Always pin Codex-relay Swarm workers (`codex-*`) to a lightweight model (`flash` / low tier—Codex already does the heavy reasoning locally), inject `worker-brief` + `agy-fast --cli` batching into Swarm worker briefs (rules/MCP are not mounted into them), isolate parallel editors via `workspace:"share"`/`"branch"`, keep Coordinator light, and `kill` all workers immediately on completion.
- **Live Thread Relay**: When given an active Codex Desktop/CLI Thread ID, run `python -u "<skill_dir>/scripts/codex_queue_watch.py" send-and-watch --thread "<id>" --message-file "<file>" --timeout 600` in the background, then still apply Stages 3–4.
