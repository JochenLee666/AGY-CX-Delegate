---
name: codex-delegate
description: >-
  Delegate coding, document analysis, architecture, or debugging work to local OpenAI Codex CLI on Windows while acting as the user's single entry/exit point. Use when the user asks to hand a task to Codex, start/resume a background Codex session (`codex exec` / `codex exec resume`), or steer an existing Codex Desktop/CLI conversation by Thread ID (`codex queue` + Win32 `ReadDirectoryChangesW` rollout watch).
---

# Codex Delegate (Windows)

Use local Codex CLI as an asynchronous worker while keeping full ownership of briefing, model/effort routing, quality review, and human-readable delivery to the user.

All helper scripts live next to this file in `./scripts/` and require only Python 3 standard library (no third-party packages, no SQLite access, no edits to `~/.codex/config.toml`).

## 1. Choose the Dispatch Mode

| Situation | Mode | Script |
| :--- | :--- | :--- |
| User wants you to handle Codex end-to-end (no Thread ID given) | **Managed session** (`codex exec` / `exec resume`) | `./scripts/codex_worker.py` |
| User provides an existing Codex Desktop/CLI **Thread ID** to preserve and steer in place | **Live relay** (`codex queue` + Win32 `ReadDirectoryChangesW`) | `./scripts/codex_queue_watch.py` |

Run `./scripts/codex_worker.py probe` first if you need to inspect the auto-resolved `codex.exe` binary or currently available models in `~/.codex/models_cache.json`.

## 2. Model & Reasoning Policy

Autonomously select model and reasoning effort per task via CLI overrides (`--model`, `--reasoning-effort`), leaving `~/.codex/config.toml` untouched:

- **Default effort**: `xhigh` for routine implementation, analysis, or follow-ups; `max` for substantial multi-file design or coding.
- **Escalation**: Upgrade to `ultra` only for genuinely hard architecture decisions, deep root-cause debugging, or high-stakes analysis.
- **Model selection**: Choose from local cached models reported by `probe` based on task complexity and speed trade-offs.

## 3. Managed Session Workflow (`codex_worker.py`)

1. **Write a crisp task brief** to a UTF-8 file in the current conversation's scratch directory (avoids Windows shell quoting/encoding bugs). Specify: exact target inputs, workspace/subdirectory rules, concrete deliverables, verification steps, and environment hints (e.g. installed Python packages).
2. **Start a new Codex session in the background** (`run_command` with `WaitMsBeforeAsync: 500`, `NotificationTimeoutSeconds: 600`):
   ```powershell
   python -u "<skill_dir>/scripts/codex_worker.py" start `
     --cwd "<target_workspace>" `
     --approve-for-me `
     --reasoning-effort xhigh `
     --prompt-file "<scratch>/turn1_prompt.txt" `
     --run-dir "<scratch>/codex_turn1"
   ```
   - Use `--sandbox read-only` instead of `--approve-for-me` for strictly read-only audits.
   - Pass `--model <slug>` when overriding the default model.
   - `--skip-git-repo-check` is always enabled so non-git directories work cleanly.
3. **Wait asynchronously**: End your turn after launching. Do **not** poll or `sleep`; Antigravity wakes you automatically when the background task finishes.
   - If the `NotificationTimeoutSeconds` alert fires before completion, inspect `<run-dir>/events.jsonl` tail and mtime. If Codex is actively making progress, report a brief status update and keep waiting.
4. **Record `thread_id` and continue multi-turn work** on the same thread whenever follow-ups arrive:
   ```powershell
   python -u "<skill_dir>/scripts/codex_worker.py" resume `
     --thread "<thread_id>" `
     --cwd "<target_workspace>" `
     --approve-for-me `
     --reasoning-effort xhigh `
     --prompt-file "<scratch>/turn2_prompt.txt" `
     --run-dir "<scratch>/codex_turn2"
   ```

## 4. Live Session Relay Workflow (`codex_queue_watch.py`)

Use when steering a thread already open in Codex Desktop or CLI via its UUID `<thread_id>`:

1. **Write the message** to `<scratch>/queue_msg.txt` (or pass `--message` directly for short one-liners).
2. **Launch atomic arm-queue-watch in the background** (`WaitMsBeforeAsync: 500`, `NotificationTimeoutSeconds: 300`):
   ```powershell
   python -u "<skill_dir>/scripts/codex_queue_watch.py" send-and-watch `
     --thread "<thread_id>" `
     --message-file "<scratch>/queue_msg.txt" `
     --timeout 600
   ```
   - The script resolves `~/.codex/sessions/**/rollout-*-<thread_id>.jsonl`, records the current byte offset, arms a native Win32 `ReadDirectoryChangesW` kernel watch (`OVERLAPPED` + `WaitForSingleObject`), executes `codex queue --thread <thread_id> --message ...`, and blocks in the kernel until `event_msg:task_complete` (or `turn_aborted`) is appended.
   - Add `--resume` if the target thread may be idle on a local daemon rather than open in the UI.
   - Pure kernel blocking (`--probe-ms 0`) is the default; Codex flushes rollout metadata per write on NTFS so wakeups fire immediately without polling.
3. **Wait asynchronously**: End your turn and let the background completion notification wake you with `last_agent_message` in stdout JSON.

## 5. Review & Delivery Gate (Mandatory)

Completion is **not** forwarding raw Codex output. Before replying to the user:

1. Read `<run-dir>/reply.md` (or stdout JSON `last_agent_message` in relay mode) **and** inspect the key files Codex actually created or modified.
2. Verify no stray temporary files were left in workspace roots and that claims match on-disk deliverables.
3. Translate dense, jargon-heavy, or overly formal Codex prose into clear, concise, decision-ready language for the user, linking created/modified files and highlighting only concrete next decisions.
