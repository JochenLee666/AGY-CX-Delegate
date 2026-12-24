#!/usr/bin/env python3
"""Managed OpenAI Codex CLI launcher (`start`, `resume`, `probe`) for Windows.

Zero third-party dependencies. Auto-discovers the newest local Codex Desktop
`codex.exe` (falling back to VS Code extension or PATH), feeds UTF-8 prompts via
stdin, isolates per-call `-m` / `-c model_reasoning_effort` overrides without
touching `~/.codex/config.toml`, and emits a compact JSON summary to stdout.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
from typing import Any


def _version_key(path: str) -> tuple[tuple[int, ...], float]:
    nums = tuple(int(n) for n in re.findall(r"\d+", os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(path))))))
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = 0.0
    return (nums, mtime)


def resolve_codex_exe(explicit: str | None = None) -> str:
    if explicit:
        if os.path.isfile(explicit):
            return explicit
        raise FileNotFoundError(f"Explicit --codex-exe not found: {explicit}")

    env_exe = os.environ.get("CODEX_EXE")
    if env_exe and os.path.isfile(env_exe):
        return env_exe

    # 1. Prefer Codex Desktop MSIX bundled binary (matches running Desktop app-server & supports --resume)
    program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    app_candidates = glob.glob(
        os.path.join(program_files, "WindowsApps", "OpenAI.Codex_*", "app", "resources", "codex.exe")
    )
    if app_candidates:
        app_candidates.sort(key=_version_key, reverse=True)
        return app_candidates[0]

    # 2. Fallback to VS Code ChatGPT/Codex extension binary
    home = os.path.expanduser("~")
    vsc_candidates = glob.glob(
        os.path.join(home, ".vscode", "extensions", "openai.chatgpt-*", "bin", "windows-x86_64", "codex.exe")
    )
    if vsc_candidates:
        vsc_candidates.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        return vsc_candidates[0]

    # 3. Fallback to PATH (codex.exe / codex.cmd / codex)
    which = shutil.which("codex")
    if which:
        return which

    raise FileNotFoundError(
        "Could not locate codex executable in WindowsApps, VS Code extensions, or PATH. "
        "Pass --codex-exe or set CODEX_EXE."
    )


def probe_environment(codex_exe: str, codex_home: str) -> dict[str, Any]:
    version_out = ""
    try:
        cp = subprocess.run([codex_exe, "--version"], capture_output=True, text=True, timeout=10, check=False)
        version_out = (cp.stdout or cp.stderr or "").strip()
    except Exception as exc:
        version_out = f"error: {exc}"

    supports_queue = False
    try:
        cp_q = subprocess.run([codex_exe, "queue", "-h"], capture_output=True, text=True, timeout=10, check=False)
        supports_queue = cp_q.returncode == 0
    except Exception:
        supports_queue = False

    models_summary: list[dict[str, Any]] = []
    cache_path = os.path.join(codex_home, "models_cache.json")
    if os.path.isfile(cache_path):
        try:
            raw = json.load(open(cache_path, "r", encoding="utf-8"))
            items = raw.get("models", raw) if isinstance(raw, dict) else raw
            if isinstance(items, list):
                for m in items[:20]:
                    if not isinstance(m, dict):
                        continue
                    levels = [
                        (e.get("effort") if isinstance(e, dict) else e)
                        for e in (m.get("supported_reasoning_levels") or [])
                    ]
                    models_summary.append(
                        {
                            "slug": m.get("slug") or m.get("id"),
                            "default_reasoning": m.get("default_reasoning_level"),
                            "supported_reasoning": levels,
                        }
                    )
        except Exception as exc:
            models_summary.append({"error": str(exc)})

    return {
        "codex_exe": codex_exe,
        "version": version_out,
        "supports_queue": supports_queue,
        "codex_home": codex_home,
        "models_count": len(models_summary),
        "models": models_summary,
    }


def load_prompt(prompt: str | None, prompt_file: str | None) -> str:
    if prompt_file:
        with open(prompt_file, "r", encoding="utf-8") as f:
            return f.read()
    if prompt is not None:
        return prompt
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise ValueError("Provide --prompt-file, --prompt, or pipe prompt via stdin.")


def run_codex(args: argparse.Namespace, codex_exe: str) -> int:
    prompt = load_prompt(args.prompt, args.prompt_file)

    if args.run_dir:
        os.makedirs(args.run_dir, exist_ok=True)
        events_file = args.events_file or os.path.join(args.run_dir, "events.jsonl")
        out_file = args.out_file or os.path.join(args.run_dir, "reply.md")
    else:
        if not args.events_file or not args.out_file:
            raise ValueError("Specify --run-dir, or both --events-file and --out-file.")
        events_file = args.events_file
        out_file = args.out_file

    os.makedirs(os.path.dirname(os.path.abspath(events_file)), exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(out_file)), exist_ok=True)

    overrides: list[str] = []
    if args.model:
        overrides.extend(["-m", args.model])
    if args.reasoning_effort:
        overrides.extend(["-c", f'model_reasoning_effort="{args.reasoning_effort}"'])
    for extra in args.config or []:
        overrides.extend(["-c", extra])

    if args.mode == "start":
        cmd = [codex_exe, "exec", "--json", "--skip-git-repo-check", *overrides, "-C", args.cwd, "-o", out_file]
        if args.approve_for_me:
            cmd.append("--approve-for-me")
        elif args.sandbox:
            cmd.extend(["-s", args.sandbox])
        if args.ephemeral:
            cmd.append("--ephemeral")
        if args.worktree:
            cmd.append("--worktree")
        cmd.append("-")
    else:
        if not args.thread:
            raise ValueError("--thread is required for resume mode")
        cmd = [codex_exe, "exec", "resume", "--json", "--skip-git-repo-check", *overrides, "-o", out_file]
        if args.approve_for_me:
            cmd.append("--approve-for-me")
        elif args.sandbox:
            cmd.extend(["-s", args.sandbox])
        cmd.extend([args.thread, "-"])

    t0 = time.perf_counter()
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"

    proc = subprocess.Popen(
        cmd,
        cwd=args.cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    proc.stdin.write(prompt.encode("utf-8"))
    proc.stdin.close()

    thread_id = args.thread
    turn_usage = None
    errors: list[dict[str, Any]] = []
    event_counts: dict[str, int] = {}

    with open(events_file, "wb") as ef:
        for raw_line in proc.stdout:
            ef.write(raw_line)
            ef.flush()
            try:
                obj = json.loads(raw_line.decode("utf-8"))
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            etype = str(obj.get("type", "unknown"))
            event_counts[etype] = event_counts.get(etype, 0) + 1
            if etype == "thread.started" and obj.get("thread_id"):
                thread_id = obj["thread_id"]
            elif etype == "turn.completed" and obj.get("usage"):
                turn_usage = obj["usage"]
            elif "error" in etype or etype == "turn.failed":
                errors.append(obj)

    stderr_text = proc.stderr.read().decode("utf-8", errors="replace").strip()
    rc = proc.wait()
    elapsed = round(time.perf_counter() - t0, 2)

    out_size = os.path.getsize(out_file) if os.path.isfile(out_file) else 0
    summary = {
        "exit_code": rc,
        "elapsed_sec": elapsed,
        "codex_exe": codex_exe,
        "thread_id": thread_id,
        "model": args.model or "(config default)",
        "reasoning_effort": args.reasoning_effort,
        "out_file": out_file,
        "out_size_bytes": out_size,
        "events_file": events_file,
        "event_counts": event_counts,
        "usage": turn_usage,
        "errors": errors[-5:],
        "stderr_tail": stderr_text[-1500:] if stderr_text else "",
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return rc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Delegate tasks to local Codex CLI (start / resume / probe).")
    sub = parser.add_subparsers(dest="mode", required=True)

    p_probe = sub.add_parser("probe", help="Inspect auto-resolved codex.exe and cached models.")
    p_probe.add_argument("--codex-exe", default=None)
    p_probe.add_argument("--codex-home", default=os.path.expanduser("~/.codex"))

    for name in ("start", "resume"):
        p = sub.add_parser(name, help=f"{name.capitalize()} a managed Codex session.")
        p.add_argument("--cwd", required=True, help="Target working directory for Codex.")
        p.add_argument("--prompt-file", default=None, help="UTF-8 file containing the task brief.")
        p.add_argument("--prompt", default=None, help="Inline task brief (prefer --prompt-file for long briefs).")
        p.add_argument("--run-dir", default=None, help="Directory to store events.jsonl and reply.md.")
        p.add_argument("--events-file", default=None, help="Explicit path for raw JSONL event log.")
        p.add_argument("--out-file", default=None, help="Explicit path for final Codex reply.")
        p.add_argument("--codex-exe", default=None, help="Explicit path to codex executable.")
        p.add_argument("--model", default=None, help="Override model via -m <MODEL>.")
        p.add_argument(
            "--reasoning-effort",
            default="xhigh",
            choices=["low", "medium", "high", "xhigh", "max", "ultra"],
            help="Override model_reasoning_effort via -c (default: xhigh).",
        )
        p.add_argument("-c", "--config", action="append", default=[], help="Additional -c key=value overrides.")
        p.add_argument("--sandbox", default=None, choices=["read-only", "workspace-write", "danger-full-access"])
        p.add_argument("--approve-for-me", action="store_true", help="Workspace-write sandbox with auto-approval.")
        if name == "start":
            p.add_argument("--ephemeral", action="store_true", help="Do not persist session rollout files.")
            p.add_argument("--worktree", action="store_true", help="Run inside a new managed Git worktree.")
        else:
            p.add_argument("--thread", required=True, help="Existing Codex Thread ID (UUID) to resume.")

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    codex_exe = resolve_codex_exe(args.codex_exe)

    if args.mode == "probe":
        info = probe_environment(codex_exe, args.codex_home)
        print(json.dumps(info, ensure_ascii=False, indent=2), flush=True)
        return

    sys.exit(run_codex(args, codex_exe))


if __name__ == "__main__":
    main()
