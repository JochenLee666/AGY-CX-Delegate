# Cross-Session Handoff Template

Use this template when a long orchestrator conversation approaches context compaction or the user wants to continue cleanly in a fresh Antigravity window. Save under your project's docs/handoffs folder (e.g., `docs/handoffs/<project>.md` and archive superseded versions under `docs/handoffs/_archive/`).

```markdown
# Project Handoff — <Project Name> (<YYYY-MM-DD>)

## 1. Workspace & Runtime
- Workspace path: `<abs_path>`
- Reference repo(s) (if any): `<abs_path>`
- Local service / preview URL: `<http://127.0.0.1:PORT>`
- Build & local deploy command: `<exact command>`

## 2. Active Codex Threads
| Feature / Scope | Codex Thread ID | Working Dir | Status | Notes |
| :--- | :--- | :--- | :--- | :--- |
| `<feature name>` | `<uuid>` | `<path>` | Active / Done | `<what this thread owns>` |

*(Refresh via `python "<skill_dir>/scripts/codex_worker.py" threads --cwd "<workspace>"`.)*

## 3. Hard Guardrails & Don't-Touch Rules
- Protected files / configs: `<e.g., TODO.md, ~/.codex/config.toml>`
- Live / prod resources never to touch: `<e.g., prod container/DB>`
- Security & business invariants: `<e.g., field whitelists, permission boundaries>`

## 4. Isolated Test & Verification Commands
- Backend / unit suite: `<command + isolated DB/port + teardown command>`
- Frontend / typecheck / build: `<command>`
- Live smoke verification: `<healthcheck / key endpoint / data check>`

## 5. Current State & Next Steps
- Completed & verified:
  - `<item 1 + verified counts>`
- Pending / next priorities:
  - `<item 1>`
```

## Quick Start Prompt for a New Antigravity Window

```text
请先完整阅读交接文档：<handoff_path>
接下来使用 `agy-cx-delegate` 进入统筹模式：我只给你提需求、看结果和验收，你负责先摸底定边界、写工程规格派给 Codex、独立审码打回返工、独立复测验证后用大白话汇报我。
读完回复“已就位，可以发任务”。
```
