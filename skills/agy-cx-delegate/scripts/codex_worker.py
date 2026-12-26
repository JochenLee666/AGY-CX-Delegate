#!/usr/bin/env python3
"""Managed OpenAI Codex CLI launcher for Windows (v3.4).

Subcommands:
- `start` / `resume`  : Managed coding & investigation worker (with changed_files & shell_exec_failures).
- `review`            : Read-only P0/P1 adversarial review (default gpt-6.3-astra, medium, host-side git diff
                        prefetch with automatic sequential sharding, `unreviewed_files`, quota circuit-breaker,
                        and auto-parsed `review_verdict` / `p0_count`).
- `second-opinion`    : Read-only blind architecture/plan second opinion (no draft bias).
- `status`            : Inspect live or completed `events.jsonl` progress, recent actions, and errors.
- `threads`           : Query/prune concurrency-safe per-thread registry (`--active-only`, `--prune-missing`).
- `worker-brief`      : Emit copy-paste Codex instructions for Swarm / Subagent / Workflow.
- `probe`             : Inspect auto-resolved `codex.exe`, cached models, and registry count.

Zero third-party dependencies, zero SQLite access, never edits `~/.codex/config.toml`.
"""

from __future__ import annotations

import argparse
import codecs
from datetime import datetime
import glob
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
try:
    import tomllib
except ImportError:  # pragma: no cover - Python < 3.11 fallback
    tomllib = None  # type: ignore[assignment]
from typing import Any
import uuid

_SCRIPT_PATH = os.path.abspath(__file__)
_SKILL_ROOT = os.path.dirname(os.path.dirname(_SCRIPT_PATH))
DEFAULT_REGISTRY_DIR = os.path.join(_SKILL_ROOT, ".state", "threads")
_LEGACY_REGISTRY_FILE = os.path.join(_SKILL_ROOT, ".state", "threads.json")
DEFAULT_MODEL = "gpt-6.3-astra"
REASONING_EFFORT_CHOICES: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max", "ultra", "persistent")

# Native feature flags disabled during read-only reviews/opinions (compatible with codex-cli 0.175+ / 0.179+).
READONLY_DISABLE_FEATURES: tuple[str, ...] = (
    "plugins",
    "memories",
    "hooks",
    "computer_use",
    "browser_use",
    "apps",
    "multi_agent",
)

# Per-call `-c` overrides safe even when `~/.codex/config.toml` is empty.
# Configured MCP servers are disabled dynamically only when declared in `config.toml`.
HEAVY_MCP_DISABLE_OVERRIDES: tuple[str, ...] = (
    "notify=[]",
)

# Obvious binary/media extensions skipped before applying the untracked text-file cap.
_BINARY_UNTRACKED_EXTS: frozenset[str] = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".tif", ".tiff", ".psd",
    ".pdf", ".pptx", ".ppt", ".docx", ".doc", ".xlsx", ".xls",
    ".zip", ".7z", ".rar", ".tar", ".gz", ".bz2", ".xz", ".nupkg", ".whl",
    ".exe", ".dll", ".so", ".dylib", ".pyd", ".lib", ".a", ".obj", ".o", ".pdb", ".bin",
    ".onnx", ".engine", ".trt", ".pt", ".pth", ".ckpt", ".safetensors", ".gguf",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".mp4", ".mov", ".avi", ".mkv", ".webm", ".mp3", ".wav", ".flac", ".ogg",
    ".db", ".sqlite", ".sqlite3", ".lnk",
})

_QUOTA_ERROR_RE = re.compile(
    r"(?:hit\s+your\s+usage\s+limit|usage[\s_-]?limit(?:[\s_-]?reached)?|"
    r"exceeded\s+your\s+current\s+quota|insufficient[\s_-]?quota|quota\s+exceeded|"
    r"billing\s+hard\s+limit|rate[\s_-]?limit\s+exceeded)",
    re.I,
)


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _configured_mcp_servers(codex_home: str | None = None) -> list[str]:
    home = codex_home or os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    cfg_path = os.path.join(home, "config.toml")
    if not os.path.isfile(cfg_path):
        return []
    try:
        with open(cfg_path, "rb") as f:
            raw = f.read()
    except OSError:
        return []

    names: list[str] = []
    if tomllib is not None:
        try:
            data = tomllib.loads(raw.decode("utf-8", errors="replace"))
            servers = data.get("mcp_servers")
            if isinstance(servers, dict):
                for name, cfg in servers.items():
                    if isinstance(cfg, dict) and cfg.get("enabled", True) is False:
                        continue
                    if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_-]+", name):
                        names.append(name)
            return names
        except Exception:
            pass

    for m in re.finditer(r"(?m)^\s*\[mcp_servers\.([A-Za-z0-9_-]+)\]\s*$", raw.decode("utf-8", errors="replace")):
        if m[1] not in names:
            names.append(m[1])
    return names


_NO_SUBAGENTS_SUPPORT_CACHE: dict[str, bool] = {}


def _supports_no_subagents(codex_exe: str) -> bool:
    key = _norm_path(codex_exe)
    cached = _NO_SUBAGENTS_SUPPORT_CACHE.get(key)
    if cached is not None:
        return cached
    supported = False
    try:
        cp = subprocess.run(
            [codex_exe, "exec", "-h"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
        supported = cp.returncode == 0 and "--no-subagents" in (cp.stdout or "")
    except Exception:
        supported = False
    _NO_SUBAGENTS_SUPPORT_CACHE[key] = supported
    return supported


def _build_isolation_args(
    codex_home: str | None = None,
    *,
    codex_exe: str | None = None,
    exec_mode: str = "start",
) -> list[str]:
    args: list[str] = []
    if exec_mode == "start" and codex_exe and _supports_no_subagents(codex_exe):
        args.append("--no-subagents")
    for feat in READONLY_DISABLE_FEATURES:
        args.extend(["--disable", feat])
    for ov in HEAVY_MCP_DISABLE_OVERRIDES:
        args.extend(["-c", ov])
    for srv in _configured_mcp_servers(codex_home):
        args.extend(["-c", f"mcp_servers.{srv}.enabled=false"])
    return args


def _detect_quota_exceeded(errors: list[Any], stderr_text: str, reply_text: str = "") -> bool:
    parts: list[str] = []
    for err in errors:
        if isinstance(err, str):
            parts.append(err)
        elif isinstance(err, dict):
            try:
                parts.append(json.dumps(err, ensure_ascii=False))
            except Exception:
                parts.append(str(err))
    if stderr_text:
        parts.append(stderr_text)
    if reply_text:
        parts.append(reply_text)
    return bool(_QUOTA_ERROR_RE.search("\n".join(parts)))


def _version_key(path: str) -> tuple[tuple[int, ...], float]:
    nums = tuple(
        int(n) for n in re.findall(r"\d+", os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(path)))))
    )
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

    program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    app_candidates = glob.glob(
        os.path.join(program_files, "WindowsApps", "OpenAI.Codex_*", "app", "resources", "codex.exe")
    )
    if app_candidates:
        app_candidates.sort(key=_version_key, reverse=True)
        return app_candidates[0]

    home = os.path.expanduser("~")
    vsc_candidates = glob.glob(
        os.path.join(home, ".vscode", "extensions", "openai.chatgpt-*", "bin", "windows-x86_64", "codex.exe")
    )
    if vsc_candidates:
        vsc_candidates.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        return vsc_candidates[0]

    which = shutil.which("codex")
    if which:
        return which

    raise FileNotFoundError(
        "Could not locate codex executable in WindowsApps, VS Code extensions, or PATH. "
        "Pass --codex-exe or set CODEX_EXE."
    )


def _norm_path(p: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(p)))


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _safe_filename(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("._")
    return cleaned or "unknown"


def _derive_title(prompt: str, max_len: int = 72) -> str:
    for line in prompt.splitlines():
        cleaned = re.sub(r"^[#>*\-\s]+", "", line).strip()
        if cleaned:
            return cleaned[:max_len] + ("..." if len(cleaned) > max_len else "")
    return "(untitled)"


def _is_legacy_file_path(registry_path: str) -> bool:
    return registry_path.lower().endswith(".json") and not os.path.isdir(registry_path)


def _read_legacy_file(path: str) -> dict[str, dict[str, Any]]:
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("threads"), dict):
            return {k: v for k, v in data["threads"].items() if isinstance(v, dict)}
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if isinstance(v, dict)}
    except Exception:
        pass
    return {}


def _atomic_write_json(path: str, payload: Any) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp_path = f"{path}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def load_registry(registry_path: str) -> dict[str, dict[str, Any]]:
    if _is_legacy_file_path(registry_path):
        return _read_legacy_file(registry_path)

    merged: dict[str, dict[str, Any]] = {}
    if _norm_path(registry_path) == _norm_path(DEFAULT_REGISTRY_DIR) and os.path.isfile(_LEGACY_REGISTRY_FILE):
        merged.update(_read_legacy_file(_LEGACY_REGISTRY_FILE))

    if os.path.isdir(registry_path):
        for fname in os.listdir(registry_path):
            if not fname.endswith(".json"):
                continue
            fpath = os.path.join(registry_path, fname)
            if not os.path.isfile(fpath):
                continue
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    entry = json.load(f)
                if isinstance(entry, dict) and entry.get("thread_id"):
                    merged[str(entry["thread_id"])] = entry
            except Exception:
                continue
    return merged


def record_thread(
    registry_path: str,
    *,
    thread_id: str,
    cwd: str,
    title: str | None,
    owner: str | None,
    prompt: str,
    model: str | None,
    reasoning_effort: str,
    exit_code: int,
    out_file: str,
    events_file: str,
) -> dict[str, Any]:
    now = _now_iso()
    use_legacy = _is_legacy_file_path(registry_path)
    entry_file = None if use_legacy else os.path.join(registry_path, f"{_safe_filename(thread_id)}.json")

    existing: dict[str, Any] | None = None
    if use_legacy:
        existing = _read_legacy_file(registry_path).get(thread_id)
    else:
        assert entry_file is not None
        if os.path.isfile(entry_file):
            try:
                with open(entry_file, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    existing = loaded
            except Exception:
                existing = None
        if existing is None and _norm_path(registry_path) == _norm_path(DEFAULT_REGISTRY_DIR):
            existing = _read_legacy_file(_LEGACY_REGISTRY_FILE).get(thread_id)

    if existing:
        resolved_title = title or existing.get("title") or _derive_title(prompt)
        resolved_owner = owner or existing.get("owner") or "main"
        turns = int(existing.get("turns", 1)) + 1
        created_at = existing.get("created_at") or now
    else:
        resolved_title = title or _derive_title(prompt)
        resolved_owner = owner or "main"
        turns = 1
        created_at = now

    entry = {
        "thread_id": thread_id,
        "title": resolved_title,
        "owner": resolved_owner,
        "cwd": os.path.abspath(cwd),
        "model": model or "(config default)",
        "reasoning_effort": reasoning_effort,
        "turns": turns,
        "last_exit_code": exit_code,
        "last_out_file": os.path.abspath(out_file),
        "last_events_file": os.path.abspath(events_file),
        "created_at": created_at,
        "updated_at": now,
    }
    try:
        if use_legacy:
            all_threads = _read_legacy_file(registry_path)
            all_threads[thread_id] = entry
            _atomic_write_json(registry_path, {"version": 1, "updated_at": now, "threads": all_threads})
        else:
            assert entry_file is not None
            _atomic_write_json(entry_file, entry)
    except Exception:
        pass
    return entry


def prune_missing_threads(registry_path: str) -> list[str]:
    pruned: list[str] = []
    if _is_legacy_file_path(registry_path):
        all_threads = _read_legacy_file(registry_path)
        kept: dict[str, dict[str, Any]] = {}
        for tid, entry in all_threads.items():
            cwd = entry.get("cwd")
            if cwd and os.path.isdir(str(cwd)):
                kept[tid] = entry
            else:
                pruned.append(tid)
        if pruned:
            _atomic_write_json(registry_path, {"version": 1, "updated_at": _now_iso(), "threads": kept})
        return pruned

    if os.path.isdir(registry_path):
        for fname in os.listdir(registry_path):
            if not fname.endswith(".json"):
                continue
            fpath = os.path.join(registry_path, fname)
            if not os.path.isfile(fpath):
                continue
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    entry = json.load(f)
                tid = str(entry.get("thread_id") or fname[:-5])
                cwd = entry.get("cwd")
                if not cwd or not os.path.isdir(str(cwd)):
                    os.remove(fpath)
                    pruned.append(tid)
            except Exception:
                continue

    if _norm_path(registry_path) == _norm_path(DEFAULT_REGISTRY_DIR) and os.path.isfile(_LEGACY_REGISTRY_FILE):
        legacy_pruned = prune_missing_threads(_LEGACY_REGISTRY_FILE)
        for tid in legacy_pruned:
            if tid not in pruned:
                pruned.append(tid)
    return pruned


def list_threads(
    registry_path: str,
    cwd: str | None,
    owner: str | None,
    limit: int,
    *,
    active_only: bool = False,
    prune_missing: bool = False,
) -> dict[str, Any]:
    pruned_ids = prune_missing_threads(registry_path) if prune_missing else []
    threads = load_registry(registry_path)
    items: list[dict[str, Any]] = []
    for raw in threads.values():
        entry = dict(raw)
        entry["cwd_exists"] = bool(entry.get("cwd") and os.path.isdir(str(entry["cwd"])))
        if active_only and not entry["cwd_exists"]:
            continue
        items.append(entry)

    if cwd:
        target = _norm_path(cwd)
        items = [it for it in items if it.get("cwd") and _norm_path(str(it["cwd"])) == target]
    if owner:
        prefix = owner.lower()
        items = [it for it in items if str(it.get("owner", "")).lower().startswith(prefix)]
    items.sort(key=lambda it: str(it.get("updated_at", "")), reverse=True)

    result: dict[str, Any] = {
        "registry_path": os.path.abspath(registry_path),
        "filter_cwd": os.path.abspath(cwd) if cwd else None,
        "filter_owner": owner,
        "active_only": active_only,
        "total_matched": len(items),
        "threads": items[:limit],
    }
    if prune_missing:
        result["pruned_count"] = len(pruned_ids)
        result["pruned_thread_ids"] = pruned_ids
    return result


def make_auto_run_dir(owner: str | None) -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    tag = _safe_filename(owner or "main")
    run_dir = os.path.join(tempfile.gettempdir(), "agy-cx-delegate", f"{stamp}-{tag}-{os.getpid()}-{uuid.uuid4().hex[:6]}")
    os.makedirs(run_dir, exist_ok=True)
    return run_dir


def _run_readonly_git(cwd: str, git_args: list[str], timeout: int = 20, disable_quotepath: bool = False) -> tuple[int, str]:
    try:
        cp = subprocess.run(
            ["git", *(["--no-optional-locks", "-c", "core.quotepath=false"] if disable_quotepath else []), *git_args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return cp.returncode, cp.stdout if disable_quotepath else cp.stdout.strip()
    except Exception as exc:
        return -1, f"(git error: {exc})"


def _file_excerpt(path: str | Path, max_chars: int) -> str | None:
    with open(path, "rb") as f:
        raw = f.read(max(4096, max_chars * 4 + 4))
    if b"\x00" in raw[:4096]:
        return None
    text = raw.decode("utf-8", errors="replace")
    if len(text) > max_chars:
        return text[:max_chars] + f"\n... [truncated at {max_chars} chars]"
    return text


def _read_text_excerpt(path: str, max_chars: int) -> str:
    try:
        excerpt = _file_excerpt(path, max_chars)
        return "(binary file omitted)" if excerpt is None else excerpt
    except OSError as exc:
        return f"(read error: {exc})"


def collect_files_snapshot(cwd: str, file_paths: list[str], max_total_chars: int = 60000) -> str:
    if not file_paths:
        return ""
    sections: list[str] = []
    remaining = max_total_chars
    per_file_cap = max(4000, max_total_chars // max(1, len(file_paths)))
    for raw_p in file_paths:
        if remaining <= 0:
            sections.append(f"### `{raw_p}`\n(omitted: snapshot budget reached)")
            continue
        full_p = raw_p if os.path.isabs(raw_p) else os.path.join(cwd, raw_p)
        if not os.path.isfile(full_p):
            sections.append(f"### `{raw_p}`\n(file not found: {full_p})")
            continue
        cap = min(per_file_cap, remaining)
        body = _read_text_excerpt(full_p, cap)
        remaining -= len(body)
        try:
            rel = (
                os.path.relpath(full_p, cwd)
                if os.path.commonpath([os.path.abspath(cwd), os.path.abspath(full_p)]) == os.path.abspath(cwd)
                else full_p
            )
        except ValueError:
            rel = full_p
        sections.append(f"### `{rel}`\n```text\n{body}\n```")
    return "\n\n".join(sections)


def _git_path(token: str) -> str:
    if token.startswith('"') and token.endswith('"'):
        # Git C-quotes unusual bytes, including octal UTF-8 sequences.
        raw, _ = codecs.escape_decode(token[1:-1].encode("utf-8"))
        return raw.decode("utf-8", errors="replace")
    return token


def parse_unified_diff_units(diff_text: str) -> list[dict[str, Any]]:
    units = []
    boundaries = [m.start() for m in re.finditer(r"^diff --(?:git|cc|combined) ", diff_text, re.M)]
    for start, end in zip(boundaries, boundaries[1:] + [len(diff_text)]):
        block = diff_text[start:end]
        metadata = block.split("\n@@", 1)[0].split("\nGIT binary patch", 1)[0]
        header, *lines = (line.removesuffix("\r") for line in metadata.split("\n"))
        paths = {}
        for line in lines:
            for prefix in ("+++ ", "--- ", "rename to ", "copy to "):
                if line.startswith(prefix):
                    token = line[len(prefix):]
                    if prefix in ("+++ ", "--- "):
                        token = token.split("\t", 1)[0]
                    path = _git_path(token)
                    if path != "/dev/null":
                        paths[prefix] = path[2:] if prefix in ("+++ ", "--- ") else path
                    break
        path = next((paths[key] for key in ("+++ ", "--- ", "rename to ", "copy to ") if key in paths), None)
        if not header.startswith("diff --git "):
            path = _git_path(header.split(" ", 2)[2])
        if path is None:
            pair = header.removeprefix("diff --git ")
            # A binary-only or mode-only patch can contain literal " b/" in both names.
            mid = len(pair) // 2
            if pair.startswith("a/") and pair[mid:mid+3] == " b/" and pair[2:mid] == pair[mid+3:]:
                path = pair[2:mid]
            else:
                match = re.search(r' ("b/(?:[^"\\]|\\.)*"|b/.*)$', pair)
                if not match:
                    continue
                path = _git_path(match[1])[2:]
        units.append({"path": path, "text": block, "chars": len(block), "kind": "diff"})
    return units


def _markdown_block(text: str, language: str) -> str:
    longest = max((len(m[0]) for m in re.finditer(r"^`+", text, re.M)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{language}\n{text}\n{fence}"


def _render_review_units(units: list[dict[str, Any]], limit: int) -> str:
    tracked, untracked = [], []
    for unit in units:
        if limit <= 0:
            break
        shown = unit["text"][:limit]
        limit -= len(shown)
        split = 0 if unit["kind"] == "untracked" else unit.get("untracked_start", len(shown))
        if shown[:split]:
            tracked.append(shown[:split])
        if shown[split:]:
            header, _, excerpt = shown[split:].partition("\n")
            untracked.append(header + "\n" + _markdown_block(excerpt, "text"))
    sections = []
    if tracked:
        sections.append("### Unified Diff\n" + _markdown_block("".join(tracked), "diff"))
    if untracked:
        sections.append("### Untracked Files (bounded excerpts)\n" + "\n\n".join(untracked))
    return "\n\n".join(sections)


def _extract_diff_file_order(diff_text: str) -> list[str]:
    return list(dict.fromkeys(unit["path"] for unit in parse_unified_diff_units(diff_text)))


def _path_module_key(path: str) -> str:
    parts = path.replace("\\", "/").split("/")
    return "/".join(parts[:2]) if len(parts) >= 3 else parts[0]


def _suggest_pathspec_groups(files: list[str]) -> list[str]:
    return list(dict.fromkeys(_path_module_key(path) for path in files))


def plan_review_shards(units: list[dict[str, Any]], *, max_diff_chars: int, max_shards: int,
                       patch_file: str | None) -> dict[str, Any]:
    if min(max_diff_chars, max_shards) < 1:
        raise ValueError("max_diff_chars and max_shards must be positive")
    groups: dict[str, list] = {}
    for unit in units:
        groups.setdefault(_path_module_key(unit["path"]), []).append(unit)

    shards = []
    oversized = []
    current = []
    size = 0

    def flush() -> None:
        nonlocal current, size
        if not current:
            return
        files = [u["path"] for u in current]
        modules = _suggest_pathspec_groups(files)
        label = modules[0] + (f" + {len(modules)-1} more" if len(modules) > 1 else "")
        truncated = size > max_diff_chars
        body = "".join(u["text"] for u in current)
        if truncated:
            oversized.extend(files)
            body = body[:max_diff_chars] + (
                f"\n[OVERSIZED_FILE_TRUNCATED: showed {max_diff_chars}/{size} chars; full patch at {patch_file}]"
            )
        shards.append({"index": len(shards) + 1, "label": label, "files": files,
                       "diff_chars": size, "truncated": truncated, "diff_text": body})
        current, size = [], 0

    for group in groups.values():
        group_size = sum(u["chars"] for u in group)
        if group_size <= max_diff_chars < size + group_size:
            flush()
        for unit in group:
            if size + unit["chars"] > max_diff_chars:
                flush()
            current.append(unit)
            size += unit["chars"]
            if size > max_diff_chars:
                flush()
    flush()
    overflow = [path for shard in shards[max_shards:] for path in shard["files"]]
    return {
        "shards": shards[:max_shards], "planned_shards": len(shards),
        "executed_shards_count": min(len(shards), max_shards), "shards_truncated": bool(overflow),
        "oversized_files": oversized, "overflow_files": overflow,
        "unreviewed_files": list(dict.fromkeys(oversized + overflow)),
        "suggested_followup_pathspecs": _suggest_pathspec_groups(overflow),
        "total_diff_chars": sum(u["chars"] for u in units), "changed_files_count": len(units),
        "max_diff_chars": max_diff_chars,
    }


def _is_obvious_binary_path(rel: str) -> bool:
    return Path(rel).suffix.lower() in _BINARY_UNTRACKED_EXTS


def _collect_review_evidence(cwd: str, *, base: str | None, pathspecs: list[str] | None,
                             files: list[str], run_dir: str, max_diff_chars: int,
                             max_untracked_chars: int | None = None
                             ) -> tuple[str, dict[str, Any], str, list[dict[str, Any]]]:
    ps = list(pathspecs or [])
    ps_args = ["--", *ps] if ps else []
    parts = []
    units = []
    omissions = []
    omitted_files = []
    skipped_binary_untracked = 0
    untracked_cap = max_diff_chars if max_untracked_chars is None else max_untracked_chars
    untracked_limit = 50
    diff_args = ["diff", "--no-color", "--src-prefix=a/", "--dst-prefix=b/"]

    def git(*args: str) -> str:
        rc, output = _run_readonly_git(cwd, list(args), timeout=30, disable_quotepath=True)
        if rc:
            omissions.append(f"Could not collect git {' '.join(args)} (exit {rc}).")
            return ""
        return output

    rc, inside = _run_readonly_git(cwd, ["rev-parse", "--is-inside-work-tree"])
    is_repo = rc == 0 and inside.lower() == "true"
    if is_repo:
        # An unborn branch still supports staged and untracked review.
        branch = _run_readonly_git(cwd, ["rev-parse", "--abbrev-ref", "HEAD"])[1]
        head = _run_readonly_git(cwd, ["rev-parse", "--short", "HEAD"])[1]
        status = git("status", "-sb", "-uall", *ps_args).rstrip("\n")
        ps_label = f" | pathspecs: `{', '.join(ps)}`" if ps else ""
        parts.append(f"### Git Status (`{branch}` @ `{head}`{ps_label})\n```text\n{status}\n```")
        if base:
            commits = git("log", "--oneline", f"{base}..HEAD", "-n", "40", *ps_args).strip()
            parts.append(f"### Commits (`{base}..HEAD`)\n```text\n{commits or '(none)'}\n```")
            stat = git("diff", "--stat", base, *ps_args)
            units = parse_unified_diff_units(git(*diff_args, base, *ps_args))
            stat_label = f"git diff --stat {base}"
        else:
            stat = git("diff", "--cached", "--stat", *ps_args) + git("diff", "--stat", *ps_args)
            stat_label = "working tree + staged"
            staged = parse_unified_diff_units(git(*diff_args, "--cached", *ps_args))
            by_path = {u["path"]: u for u in staged}
            for unit in parse_unified_diff_units(git(*diff_args, *ps_args)):
                previous = by_path.get(unit["path"])
                if previous:
                    unit["text"] = "### Staged\n" + previous["text"] + "\n### Unstaged\n" + unit["text"]
                    unit["chars"] = len(unit["text"])
                by_path[unit["path"]] = unit
            units = list(by_path.values())
        parts.append(f"### Diff Stat ({stat_label})\n```text\n{stat.rstrip() or '(no diff)'}\n```")

        root = git("rev-parse", "--show-toplevel").rstrip("\n")
        entries = git("status", "--porcelain", "-uall", "-z", "--no-renames", *ps_args).split("\0")
        untracked = [entry[3:] for entry in entries if entry.startswith("?? ")]
        by_path = {u["path"]: u for u in units}
        collected_untracked = 0
        overflow_untracked: list[str] = []
        for rel in untracked:
            if _is_obvious_binary_path(rel):
                skipped_binary_untracked += 1
                continue
            path = Path(root, rel)
            if path.is_symlink() or not path.is_file():
                if collected_untracked >= untracked_limit:
                    overflow_untracked.append(rel)
                else:
                    omitted_files.append(rel)
                    omissions.append(f"Could not collect untracked file {rel}.")
                continue
            if collected_untracked >= untracked_limit:
                try:
                    with open(path, "rb") as f:
                        head_bytes = f.read(4096)
                    if b"\x00" in head_bytes:
                        skipped_binary_untracked += 1
                        continue
                except OSError:
                    pass
                overflow_untracked.append(rel)
                continue
            try:
                excerpt = _file_excerpt(path, untracked_cap)
            except OSError as exc:
                omitted_files.append(rel)
                omissions.append(f"Could not read {rel}: {exc}")
                continue
            if excerpt is None:
                skipped_binary_untracked += 1
                continue
            collected_untracked += 1
            if excerpt.endswith(f"... [truncated at {untracked_cap} chars]"):
                omitted_files.append(rel)
                omissions.append(
                    f"Untracked file {rel} exceeded {untracked_cap}-char excerpt limit "
                    "(raise --max-untracked-chars or --max-diff-chars)."
                )
            body = f"#### Untracked `{rel}`\n{excerpt}\n"
            # A staged deletion can coexist with an untracked replacement at the same path.
            if rel in by_path:
                previous = by_path[rel]
                previous["untracked_start"] = len(previous["text"]) + 1
                previous["text"] += "\n" + body
                previous["chars"] = len(previous["text"])
            else:
                units.append({"path": rel, "text": body, "chars": len(body), "kind": "untracked"})
        if overflow_untracked:
            omitted_files.extend(overflow_untracked)
            omissions.append(f"{len(overflow_untracked)} untracked text files exceed the {untracked_limit}-file collection limit.")
    else:
        parts.append("### Workspace Info\n(Not a git repository; review relies on provided files/context.)")

    if omissions:
        parts.append("### Collection Gaps\n" + "\n".join("- " + gap for gap in omissions))
    attached = ("### Explicitly Attached Files\n" + collect_files_snapshot(cwd, files)) if files else ""
    context = "\n\n".join(parts + ([attached] if attached else []))
    diff_text = "".join(u["text"] for u in units)
    patch_file = None
    if diff_text:
        patch = Path(run_dir, "review_diff.patch").absolute()
        patch.parent.mkdir(parents=True, exist_ok=True)
        patch.write_text(diff_text, encoding="utf-8", newline="\n")
        patch_file = str(patch)
    truncated = len(diff_text) > max_diff_chars
    remaining = max_diff_chars
    missing = []
    if truncated:
        for unit in units:
            remaining -= unit["chars"]
            if remaining < 0:
                missing.append(unit["path"])
    followups = list(dict.fromkeys(_suggest_pathspec_groups(missing) + omitted_files))
    missing = list(dict.fromkeys(missing + omitted_files))
    meta = {"omitted_files": omitted_files, "is_git_repo": is_repo, "pathspecs": ps, "patch_file": patch_file, "diff_chars": len(diff_text),
            "diff_truncated": truncated, "changed_files_count": len(units), "unreviewed_files": missing,
            "suggested_followup_pathspecs": followups, "max_untracked_chars": untracked_cap,
            "skipped_binary_untracked_count": skipped_binary_untracked}
    if omissions:
        meta["collection_gaps"] = omissions
    if diff_text and not truncated:
        parts.append(_render_review_units(units, max_diff_chars))
    elif truncated:
        footer = (f"\n... [TRUNCATED: showed {max_diff_chars}/{len(diff_text)} chars; full patch saved at {patch_file}]"
                  f"\n[UNREVIEWED_OR_PARTIAL_FILES ({len(missing)}): {', '.join(missing[:25])}]")
        parts.append(_render_review_units(units, max_diff_chars) + footer)
    if attached:
        parts.append(attached)
    snapshot = "\n\n".join(parts)
    return snapshot, meta, context, units


def collect_review_snapshot(
    cwd: str,
    *,
    base: str | None,
    pathspecs: list[str] | None,
    files: list[str],
    run_dir: str,
    max_diff_chars: int = 90000,
    max_untracked_chars: int | None = None,
) -> tuple[str, dict[str, Any]]:
    snapshot, meta, _, _ = _collect_review_evidence(
        cwd, base=base, pathspecs=pathspecs, files=files, run_dir=run_dir, max_diff_chars=max_diff_chars,
        max_untracked_chars=max_untracked_chars,
    )
    return snapshot, meta


def collect_second_opinion_snapshot(cwd: str, files: list[str]) -> str:
    parts: list[str] = []
    try:
        entries = sorted(os.listdir(cwd))[:80]
        formatted = [f"{e}/" if os.path.isdir(os.path.join(cwd, e)) else e for e in entries]
        parts.append("### Workspace Top-Level Layout\n```text\n" + "\n".join(formatted) + "\n```")
    except Exception:
        pass

    rc_git, inside = _run_readonly_git(cwd, ["rev-parse", "--is-inside-work-tree"])
    if rc_git == 0 and inside.lower() == "true":
        _, status_sb = _run_readonly_git(cwd, ["status", "-sb"])
        if status_sb:
            parts.append(f"### Git Status\n```text\n{status_sb}\n```")

    if files:
        snap = collect_files_snapshot(cwd, files, max_total_chars=70000)
        if snap:
            parts.append("### Referenced Files (Read-Only Host Snapshot)\n" + snap)

    return "\n\n".join(parts)


def collect_workspace_changes(cwd: str, event_changed_files: list[str]) -> tuple[list[str], str | None]:
    merged: list[str] = []
    seen: set[str] = set()
    for p in event_changed_files:
        if p and p not in seen:
            seen.add(p)
            merged.append(p)

    rc_git, inside = _run_readonly_git(cwd, ["rev-parse", "--is-inside-work-tree"], timeout=8)
    if rc_git != 0 or inside.lower() != "true":
        return merged, None

    _, porcelain = _run_readonly_git(cwd, ["status", "--porcelain"], timeout=8)
    for ln in porcelain.splitlines():
        if len(ln) >= 4:
            rel = ln[3:].strip()
            if " -> " in rel:
                rel = rel.split(" -> ", 1)[1].strip()
            if rel and rel not in seen:
                seen.add(rel)
                merged.append(rel)

    _, short_u = _run_readonly_git(cwd, ["diff", "--shortstat"], timeout=8)
    _, short_s = _run_readonly_git(cwd, ["diff", "--cached", "--shortstat"], timeout=8)
    shortstat = " | ".join(x for x in (short_s, short_u) if x) or None
    return merged, shortstat


def resolve_review_effort(risk: str, explicit_effort: str | None) -> str:
    if explicit_effort:
        return explicit_effort
    return "medium"


_SECTION_HEADER = re.compile(
    r"^(?:[-*]\s+)?(#{1,6}\s+)?(?:\*\*)?"
    r"(Verdict|P0 Blockers?|P1 Suggestions?|Mechanical Guardrails?|Verification Gaps?)"
    r"\b(?:\*\*)?\s*(?:[:：—–-]+\s*)?(?:\*\*)?(.*)$", re.I
)
_LIST_MARKER = re.compile(r"^([ \t]*)(?:\d+[.)]|[-*])\s+(\S.*)$")
_NUMBERED_LIST_MARKER = re.compile(r"^[ \t]*\d+[.)]\s+\S")
_SUBHEADING_ITEM = re.compile(r"^#{2,6}\s+(?:(?:\d+[.)]|\[P[01]\])\s+)(\S.*)$", re.I)
_PLAIN_SUBHEADING = re.compile(r"^(#{1,6})\s+")
_FENCE_OPEN = re.compile(r"^\s*(`{3,}|~{3,})")
_EMPTY_ITEM = re.compile(
    r"[`*_\s.—–-]*(?:"
    r"(?:none|n/a)(?:[`*_]*(?:$|[\r\n].*|[:：;；,，.。!！?？—–\-].*|[ \t]*[\(（].*))"
    r"|(?:无|暂无|不适用)(?:[`*_]*(?:$|[\r\n].*|[:：;；,，.。!！?？—–\-].*|[ \t]*[\(（].*))"
    r"|no\s+(?:remaining\s+|verified\s+|new\s+)?(?:p0\s+blockers?|p1\s+suggestions?|blockers?|issues?|findings?|guardrails?|gaps?)(?:\b.*)?"
    r"|(?:本轮|当前)?未发现(?:新的?\s*)?(?:p0|阻断|阻塞|新增).*"
    r")",
    re.I | re.S,
)


def _match_fence_open(line: str) -> str | None:
    marker = _FENCE_OPEN.match(line)
    if marker and not (marker[1].startswith("`") and "`" in line[marker.end():]):
        return marker[1]
    return None


def _is_fence_close(line: str, fence: str) -> bool:
    return bool(re.fullmatch(re.escape(fence) + re.escape(fence[0]) + "*", line.strip()))


def _section_items(lines: list[str]) -> list[str]:
    first_idx = next((idx for idx, ln in enumerate(lines) if ln.strip()), None)
    if first_idx is not None:
        first_clean = re.sub(r"^(?:[-*]\s+)", "", lines[first_idx].strip())
        if _EMPTY_ITEM.fullmatch(first_clean):
            # When the section explicitly leads with "None"/"无", ignore follow-up verification prose,
            # tables, or recap bullets unless an explicit numbered blocker/item appears outside code fences.
            fence_scan: str | None = None
            has_explicit_numbered = False
            for ln in lines[first_idx + 1:]:
                if fence_scan:
                    if _is_fence_close(ln, fence_scan):
                        fence_scan = None
                    continue
                opened = _match_fence_open(ln)
                if opened:
                    fence_scan = opened
                    continue
                if _SUBHEADING_ITEM.match(ln) or _NUMBERED_LIST_MARKER.match(ln):
                    has_explicit_numbered = True
                    break
            if not has_explicit_numbered:
                return []

    items = []
    current = []
    indent = None
    in_subheading_items = False
    fence: str | None = None
    for line in lines:
        if fence:
            current.append(line)
            if _is_fence_close(line, fence):
                fence = None
            continue
        opened = _match_fence_open(line)
        if opened:
            fence = opened
            current.append(line)
            continue
        sub_item = _SUBHEADING_ITEM.match(line)
        if sub_item:
            if in_subheading_items or indent is not None:
                items.append("\n".join(current).strip())
            in_subheading_items = True
            indent = None
            current = [sub_item[1]]
            continue
        if in_subheading_items:
            current.append(line)
            continue
        marker = _LIST_MARKER.match(line)
        if marker and (indent is None or len(marker[1].expandtabs()) <= indent):
            if indent is not None:
                items.append("\n".join(current).strip())
            indent = len(marker[1].expandtabs())
            current = [marker[2]]
        elif indent is None and _PLAIN_SUBHEADING.match(line):
            continue
        else:
            current.append(line)
    if current:
        items.append("\n".join(current).strip())
    return [item for item in items if item and not _EMPTY_ITEM.fullmatch(item)]


def parse_review_sections(reply_text: str) -> dict[str, Any]:
    sections: dict[str, list[str]] = {}
    active = None
    active_level = 0
    fence = None
    lines = (reply_text or "").strip().splitlines()
    non_fenced_lines = []
    for line in lines:
        if fence:
            if active and active != "verdict":
                sections[active].append(line)
            if _is_fence_close(line, fence):
                fence = None
            continue
        if line.startswith("## Unparsed / Failed Shard Outputs"):
            break
        opened = _match_fence_open(line)
        if opened:
            fence = opened
            if active and active != "verdict":
                sections[active].append(line)
            continue
        if not line.lstrip().startswith(">"):
            non_fenced_lines.append(line)
        header = _SECTION_HEADER.match(line)
        if header:
            header_level = len(header[1].strip()) if header[1] else None
            # A deeper markdown subheading (e.g. `#### Mechanical Guardrails` under `## P0 Blockers`)
            # belongs to the active section rather than starting a new top-level section.
            if active and header_level is not None and header_level > active_level:
                sections[active].append(line)
            else:
                active = header[2].lower().split()[0]
                active_level = header_level if header_level is not None else 2
                sections.setdefault(active, [])
                if header[3]:
                    sections[active].append(header[3])
        elif line.startswith("#"):
            heading = _PLAIN_SUBHEADING.match(line)
            level = len(heading[1]) if heading else 1
            if active and level > active_level:
                sections[active].append(line)
            else:
                active = None
                active_level = 0
        elif active:
            sections[active].append(line)

    if "verdict" in sections:
        verdict_match = re.match(r"[\s`*_>\-]*(?:is\s+)?[`*_]*(PASS|BLOCK|UNKNOWN)\b",
                                 "\n".join(sections["verdict"]), re.I)
    else:
        verdict_match = re.search(
            r"(?im)^\s*(?:[-*]\s+)?(?:#{1,6}\s+)?(?:\*\*)?(?:(?:review|final|overall)\s+)?verdict\b(?:\*\*)?"
            r"(?:\s*(?:is|[:：—–-]+)\s*|\s*\n\s*)[`*_]*(PASS|BLOCK|UNKNOWN)\b",
            "\n".join(non_fenced_lines),
        )
    verdict = verdict_match[1].upper() if verdict_match else "UNKNOWN"
    p0 = _section_items(sections.get("p0", []))
    if verdict == "PASS" and p0:
        verdict = "BLOCK"
    return {
        "review_verdict": verdict, "parsed_ok": verdict in ("PASS", "BLOCK"),
        "p0_items": p0, "p0_count": len(p0) if "p0" in sections or verdict == "PASS" else None,
        "p1_items": _section_items(sections.get("p1", [])),
        "guardrail_items": _section_items(sections.get("mechanical", [])),
        "gap_items": _section_items(sections.get("verification", [])),
    }


def parse_review_verdict(reply_text: str) -> dict[str, Any]:
    parsed = parse_review_sections(reply_text)
    return {key: parsed[key] for key in ("review_verdict", "p0_count")}


def merge_sharded_reviews(shard_results: list[dict[str, Any]], plan_meta: dict[str, Any]) -> dict[str, Any]:
    total = len(shard_results)
    rc = next((s["exit_code"] for s in shard_results if s["exit_code"]), 0)
    blocked = any(s["review_verdict"] == "BLOCK" or (s["p0_count"] or 0) > 0 for s in shard_results)
    unknown = (not shard_results) or any(s["review_verdict"] not in ("PASS", "BLOCK") for s in shard_results)
    if blocked:
        verdict = "BLOCK"
    elif rc or unknown:
        verdict = "UNKNOWN"
    else:
        verdict = "PASS"
    items: dict[str, list[str]] = {k: [] for k in ("p0_items", "p1_items", "guardrail_items", "gap_items")}
    sources = {k: {} for k in items}
    rows = ["# Sharded Code Review", "", "| Shard | Scope | Files | Diff Chars | Verdict | P0 | Exit | Elapsed |",
            "|---|---|---:|---:|---|---:|---:|---:|"]
    raw_outputs = []
    for i, shard in enumerate(shard_results, 1):
        label = shard["label"]
        tag = f"[Shard {i}/{total}: {label}]"
        scope = label.replace("|", r"\|")
        rows.append(f"| {i}/{total} | {scope} | {len(shard.get('files', []))} | {shard.get('diff_chars', 0)} "
                    f"| {shard['review_verdict']} | {shard['p0_count'] if shard['p0_count'] is not None else '—'} "
                    f"| {shard['exit_code']} | {shard.get('elapsed_sec', 0)} s |")
        for key in items:
            for item in shard.get(key, []):
                content = re.sub(r"^(?:\d+[.)]|[-*])\s+", "", item.strip())
                normalized = " ".join(content.lower().split())
                if normalized:
                    _, tags = sources[key].setdefault(normalized, (content, []))
                    if tag not in tags:
                        tags.append(tag)
        if shard["exit_code"] or not shard.get("parsed_ok", shard["review_verdict"] in ("PASS", "BLOCK")):
            items["gap_items"].append(f"{tag} Review incomplete (exit {shard['exit_code']}, verdict {shard['review_verdict']}).")
            raw = shard.get("raw_output", "").strip()
            if raw:
                bounded = raw[:4000] + ("\n[output truncated]" if len(raw) > 4000 else "")
                raw_outputs.append(tag + "\n\n" + "\n".join("    " + line for line in bounded.splitlines()))
    for key, findings in sources.items():
        attributed = []
        for content, tags in findings.values():
            attribution = "; ".join(tag[1:-1] for tag in tags)
            attributed.append(f"[{attribution}] {content}")
        items[key] = attributed + items[key]
    items["gap_items"].extend(plan_meta.get("collection_gaps", []))
    if plan_meta.get("oversized_files"):
        items["gap_items"].append(
            f"Truncated at {plan_meta.get('max_diff_chars', '--max-diff-chars')} chars: "
            + ", ".join(plan_meta["oversized_files"]) + ". Raise --max-diff-chars or inspect review_diff.patch."
        )
    if plan_meta.get("overflow_files"):
        items["gap_items"].append("Beyond --max-shards: " + ", ".join(plan_meta["overflow_files"])
                                 + ". Follow up with --pathspecs: " + ", ".join(plan_meta["suggested_followup_pathspecs"]))
    count = len(items["p0_items"]) or (0 if verdict == "PASS" else None)
    numbered = [f"{i}. {item}" for i, item in enumerate(items["p0_items"], 1)]
    if not numbered and any(s["review_verdict"] == "BLOCK" and (s["p0_count"] or 0) > 0 for s in shard_results):
        count = sum(s["p0_count"] or 0 for s in shard_results)
        for i, shard in enumerate(shard_results, 1):
            for _ in range(shard["p0_count"] or 0):
                numbered.append(f"{len(numbered)+1}. [Shard {i}/{total}: {shard['label']}] Blocker reported without item text.")
    rows.extend(["", "## Verdict", verdict, "", "## P0 Blockers", *(numbered or ["None"])])
    for heading, key in (("P1 Suggestions", "p1_items"), ("Mechanical Guardrails", "guardrail_items"),
                         ("Verification Gaps", "gap_items")):
        rows.extend(["", "## " + heading, *(["- " + item for item in items[key]] or ["None"])])
    if raw_outputs:
        rows.extend(["", "## Unparsed / Failed Shard Outputs", "", "\n\n".join(raw_outputs)])
    return {**items, "exit_code": rc, "review_verdict": verdict, "p0_count": count,
            "coverage_complete": bool(not rc and not unknown and not plan_meta.get("unreviewed_files")
                                      and not plan_meta.get("oversized_files") and not plan_meta.get("collection_gaps")),
            "merged_markdown": "\n".join(rows) + "\n"}


def build_review_prompt(
    *,
    base: str | None,
    pathspecs: list[str] | None,
    scope: str | None,
    context_text: str | None,
    review_round: int,
    risk: str,
    prefetched_snapshot: str | None = None,
    shard_info: dict[str, Any] | None = None,
) -> str:
    ps_note = f" (restricted to pathspecs: `{', '.join(pathspecs)}`)" if pathspecs else ""
    diff_hint = (
        f"Inspect changes against `{base}`{ps_note}."
        if base
        else f"Inspect current uncommitted changes{ps_note}."
    )
    scope_line = f"- Focus scope: {scope}" if scope else f"- Focus scope: all changed files in the target range{ps_note}."
    if shard_info:
        if not scope:
            scope_line = "- Focus scope: the files in this shard."
        scope_line += (
            f"\nYou are reviewing Shard {shard_info['index']}/{shard_info['total']} of a larger diff. "
            "Other changed files shown in Diff Stat are reviewed in separate shards—do not claim a sibling file "
            "was not updated unless you verified it in the shown diff; log cross-shard contract checks under Verification Gaps."
            f"\nShard scope: {shard_info['label']}. Files: {', '.join(shard_info['files'])}."
        )
    round_guard = (
        f"- Review round: **{review_round} of 2 (MAX)**."
        + (
            " Focus strictly on whether prior P0 issues are resolved and whether fixes introduced new P0 defects. Do NOT expand into speculative edge-case nitpicks."
            if review_round >= 2
            else ""
        )
    )
    high_risk_block = ""
    if risk == "high":
        high_risk_block = (
            "\n## High-Risk Focus Checklist (Priority Audit Areas)\n"
            "Pay heightened attention to:\n"
            "- **Auth & Permissions**: role/tenant isolation, privilege escalation, auth/signature bypass.\n"
            "- **Security & Sanitization**: response field whitelists, secrets/PII leaks, injection, unsafe redirects/SSRF.\n"
            "- **Money / Core Metrics**: precision/rounding, idempotency, double-counting, unit/boundary bugs.\n"
            "- **Data Migrations & Destructive Ops**: irreversible data loss, partial-write corruption, lock/concurrency races, rollback completeness.\n"
            "- **External Side Effects**: unintended messages, notifications, uploads, or installs.\n"
        )
    extra_ctx = f"\n## Additional Context / Spec Summary\n{context_text.strip()}\n" if context_text and context_text.strip() else ""
    prefetch_block = ""
    if prefetched_snapshot:
        prefetch_block = (
            "\n## Host-Collected Read-Only Evidence (Pre-Fetched)\n"
            "The host orchestrator already collected the authoritative read-only git status, diff stats, unified diff, and attached files below. "
            "**Review this evidence directly without invoking shell commands or MCP tools** (Windows read-only sandboxes may block shell execution). "
            "If the diff was truncated, list the unreviewed files explicitly under Verification Gaps.\n\n"
            f"{prefetched_snapshot}\n"
        )

    return f"""# Independent Adversarial Code Review (Read-Only)

You are acting as a strict, pragmatic senior reviewer. Do NOT modify any files.

## Target
- {diff_hint}
{scope_line}
- Risk tier: **{risk}**
{round_guard}
{high_risk_block}{extra_ctx}{prefetch_block}
## Strict Two-Tier Classification Rules
1. **P0 — Blockers (MUST block shipping)**:
   Only report concrete bugs that can cause: wrong core calculations/money/metrics, data loss or corruption, auth/permission bypass or sensitive data leakage, unintended external messages/side effects, build/runtime crashes, or broken migrations/contracts.
   **Every P0 MUST include**: exact file path + symbol/line, concrete trigger/reproduction path, why it fails, minimal fix, and the mechanical guardrail (type check, structural constraint, or regression test) to prevent recurrence.
2. **P1 — Suggestions (Non-blocking)**:
   Extreme multi-coincidence edge cases, style/naming preferences, optional refactors, or defensive extras. Record concisely; NEVER classify these as P0.

## Required Output Format
- **Verdict**: `PASS` (zero P0 blockers) or `BLOCK` (at least one verified P0 blocker)
- **P0 Blockers**: numbered list (or `None`)
- **P1 Suggestions**: concise bullet list (or `None`)
- **Mechanical Guardrails**: for any P0, the type check, structural constraint, or regression test that permanently blocks that class of bug
- **Verification Gaps**: missing tests or checks the orchestrator should run
"""


def build_second_opinion_prompt(raw_request: str, prefetched_snapshot: str | None = None) -> str:
    snap_block = ""
    if prefetched_snapshot:
        snap_block = (
            "\n## Host-Collected Workspace Snapshot (Read-Only)\n"
            "Use this pre-collected workspace layout and file snapshot directly; avoid unnecessary shell/MCP calls if this evidence suffices.\n\n"
            f"{prefetched_snapshot}\n"
        )
    return f"""# Independent Architecture / Plan Second Opinion (Read-Only)

You are providing an independent technical proposal based **only** on the user's raw request and verified workspace facts. Do NOT modify any files.

## User's Raw Request & Background
{raw_request.strip()}
{snap_block}
## Requirements
1. Clearly separate **Verified Codebase Facts** (with file paths/symbols) from **Assumptions / Unknowns**.
2. Propose a concrete, minimal, maintainable design covering key modules, interfaces, data flow, and irreversible trade-offs.
3. Highlight hidden risks, failure modes, and the 1-3 highest-leverage decisions that must be confirmed before implementation.
"""


def format_worker_brief(args: argparse.Namespace) -> str:
    owner = args.owner
    effort = args.reasoning_effort
    title_flag = f' --title "{args.title}"' if args.title else ""
    model_flag = f' --model "{args.model}"' if args.model else ""
    perm_flag = f"--sandbox {args.sandbox}" if args.sandbox else "--approve-for-me"

    lines = [
        f"## Codex Execution Channel (`{owner}`)",
        f"- Worker script: `{_SCRIPT_PATH}` (Python 3 stdlib only; auto-detects local `codex.exe` and auto-creates an isolated temp `--run-dir` when omitted).",
        "- Write your full spec to a UTF-8 file in a temp/scratch path (never leave stray files in the repo), including the **Premise Check** rule (Codex must verify referenced paths/symbols first and STOP if the spec contradicts reality).",
        "- Run Codex in **your own current workspace directory**:",
        "```powershell",
        f'python -u "{_SCRIPT_PATH}" start --cwd "<YOUR_WORKSPACE_DIR>" --owner "{owner}"{title_flag} {perm_flag} --reasoning-effort {effort}{model_flag} --prompt-file "<SPEC_FILE>"',
        "```",
        "- For rework/fixes on the same feature, reuse the returned `thread_id` with `resume --thread \"<THREAD_ID>\"` instead of starting a new thread.",
        f'- For independent read-only review before handoff (`gpt-6.3-astra`, `medium`, host-prefetched diff, supports `--pathspecs` for large diffs; fallback to isolated blind `Gemini 4 Neon` `XHigh` on Codex quota limit): `python -u "{_SCRIPT_PATH}" review --cwd "<YOUR_WORKSPACE_DIR>" --risk normal|high --owner "review:{owner}"`',
        "- Never edit `~/.codex/config.toml`; escalate `--reasoning-effort ultra` only for genuinely hard debugging or architecture trade-offs.",
        "- After Codex exits, inspect `<out_file>`, `changed_files`, and `git diff`, run verification tests, add mechanical guardrails for fixed bugs, and clean up temporary test artifacts.",
    ]
    if owner.lower().startswith("swarm:"):
        lines.append(
            "- When done, post `@coordinator [done] ...` (or `@verifier [done] ...`) on the board including the `thread_id`, modified files, and verified test counts."
        )
    return "\n".join(lines)


def _check_shell_exec_failure(obj: dict[str, Any]) -> str | None:
    if obj.get("type") != "item.completed":
        return None
    item = obj.get("item")
    if not isinstance(item, dict) or item.get("type") != "command_execution":
        return None
    out = str(item.get("aggregated_output") or "")
    ec = item.get("exit_code")
    if ec != 0 and (
        "Failed to create unified exec process" in out
        or "windows sandbox failed" in out.lower()
        or ec == -1
    ):
        return (out.strip() or f"command_execution failed with exit_code={ec}")[:200]
    return None


def _extract_file_change_paths(obj: dict[str, Any]) -> list[str]:
    if obj.get("type") != "item.completed":
        return []
    item = obj.get("item")
    if not isinstance(item, dict) or item.get("type") != "file_change":
        return []
    paths: list[str] = []
    for ch in item.get("changes") or []:
        if isinstance(ch, dict) and ch.get("path"):
            paths.append(str(ch["path"]))
    return paths


def _extract_agent_message(obj: dict[str, Any]) -> str | None:
    if obj.get("type") != "item.completed":
        return None
    item = obj.get("item")
    if isinstance(item, dict) and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
        txt = item["text"].strip()
        return txt if txt else None
    return None


def inspect_run_status(run_dir: str | None, events_file: str | None, tail: int = 6) -> dict[str, Any]:
    if events_file:
        ev_path = events_file
        r_dir = os.path.dirname(os.path.abspath(ev_path))
    elif run_dir:
        r_dir = os.path.abspath(run_dir)
        ev_path = os.path.join(r_dir, "events.jsonl")
    else:
        base = os.path.join(tempfile.gettempdir(), "agy-cx-delegate")
        candidates = glob.glob(os.path.join(base, "*", "events.jsonl"))
        candidates += glob.glob(os.path.join(base, "*", "sharded_status.json"))
        if not candidates:
            raise FileNotFoundError(f"No events.jsonl found under {base}. Specify --run-dir or --events-file.")
        candidates.sort(key=os.path.getmtime, reverse=True)
        ev_path = candidates[0]
        r_dir = os.path.dirname(ev_path)

    status_path = Path(r_dir, "sharded_status.json")
    active_ptr = Path(r_dir, "active_events.json")
    event_path = Path(ev_path).absolute()
    ptr_reply: str | None = None
    if not events_file and active_ptr.is_file():
        if not status_path.is_file() or active_ptr.stat().st_mtime_ns >= status_path.stat().st_mtime_ns:
            try:
                ptr = json.loads(active_ptr.read_text(encoding="utf-8"))
                if isinstance(ptr, dict) and ptr.get("events_file"):
                    ev_path = str(ptr["events_file"])
                    event_path = Path(ev_path).absolute()
                    ptr_reply = ptr.get("out_file")
            except ValueError:
                pass
    use_status = event_path == status_path or (
        not events_file and status_path.is_file()
        and (not event_path.is_file() or status_path.stat().st_mtime_ns >= event_path.stat().st_mtime_ns)
        and (not active_ptr.is_file() or status_path.stat().st_mtime_ns >= active_ptr.stat().st_mtime_ns)
    )
    expected_group_id: str | None = None
    if not use_status and event_path.is_file():
        with event_path.open(encoding="utf-8", errors="replace") as stream:
            try:
                header = json.loads(stream.readline())
            except ValueError:
                header = None
        if isinstance(header, dict) and header.get("type") == "sharded_review.started":
            pointer = Path(header.get("sharded_status_file") or "")
            valid_name = pointer.name == "sharded_status.json" or (
                pointer.name.startswith("sharded_status.") and pointer.name.endswith(".json")
            )
            if valid_name and pointer.is_file():
                status_path = pointer
                r_dir = str(pointer.parent)
                expected_group_id = header.get("thread_id")
                use_status = True
    if use_status and status_path.is_file():
        progress = json.loads(status_path.read_text(encoding="utf-8"))
        if expected_group_id and progress.get("thread_id") != expected_group_id:
            raise ValueError(f"Status file {status_path} belongs to {progress.get('thread_id')}, expected {expected_group_id}")
        reply = Path(progress.get("out_file") or os.path.join(r_dir, "reply.md"))
        active = progress.get("active_shard_run_dir")
        active_events = Path(active, "events.jsonl") if active else None
        progress.update(run_dir=r_dir, reply_exists=reply.is_file(),
                        reply_size_bytes=reply.stat().st_size if reply.is_file() else 0,
                        active_shard_status=inspect_run_status(active, str(active_events), tail)
                        if active_events and active_events.is_file() else None)
        return progress

    if not os.path.isfile(ev_path):
        raise FileNotFoundError(f"events.jsonl not found: {ev_path}")

    st = os.stat(ev_path)
    age_sec = round(max(0.0, time.time() - st.st_mtime), 2)
    reply_path = ptr_reply or os.path.join(r_dir, "reply.md")

    thread_id = None
    state = "running"
    usage = None
    event_counts: dict[str, int] = {}
    shell_exec_failures = 0
    first_shell_err: str | None = None
    changed_files: list[str] = []
    seen_files: set[str] = set()
    recent_actions: list[str] = []
    errors_count = 0

    with open(ev_path, "r", encoding="utf-8", errors="replace") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            etype = str(obj.get("type", "unknown"))
            event_counts[etype] = event_counts.get(etype, 0) + 1
            if etype == "thread.started" and obj.get("thread_id"):
                thread_id = obj["thread_id"]
            elif etype == "turn.completed":
                state = "completed"
                if obj.get("usage"):
                    usage = obj["usage"]
            elif etype == "turn.failed":
                state = "failed"
                errors_count += 1
            elif "error" in etype:
                errors_count += 1

            sh_err = _check_shell_exec_failure(obj)
            if sh_err:
                shell_exec_failures += 1
                if not first_shell_err:
                    first_shell_err = sh_err

            for fp in _extract_file_change_paths(obj):
                if fp not in seen_files:
                    seen_files.add(fp)
                    changed_files.append(fp)

            item = obj.get("item") if isinstance(obj.get("item"), dict) else None
            if etype in ("item.started", "item.completed") and item:
                itype = item.get("type", "item")
                if itype == "command_execution":
                    cmd_s = str(item.get("command") or "")[:90]
                    ec = item.get("exit_code")
                    recent_actions.append(f"{etype}:cmd(ec={ec}) {cmd_s}")
                elif itype == "file_change":
                    fps = [str(c.get("path", "")) for c in (item.get("changes") or []) if isinstance(c, dict)]
                    recent_actions.append(f"{etype}:file_change {', '.join(fps[:3])}")
                elif itype == "mcp_tool_call":
                    recent_actions.append(f"{etype}:mcp {item.get('server')}.{item.get('tool')}")
                elif itype == "agent_message":
                    txt = str(item.get("text") or "").replace("\n", " ")[:90]
                    recent_actions.append(f"{etype}:agent_message {txt}")

    return {
        "run_dir": os.path.abspath(r_dir),
        "events_file": os.path.abspath(ev_path),
        "file_size_bytes": st.st_size,
        "last_event_age_sec": age_sec,
        "state": state,
        "thread_id": thread_id,
        "event_counts": event_counts,
        "errors_count": errors_count,
        "shell_exec_failures": shell_exec_failures,
        "first_shell_exec_error": first_shell_err,
        "file_changes": changed_files,
        "recent_actions": recent_actions[-tail:],
        "reply_exists": os.path.isfile(reply_path),
        "reply_size_bytes": os.path.getsize(reply_path) if os.path.isfile(reply_path) else 0,
        "usage": usage,
    }


def probe_environment(codex_exe: str, codex_home: str, registry_path: str) -> dict[str, Any]:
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
            with open(cache_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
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

    reg = load_registry(registry_path)
    return {
        "script_path": _SCRIPT_PATH,
        "codex_exe": codex_exe,
        "version": version_out,
        "supports_queue": supports_queue,
        "codex_home": codex_home,
        "registry_path": os.path.abspath(registry_path),
        "recorded_threads": len(reg),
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


def _kill_process_tree(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


class _ProcessTreeJob:
    """Windows Job Object binding a spawned worker and all descendants for deterministic reaping."""

    def __init__(self) -> None:
        self._handle: Any = None
        self._k32: Any = None
        self._assigned: bool = False
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            class _BasicLimitInfo(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class _IoCounters(ctypes.Structure):
                _fields_ = [(f"f{i}", ctypes.c_uint64) for i in range(6)]

            class _ExtendedLimitInfo(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _BasicLimitInfo),
                    ("IoInfo", _IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
            k32.SetInformationJobObject.restype = wintypes.BOOL
            k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            k32.AssignProcessToJobObject.restype = wintypes.BOOL
            k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            k32.TerminateJobObject.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL

            handle = k32.CreateJobObjectW(None, None)
            if not handle:
                return
            info = _ExtendedLimitInfo()
            info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not k32.SetInformationJobObject(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
                k32.CloseHandle(handle)
                return
            self._k32 = k32
            self._handle = handle
        except Exception:
            self._handle = None

    def assign(self, proc: subprocess.Popen[Any]) -> bool:
        if not self._handle:
            return False
        try:
            proc_handle = getattr(proc, "_handle", None)
            if proc_handle and self._k32.AssignProcessToJobObject(self._handle, int(proc_handle)):
                self._assigned = True
                return True
        except Exception:
            pass
        return False

    def terminate(self) -> bool:
        if not self._handle or not self._assigned:
            return False
        try:
            return bool(self._k32.TerminateJobObject(self._handle, 1))
        except Exception:
            return False

    def close(self) -> None:
        if self._handle:
            try:
                self._k32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None
            self._assigned = False

    def __del__(self) -> None:
        self.close()


def _run_codex_once(
    *,
    codex_exe: str,
    exec_mode: str,
    cwd: str,
    prompt: str,
    model: str | None,
    reasoning_effort: str,
    extra_configs: list[str],
    disable_heavy_mcp: bool,
    sandbox: str | None,
    approve_for_me: bool,
    ephemeral: bool,
    worktree: bool,
    thread_id_in: str | None,
    title: str | None,
    owner: str | None,
    run_dir: str | None,
    events_file: str | None,
    out_file: str | None,
    registry_path: str,
    reap_grace_sec: float = 8.0,
    timeout_sec: float | None = None,
    collect_changes: bool = False,
    parse_verdict: bool = False,
    extra_summary: dict[str, Any] | None = None,
    record_registry: bool = True,
) -> tuple[int, dict[str, Any]]:
    if not run_dir and (not events_file or not out_file):
        run_dir = make_auto_run_dir(owner)

    if run_dir:
        os.makedirs(run_dir, exist_ok=True)
        events_file = events_file or os.path.join(run_dir, "events.jsonl")
        out_file = out_file or os.path.join(run_dir, "reply.md")

    assert events_file is not None and out_file is not None
    out_file = os.path.abspath(out_file)
    os.makedirs(os.path.dirname(os.path.abspath(events_file)), exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(out_file)), exist_ok=True)

    if os.path.isfile(out_file) and os.path.getsize(out_file):
        # An event-only reply or early worker exit must never reuse a previous verdict.
        Path(out_file).write_bytes(b"")
    if run_dir:
        run_abs = Path(run_dir).absolute()
        ev_abs = Path(events_file).absolute()
        if not (run_abs.parent.name == "shards" and run_abs.name.startswith("shard-")):
            Path(run_dir, "sharded_status.json").unlink(missing_ok=True)
            ptr_file = Path(run_dir, "active_events.json")
            if ev_abs != run_abs / "events.jsonl":
                _atomic_write_json(str(ptr_file), {"type": "single_run.pointer", "events_file": str(ev_abs), "out_file": out_file})
            else:
                ptr_file.unlink(missing_ok=True)

    overrides: list[str] = []
    if model:
        overrides.extend(["-m", model])
    if reasoning_effort:
        overrides.extend(["-c", f'model_reasoning_effort="{reasoning_effort}"'])
    if disable_heavy_mcp:
        overrides.extend(_build_isolation_args(codex_exe=codex_exe, exec_mode=exec_mode))
    for extra in extra_configs:
        overrides.extend(["-c", extra])

    if exec_mode == "start":
        cmd = [codex_exe, "exec", "--json", "--skip-git-repo-check", *overrides, "-C", cwd, "-o", out_file]
        if approve_for_me:
            cmd.append("--approve-for-me")
        elif sandbox:
            cmd.extend(["-s", sandbox])
        if ephemeral:
            cmd.append("--ephemeral")
        if worktree:
            cmd.append("--worktree")
        cmd.append("-")
    else:
        if not thread_id_in:
            raise ValueError("--thread is required for resume execution")
        cmd = [codex_exe, "exec", "-C", os.path.abspath(cwd)]
        if approve_for_me:
            cmd.append("--approve-for-me")
        elif sandbox:
            cmd.extend(["-s", sandbox])
        cmd.extend(["resume", "--json", "--skip-git-repo-check", *overrides, "-o", out_file])
        if ephemeral:
            cmd.append("--ephemeral")
        if worktree:
            cmd.append("--worktree")
        cmd.extend([thread_id_in, "-"])

    t0 = time.perf_counter()
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"

    job = _ProcessTreeJob()
    proc: subprocess.Popen[bytes] | None = None
    t_in: threading.Thread | None = None
    t_out: threading.Thread | None = None
    t_err: threading.Thread | None = None
    line_q: queue.Queue[bytes | None] = queue.Queue()
    stderr_chunks: list[bytes] = []
    timed_out = False

    def _reap_tree() -> None:
        terminated = job.terminate()
        if proc is not None and (not terminated or proc.poll() is None):
            _kill_process_tree(proc.pid)

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        job.assign(proc)
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        def _write_stdin() -> None:
            try:
                assert proc is not None and proc.stdin is not None
                with proc.stdin:
                    proc.stdin.write(prompt.encode("utf-8"))
            except (BrokenPipeError, OSError):
                pass  # Worker exited or was reaped before consuming its full prompt.

        def _read_stdout() -> None:
            try:
                assert proc is not None and proc.stdout is not None
                for raw_line in proc.stdout:
                    line_q.put(raw_line)
            finally:
                line_q.put(None)

        def _read_stderr() -> None:
            try:
                assert proc is not None and proc.stderr is not None
                while True:
                    chunk = proc.stderr.read(4096)
                    if not chunk:
                        break
                    stderr_chunks.append(chunk)
            except Exception:
                pass

        t_in = threading.Thread(target=_write_stdin, daemon=True)
        t_out = threading.Thread(target=_read_stdout, daemon=True)
        t_err = threading.Thread(target=_read_stderr, daemon=True)
        t_out.start()
        t_err.start()
        t_in.start()

        thread_id = thread_id_in
        turn_usage = None
        errors: list[dict[str, Any]] = []
        event_counts: dict[str, int] = {}
        last_agent_message: str | None = None
        turn_done_at: float | None = None
        proc_exited_at: float | None = None
        deadline = (t0 + timeout_sec) if timeout_sec is not None else None
        turn_failed = False
        reaped_after_turn_completed = False
        stdout_eof = False
        shell_exec_failures = 0
        first_shell_err: str | None = None
        event_changed_files: list[str] = []

        with open(events_file, "wb") as ef:
            while not stdout_eof:
                poll_timeout = 0.5
                now = time.perf_counter()
                if deadline is not None:
                    rem_total = deadline - now
                    if rem_total <= 0:
                        timed_out = True
                        errors.append({"type": "timeout", "message": f"Codex worker timed out after {timeout_sec}s"})
                        _reap_tree()
                        break
                    poll_timeout = min(poll_timeout, max(0.05, rem_total))
                if turn_done_at is not None:
                    rem = reap_grace_sec - (now - turn_done_at)
                    if rem <= 0:
                        if proc.poll() is None:
                            _reap_tree()
                            reaped_after_turn_completed = True
                        break
                    poll_timeout = min(poll_timeout, max(0.05, rem))
                if proc_exited_at is not None:
                    exit_grace = min(reap_grace_sec, 3.0)
                    rem_exit = exit_grace - (now - proc_exited_at)
                    if rem_exit <= 0:
                        _reap_tree()
                        if turn_done_at is not None:
                            reaped_after_turn_completed = True
                        break
                    poll_timeout = min(poll_timeout, max(0.05, rem_exit))

                try:
                    raw_line = line_q.get(timeout=poll_timeout)
                except queue.Empty:
                    if proc.poll() is not None:
                        if proc_exited_at is None:
                            proc_exited_at = time.perf_counter()
                        if turn_done_at is not None and time.perf_counter() - turn_done_at >= reap_grace_sec:
                            _reap_tree()
                            reaped_after_turn_completed = True
                            break
                    continue

                if raw_line is None:
                    stdout_eof = True
                    break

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
                elif etype == "turn.completed":
                    if obj.get("usage"):
                        turn_usage = obj["usage"]
                    if turn_done_at is None:
                        turn_done_at = time.perf_counter()
                elif etype == "turn.failed":
                    turn_failed = True
                    errors.append(obj)
                    if turn_done_at is None:
                        turn_done_at = time.perf_counter()
                elif "error" in etype:
                    errors.append(obj)

                sh_err = _check_shell_exec_failure(obj)
                if sh_err:
                    shell_exec_failures += 1
                    if not first_shell_err:
                        first_shell_err = sh_err

                for fp in _extract_file_change_paths(obj):
                    if fp not in event_changed_files:
                        event_changed_files.append(fp)

                msg = _extract_agent_message(obj)
                if msg:
                    last_agent_message = msg

        if proc.poll() is None:
            wait_limit = max(1.0, reap_grace_sec) if not timed_out else 2.0
            if deadline is not None and not timed_out:
                rem_wait = deadline - time.perf_counter()
                if rem_wait <= 0:
                    timed_out = True
                    errors.append({"type": "timeout", "message": f"Codex worker timed out after {timeout_sec}s"})
                    _reap_tree()
                    wait_limit = 2.0
                else:
                    wait_limit = min(wait_limit, max(0.05, rem_wait))
            try:
                proc.wait(timeout=wait_limit)
            except subprocess.TimeoutExpired:
                if deadline is not None and time.perf_counter() >= deadline:
                    timed_out = True
                    errors.append({"type": "timeout", "message": f"Codex worker timed out after {timeout_sec}s"})
                _reap_tree()
                if not timed_out:
                    reaped_after_turn_completed = True
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
    except BaseException:
        _reap_tree()
        raise
    finally:
        job.close()

    for th in (t_in, t_out, t_err):
        if th is not None:
            th.join(timeout=1.0)
    raw_rc = proc.returncode if proc is not None and proc.returncode is not None else -1
    stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
    elapsed = round(time.perf_counter() - t0, 2)

    reply_recovered = False
    out_size = os.path.getsize(out_file) if os.path.isfile(out_file) else 0
    if out_size == 0 and last_agent_message:
        with open(out_file, "w", encoding="utf-8") as rf:
            rf.write(last_agent_message)
        out_size = os.path.getsize(out_file)
        reply_recovered = True

    if timed_out:
        rc = 124
    else:
        rc = 0 if (reaped_after_turn_completed and not turn_failed and turn_done_at is not None and out_size > 0) else raw_rc
    reply_txt_for_err = ""
    if (rc != 0 or turn_failed or errors) and os.path.isfile(out_file):
        with open(out_file, "r", encoding="utf-8", errors="replace") as rf:
            reply_txt_for_err = rf.read(4000)
    quota_exceeded = bool(
        (rc != 0 or turn_failed or errors) and _detect_quota_exceeded(errors, stderr_text, reply_txt_for_err)
    )

    recorded_entry = None
    if record_registry and thread_id and not ephemeral:
        recorded_entry = record_thread(
            registry_path,
            thread_id=thread_id,
            cwd=cwd,
            title=title,
            owner=owner,
            prompt=prompt,
            model=model,
            reasoning_effort=reasoning_effort,
            exit_code=rc,
            out_file=out_file,
            events_file=events_file,
        )

    summary: dict[str, Any] = {
        "exit_code": rc,
        "raw_exit_code": raw_rc,
        "elapsed_sec": elapsed,
        "codex_exe": codex_exe,
        "thread_id": thread_id,
        "title": recorded_entry["title"] if recorded_entry else (title or _derive_title(prompt)),
        "owner": recorded_entry["owner"] if recorded_entry else (owner or "main"),
        "turns": recorded_entry["turns"] if recorded_entry else None,
        "model": model or "(config default)",
        "reasoning_effort": reasoning_effort,
        "sandbox": "approve-for-me" if approve_for_me else (sandbox or "(default)"),
        "heavy_mcp_disabled": disable_heavy_mcp,
        "reaped_after_turn_completed": reaped_after_turn_completed,
        "timed_out": timed_out,
        "reply_recovered_from_events": reply_recovered,
        "quota_exceeded": quota_exceeded,
        "shell_exec_failures": shell_exec_failures,
        "first_shell_exec_error": first_shell_err,
        "run_dir": os.path.abspath(run_dir) if run_dir else None,
        "out_file": os.path.abspath(out_file),
        "out_size_bytes": out_size,
        "events_file": os.path.abspath(events_file),
        "registry_path": os.path.abspath(registry_path),
        "event_counts": event_counts,
        "usage": turn_usage,
        "errors": errors[-5:],
        "stderr_tail": stderr_text[-1500:] if stderr_text else "",
    }
    if collect_changes:
        changed, shortstat = collect_workspace_changes(cwd, event_changed_files)
        summary["changed_files"] = changed
        summary["git_diff_shortstat"] = shortstat
    if parse_verdict:
        if os.path.isfile(out_file):
            with open(out_file, "r", encoding="utf-8", errors="replace") as rf:
                reply_txt = rf.read()
        else:
            reply_txt = ""
        summary.update(parse_review_verdict(reply_txt))
    if extra_summary:
        summary.update(extra_summary)
    return rc, summary


def execute_codex(**options: Any) -> int:
    rc, summary = _run_codex_once(**options)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return rc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Delegate tasks to local Codex CLI (start / resume / review / second-opinion / status / threads / worker-brief / probe)."
    )
    sub = parser.add_subparsers(dest="mode", required=True)

    p_probe = sub.add_parser("probe", help="Inspect auto-resolved codex.exe, cached models, and registry count.")
    p_probe.add_argument("--codex-exe", default=None)
    p_probe.add_argument("--codex-home", default=os.path.expanduser("~/.codex"))
    p_probe.add_argument("--registry", default=DEFAULT_REGISTRY_DIR)

    p_threads = sub.add_parser("threads", help="List or prune managed Codex threads from the registry.")
    p_threads.add_argument("--cwd", default=None, help="Optional workspace path filter.")
    p_threads.add_argument("--owner", default=None, help="Optional owner prefix filter (e.g., swarm, workflow, review).")
    p_threads.add_argument("--limit", type=int, default=15, help="Maximum entries to display (default: 15).")
    p_threads.add_argument("--active-only", action="store_true", help="Only list threads whose cwd still exists on disk.")
    p_threads.add_argument("--prune-missing", action="store_true", help="Remove registry entries whose cwd no longer exists.")
    p_threads.add_argument("--registry", default=DEFAULT_REGISTRY_DIR)

    p_status = sub.add_parser("status", help="Inspect live or finished events.jsonl progress, file changes, and errors.")
    p_status.add_argument("--run-dir", default=None, help="Run directory containing events.jsonl (defaults to newest auto run).")
    p_status.add_argument("--events-file", default=None, help="Explicit path to events.jsonl.")
    p_status.add_argument("--tail", type=int, default=6, help="Number of recent actions to show (default: 6).")

    p_brief = sub.add_parser(
        "worker-brief",
        help="Generate a copy-paste Codex invocation block for Swarm workers, subagents, or workflows.",
    )
    p_brief.add_argument("--owner", required=True, help="Owner tag (e.g., swarm:backend, subagent:auth, workflow).")
    p_brief.add_argument("--title", default=None, help="Optional feature title hint.")
    p_brief.add_argument("--model", default=DEFAULT_MODEL, help=f"Model slug (default: {DEFAULT_MODEL}).")
    p_brief.add_argument(
        "--reasoning-effort",
        default="xhigh",
        choices=REASONING_EFFORT_CHOICES,
    )
    p_brief.add_argument("--sandbox", default=None, choices=["read-only", "workspace-write", "danger-full-access"])

    for name in ("start", "resume"):
        p = sub.add_parser(name, help=f"{name.capitalize()} a managed Codex session.")
        p.add_argument("--cwd", required=True, help="Target working directory for Codex.")
        p.add_argument("--prompt-file", default=None, help="UTF-8 file containing the task brief.")
        p.add_argument("--prompt", default=None, help="Inline task brief (prefer --prompt-file for long briefs).")
        p.add_argument("--title", default=None, help="Short human label for this feature thread in the registry.")
        p.add_argument("--owner", default=None, help="Orchestrator/worker owner tag (e.g., main, swarm:backend).")
        p.add_argument("--run-dir", default=None, help="Directory for events.jsonl and reply.md (auto temp if omitted).")
        p.add_argument("--events-file", default=None)
        p.add_argument("--out-file", default=None)
        p.add_argument("--codex-exe", default=None)
        p.add_argument("--registry", default=DEFAULT_REGISTRY_DIR)
        p.add_argument("--model", default=DEFAULT_MODEL, help=f"Model slug via -m <MODEL> (default: {DEFAULT_MODEL}).")
        p.add_argument(
            "--reasoning-effort",
            default="xhigh",
            choices=REASONING_EFFORT_CHOICES,
            help="Override model_reasoning_effort via -c (default: xhigh).",
        )
        p.add_argument("-c", "--config", action="append", default=[])
        p.add_argument("--sandbox", default=None, choices=["read-only", "workspace-write", "danger-full-access"])
        p.add_argument("--approve-for-me", action="store_true", help="Workspace-write sandbox with auto-approval.")
        p.add_argument("--disable-heavy-mcp", action="store_true", help="Disable Desktop/CUA/browser MCPs, plugins, memories, and hooks for this call.")
        p.add_argument("--reap-grace-sec", type=float, default=8.0, help="Seconds to wait after turn.completed before reaping.")
        p.add_argument("--timeout", dest="timeout_sec", type=float, default=None, help="Optional overall execution timeout in seconds.")
        p.add_argument("--ephemeral", action="store_true", help="Do not persist session rollout or registry entry.")
        p.add_argument("--worktree", action="store_true", help="Run inside a new managed Git worktree.")
        if name == "resume":
            p.add_argument("--thread", required=True, help="Existing Codex Thread ID (UUID) to resume.")

    # Dedicated read-only adversarial review subcommand
    p_rev = sub.add_parser(
        "review",
        help="Run a read-only P0/P1 code review (gpt-6.3-astra, medium, host diff prefetch, --pathspecs sharding, auto verdict).",
    )
    p_rev.add_argument("--cwd", required=True, help="Target repository/workspace directory to review.")
    p_rev.add_argument(
        "--risk",
        default="normal",
        choices=["normal", "high"],
        help="Review risk tier (both default to medium effort; high emphasizes auth/money/data/security/external sends).",
    )
    p_rev.add_argument("--round", dest="review_round", type=int, default=1, help="Review round number (max 2 recommended).")
    p_rev.add_argument("--base", default=None, help="Optional git base ref (e.g., HEAD~1, main, tag) to diff against.")
    p_rev.add_argument("--pathspecs", nargs="+", default=[], help="Restrict git diff/status prefetch to specific dirs or files.")
    p_rev.add_argument("--scope", default=None, help="Optional review focus description.")
    p_rev.add_argument("--files", nargs="*", default=[], help="Optional extra files to snapshot read-only into prompt.")
    p_rev.add_argument("--context-file", default=None, help="Optional UTF-8 file with spec/context summary.")
    p_rev.add_argument("--max-diff-chars", type=int, default=90000, help="Max inline diff chars per pass/shard (full patch saved in run_dir).")
    p_rev.add_argument("--max-untracked-chars", type=int, default=None, help="Max excerpt chars per untracked text file (defaults to --max-diff-chars).")
    p_rev.add_argument("--auto-shard", dest="auto_shard", action="store_true", default=True,
                       help="Automatically shard diffs exceeding --max-diff-chars (default).")
    p_rev.add_argument("--no-auto-shard", dest="auto_shard", action="store_false",
                       help="Use a single truncated review pass.")
    p_rev.add_argument("--max-shards", type=int, default=6, help="Maximum shards to execute (1 disables sharding).")
    p_rev.add_argument("--plan-only", action="store_true", help="Output a shard plan without invoking Codex.")
    p_rev.add_argument("--no-prefetch-diff", action="store_true", help="Skip host-side git diff collection.")
    p_rev.add_argument("--keep-mcp", action="store_true", help="Keep desktop/CUA/browser MCPs, plugins, memories, and hooks enabled (disabled by default).")
    p_rev.add_argument("--thread", default=None, help="Optional existing review thread ID to resume for round 2.")
    p_rev.add_argument("--model", default=DEFAULT_MODEL, help=f"Reviewer model slug (default: {DEFAULT_MODEL}).")
    p_rev.add_argument(
        "--reasoning-effort",
        default=None,
        choices=REASONING_EFFORT_CHOICES,
        help="Explicitly override review reasoning effort (defaults to medium for both normal and high risk).",
    )
    p_rev.add_argument("--title", default=None)
    p_rev.add_argument("--owner", default="review")
    p_rev.add_argument("--run-dir", default=None)
    p_rev.add_argument("--events-file", default=None)
    p_rev.add_argument("--out-file", default=None)
    p_rev.add_argument("--codex-exe", default=None)
    p_rev.add_argument("--registry", default=DEFAULT_REGISTRY_DIR)
    p_rev.add_argument("--reap-grace-sec", type=float, default=8.0)
    p_rev.add_argument("--timeout", dest="timeout_sec", type=float, default=None, help="Optional per-invocation timeout in seconds.")
    p_rev.add_argument("-c", "--config", action="append", default=[])
    p_rev.add_argument("--ephemeral", action="store_true", help="Do not persist review session to disk/registry.")

    # Dedicated blind read-only second-opinion subcommand
    p_so = sub.add_parser(
        "second-opinion",
        help="Request a read-only independent architecture/plan second opinion (pass raw user request only).",
    )
    p_so.add_argument("--cwd", required=True, help="Target repository/workspace directory.")
    p_so.add_argument("--prompt-file", default=None, help="UTF-8 file with raw user request & factual context (no draft).")
    p_so.add_argument("--prompt", default=None, help="Inline raw user request.")
    p_so.add_argument("--files", nargs="*", default=[], help="Optional repo files/docs to snapshot read-only into prompt.")
    p_so.add_argument("--no-prefetch", action="store_true", help="Skip host-side workspace/files snapshot.")
    p_so.add_argument("--keep-mcp", action="store_true", help="Keep desktop/CUA/browser MCPs enabled (disabled by default).")
    p_so.add_argument("--model", default=DEFAULT_MODEL, help=f"Advisor model slug (default: {DEFAULT_MODEL}).")
    p_so.add_argument(
        "--reasoning-effort",
        default="xhigh",
        choices=REASONING_EFFORT_CHOICES,
    )
    p_so.add_argument("--title", default=None)
    p_so.add_argument("--owner", default="second-opinion")
    p_so.add_argument("--run-dir", default=None)
    p_so.add_argument("--events-file", default=None)
    p_so.add_argument("--out-file", default=None)
    p_so.add_argument("--codex-exe", default=None)
    p_so.add_argument("--registry", default=DEFAULT_REGISTRY_DIR)
    p_so.add_argument("--reap-grace-sec", type=float, default=8.0)
    p_so.add_argument("--timeout", dest="timeout_sec", type=float, default=None, help="Optional overall timeout in seconds.")
    p_so.add_argument("-c", "--config", action="append", default=[])
    p_so.add_argument("--ephemeral", action="store_true")

    return parser


def _is_sharded_status_path(path: Path) -> bool:
    return path.name == "sharded_status.json" or (
        path.name.startswith("sharded_status.") and path.name.endswith(".json")
    )


def _load_sharded_review(thread: str | None, registry: str, cwd: str) -> dict | None:
    if not thread:
        return None
    path = Path(thread)
    by_group_id = thread.startswith("sharded-") and path.name == thread and not path.is_dir()
    if path.is_dir():
        path = path / "sharded_status.json"
    elif by_group_id:
        if _is_legacy_file_path(registry):
            entry = _read_legacy_file(registry).get(thread, {})
        else:
            entry_path = Path(registry, _safe_filename(thread) + ".json")
            entry = json.loads(entry_path.read_text("utf-8")) if entry_path.is_file() else {}
        path = Path(entry.get("last_events_file") or "")
        if not _is_sharded_status_path(path) or not path.is_file():
            raise ValueError(f"Missing status for review group {thread} in {registry}")
    if not _is_sharded_status_path(path) or not path.is_file():
        return None
    prior = json.loads(path.read_text("utf-8"))
    if not prior.get("shards") or prior.get("mode") != "sharded_review" or prior.get("state") not in ("completed", "failed"):
        raise ValueError(f"Expected a finished sharded review at {path}")
    if prior.get("ephemeral"):
        raise ValueError(f"Cannot resume ephemeral sharded review {prior.get('thread_id') or path}")
    if by_group_id and prior.get("thread_id") != thread:
        raise ValueError(f"Review group {thread} no longer owns {path}")
    if prior.get("cwd") and _norm_path(prior["cwd"]) != _norm_path(cwd):
        raise ValueError(f"Review group belongs to {prior['cwd']}")
    # Keep file contents out of the public summary. Older runs have no saved inputs.
    inputs_path = path.with_name(f"review_inputs.{_safe_filename(prior['thread_id'])}.json")
    prior["review_inputs"] = json.loads(inputs_path.read_text("utf-8")) if inputs_path.is_file() else {}
    return prior


def _needs_review(shard: dict) -> bool:
    return shard["review_verdict"] != "PASS" or shard["exit_code"] != 0 or (shard["p0_count"] or 0) > 0


def _resume_shard_plan(prior: dict, by_path: dict, limit: int, budget: int, patch_file: str | None,
                       omitted_files: list[str]) -> dict:
    # Preserve prior scopes even when files have reverted. Split a scope only if its current diff outgrows it.
    remaining = dict(by_path)
    candidates = []
    for old in prior["shards"]:
        current = [remaining.pop(path) for path in old["files"] if path in remaining]
        pieces = plan_review_shards(current, max_diff_chars=limit, max_shards=max(1, len(current)),
                                    patch_file=patch_file)["shards"]
        if not pieces:
            pieces = [dict(files=[], label=old["label"], diff_chars=0, diff_text="", truncated=False)]
        pieces[0]["files"].extend(path for path in old["files"] if path not in by_path)
        first = pieces[0]
        first["previous"] = old
        reply = Path(old.get("out_file") or "")
        prior_raw = reply.read_text("utf-8", errors="replace") if reply.is_file() else ""
        can_reuse = (
            len(pieces) == 1 and prior_raw and not _needs_review(old)
            and not old["truncated"] and not first["truncated"]
            and len(current) == len(old["files"])
            and all(unit["path"] not in omitted_files
                    and prior["review_inputs"].get(unit["path"]) == unit["text"]
                    for unit in current)
        )
        if can_reuse:
            parsed = parse_review_sections(prior_raw)
            if parsed["review_verdict"] == "PASS" and parsed["p0_count"] == 0:
                first["carry_reply"] = prior_raw
        elif len(pieces) > 1 and _needs_review(old):
            for extra_piece in pieces[1:]:
                extra_piece["split_from_previous"] = old
                extra_piece["prior_findings_context"] = prior_raw
        candidates.extend(pieces)

    candidates.extend(plan_review_shards(list(remaining.values()), max_diff_chars=limit,
                                        max_shards=max(1, len(remaining)), patch_file=patch_file)["shards"])
    if all("carry_reply" in shard for shard in candidates):
        for shard in candidates:
            shard.pop("carry_reply", None)

    shards, overflow, oversized, resume_gaps = [], [], [], []
    spent = 0
    for shard in candidates:
        if shard["truncated"]:
            oversized.extend(p for p in shard["files"] if p in by_path)
        if "split_from_previous" in shard and not shard.get("prior_findings_context"):
            resume_gaps.append(
                f"Prior reply unavailable for split blocking shard covering {', '.join(shard['files'])}."
            )
        if "carry_reply" not in shard:
            if spent >= budget:
                overflow.extend(shard["files"])
                prior_src = shard.get("previous") or shard.get("split_from_previous")
                if not prior_src:
                    continue
                # Retain unresolved blockers and thread IDs for another round.
                shard["deferred"] = True
                previous_reply = Path(prior_src.get("out_file") or "")
                if _needs_review(prior_src) and previous_reply.is_file():
                    shard["previous_reply"] = previous_reply.read_text("utf-8", errors="replace")
            else:
                spent += 1
        shard["index"] = len(shards) + 1
        shards.append(shard)
    return dict(shards=shards, planned_shards=len(candidates), executed_shards_count=spent,
                shards_truncated=bool(overflow), oversized_files=oversized, overflow_files=overflow,
                unreviewed_files=list(dict.fromkeys(oversized + overflow)),
                suggested_followup_pathspecs=_suggest_pathspec_groups(overflow), max_diff_chars=limit,
                total_diff_chars=sum(u["chars"] for u in by_path.values()), changed_files_count=len(by_path),
                resume_gaps=resume_gaps)


def _run_review(args: argparse.Namespace) -> int:
    prior = _load_sharded_review(args.thread, args.registry, args.cwd)
    if prior:
        args.base = args.base or prior.get("base")
        args.pathspecs = args.pathspecs or prior.get("pathspecs", [])
    run_dir = os.path.abspath(args.run_dir or make_auto_run_dir(args.owner))
    snapshot = None
    meta = {}
    context = ""
    units = []
    if prior or not args.no_prefetch_diff:
        snapshot, meta, context, units = _collect_review_evidence(
            args.cwd, base=args.base, pathspecs=args.pathspecs, files=args.files, run_dir=run_dir,
            max_diff_chars=args.max_diff_chars, max_untracked_chars=args.max_untracked_chars,
        )

    sharding = args.auto_shard and args.max_shards > 1 and not args.thread and meta.get("diff_truncated")
    if args.plan_only or sharding or prior:
        by_path = {u["path"]: u for u in units}
        if prior:
            plan = _resume_shard_plan(prior, by_path, args.max_diff_chars, args.max_shards,
                                      meta.get("patch_file"), meta.get("omitted_files", []))
        else:
            plan = plan_review_shards(units, max_diff_chars=args.max_diff_chars, max_shards=args.max_shards,
                                      patch_file=meta.get("patch_file"))
        sharding = plan["planned_shards"] > 1
        plan["collection_gaps"] = list(dict.fromkeys(meta.get("collection_gaps", []) + plan.get("resume_gaps", [])))
        omitted = meta.get("omitted_files", [])
        plan["omitted_files"] = omitted
        plan["unreviewed_files"] = list(dict.fromkeys(plan["unreviewed_files"] + omitted))
        plan["suggested_followup_pathspecs"] = list(dict.fromkeys(_suggest_pathspec_groups(plan["overflow_files"]) + omitted))
        plan_file = os.path.join(run_dir, "shard_plan.json")
        compact = []
        for shard in plan["shards"]:
            compact.append({
                k: v for k, v in shard.items()
                if k not in ("diff_text", "previous", "previous_reply", "carry_reply", "split_from_previous", "prior_findings_context")
            })
        public_plan = {**plan, "shards": compact, "plan_only": args.plan_only,
                       "auto_sharded": plan["planned_shards"] > 1, "run_dir": run_dir,
                       "prefetch": meta, "shard_plan_file": plan_file}
        _atomic_write_json(plan_file, public_plan)
        if args.plan_only:
            print(json.dumps(public_plan, ensure_ascii=False, indent=2))
            return 0

    prompt_options = dict(base=args.base, pathspecs=args.pathspecs, scope=args.scope,
                          context_text=Path(args.context_file).read_text("utf-8") if args.context_file else None,
                          review_round=args.review_round, risk=args.risk)
    options = dict(codex_exe=resolve_codex_exe(args.codex_exe), exec_mode="resume" if args.thread else "start",
                   cwd=args.cwd, model=args.model, reasoning_effort=resolve_review_effort(args.risk, args.reasoning_effort),
                   extra_configs=args.config, disable_heavy_mcp=not args.keep_mcp, sandbox="read-only",
                   approve_for_me=False, ephemeral=args.ephemeral, worktree=False, thread_id_in=args.thread,
                   title=args.title or f"Review ({args.risk}, round {args.review_round})", owner=args.owner,
                   registry_path=args.registry, reap_grace_sec=args.reap_grace_sec, timeout_sec=args.timeout_sec)
    review_fields = {"review_risk": args.risk, "review_round": args.review_round, "prefetch": meta}
    if not sharding and not prior:
        return execute_codex(**options, prompt=build_review_prompt(**prompt_options, prefetched_snapshot=snapshot),
                             run_dir=run_dir, events_file=args.events_file, out_file=args.out_file, parse_verdict=True,
                             extra_summary={**review_fields, "auto_sharded": False})

    group_id = (prior or {}).get("thread_id") or f"sharded-{uuid.uuid4().hex[:12]}"
    return _execute_review_shards(args, plan, public_plan, options, prompt_options, context, review_fields, by_path, group_id)


def _execute_review_shards(args, plan, public_plan, options, prompt_options, context, review_fields,
                           by_path, group_id) -> int:
    run_dir = public_plan["run_dir"]
    reply = Path(run_dir, "reply.md")
    out_file = Path(args.out_file or reply).absolute()
    status_file = os.path.join(run_dir, "sharded_status.json")
    group_status_file = os.path.join(run_dir, f"sharded_status.{_safe_filename(group_id)}.json")
    total = len(plan["shards"])
    summaries = []
    blocking = []
    progress = {"thread_id": group_id, "blocking_shards": blocking, "cwd": os.path.abspath(args.cwd),
                "base": args.base, "pathspecs": args.pathspecs, "mode": "sharded_review", "state": "running", "total_shards": total,
                "planned_shards": plan["planned_shards"], "completed_shards": 0, "started_at": _now_iso(),
                "ephemeral": bool(args.ephemeral), "out_file": str(out_file), "shards": summaries}

    def update_progress(**changes):
        progress.update(changes, updated_at=_now_iso())
        _atomic_write_json(group_status_file, progress)
        _atomic_write_json(status_file, progress)

    if args.events_file:
        export = Path(args.events_file).resolve()
        reserved = {out_file.resolve(), reply.resolve(), Path(status_file).resolve(), Path(group_status_file).resolve(),
                    Path(run_dir, "active_events.json").resolve()}
        if export.is_relative_to(Path(run_dir, "shards").resolve()) or export in reserved:
            raise ValueError("--events-file conflicts with an internal review artifact or output file")
    Path(run_dir, "events.jsonl").unlink(missing_ok=True)
    Path(run_dir, "active_events.json").unlink(missing_ok=True)
    update_progress(current_shard=None, active_shard_run_dir=None)
    if args.events_file:
        combined = Path(args.events_file)
        combined.parent.mkdir(parents=True, exist_ok=True)
        header = dict(type="sharded_review.started", run_dir=run_dir, sharded_status_file=group_status_file, thread_id=group_id)
        combined.write_text(json.dumps(header) + "\n", encoding="utf-8")

    results = []
    usage = {}
    errors = []
    quota_exceeded = False
    aborted_shards: list[dict[str, Any]] = []
    executed_live = 0
    for pos, (shard, metadata) in enumerate(zip(plan["shards"], public_plan["shards"])):
        index = shard["index"]
        shard_dir = Path(run_dir, "shards", f"shard-{index:02d}")
        shard_dir.mkdir(parents=True, exist_ok=True)
        shard_reply = shard_dir / "reply.md"
        shard_reply.touch(exist_ok=True)
        events = shard_dir / "events.jsonl"
        events.write_bytes(b"")
        previous = shard.get("previous") or shard.get("split_from_previous") or {}
        previous_id = shard.get("previous", {}).get("thread_id")
        carried = "carry_reply" in shard
        if carried or shard.get("deferred"):
            rc, worker = 0, {"thread_id": previous.get("thread_id")}
            if carried:
                raw = shard["carry_reply"]
            else:
                verdict = "BLOCK" if previous.get("review_verdict") == "BLOCK" or previous.get("p0_count") else "UNKNOWN"
                prior_body = shard.get("previous_reply", "")
                raw = prior_body if verdict == "BLOCK" and prior_body else f"## Verdict\n{verdict}"
                raw += "\n## Verification Gaps\n- Pending re-review beyond --max-shards."
            shard_reply.write_text(raw, encoding="utf-8")
        else:
            update_progress(current_shard=index, active_shard_run_dir=str(shard_dir))
            scoped = [by_path[p] for p in shard["files"] if p in by_path]
            evidence = _render_review_units(scoped, args.max_diff_chars)
            if shard["truncated"]:
                evidence += "\n" + shard["diff_text"].rsplit("\n", 1)[-1]
            reverted = [p for p in shard["files"] if p not in by_path]
            if reverted:
                evidence += "\nPrior files with no collected diff in this round: " + ", ".join(reverted)
            if "split_from_previous" in shard:
                prior_ctx = (shard.get("prior_findings_context") or "").strip()
                prior_note = (
                    prior_ctx[:4000] + ("\n[prior findings truncated]" if len(prior_ctx) > 4000 else "")
                    if prior_ctx
                    else "(Prior reply file unavailable; verify all P0 defects in these files carefully.)"
                )
                evidence += (
                    "\n\n### Prior Round Findings to Re-Verify (Split From Previous Blocking Shard)\n"
                    f"{prior_note}"
                )
            prompt = build_review_prompt(**prompt_options, prefetched_snapshot=context + "\n\n" + evidence,
                                         shard_info={**metadata, "total": total})
            call_options = dict(options, exec_mode="resume" if previous_id else "start", thread_id_in=previous_id)
            executed_live += 1
            try:
                rc, worker = _run_codex_once(**call_options, prompt=prompt, run_dir=str(shard_dir), out_file=str(shard_reply),
                                             events_file=str(events), record_registry=False)
            except OSError as exc:
                rc, worker = 1, {"errors": [str(exc)], "thread_id": previous_id}
            raw = shard_reply.read_text("utf-8", errors="replace") if shard_reply.is_file() else ""
        sections = parse_review_sections(raw)
        if shard.get("deferred"):
            sections["p0_count"] = previous.get("p0_count")
        stored_tid = None if args.ephemeral else worker.get("thread_id")
        summary = {**metadata, "carried_forward": carried, "exit_code": rc, "elapsed_sec": worker.get("elapsed_sec", 0),
                   "thread_id": stored_tid, "review_verdict": sections["review_verdict"],
                   "p0_count": sections["p0_count"], "quota_exceeded": bool(worker.get("quota_exceeded", False)),
                   "shell_exec_failures": worker.get("shell_exec_failures", 0),
                   "usage": worker.get("usage"), "run_dir": str(shard_dir), "events_file": str(events),
                   "out_file": str(shard_reply)}
        summaries.append(summary)
        if _needs_review(summary):
            blocking.append(index)
        raw_output = raw or worker.get("stderr_tail", "")
        if not raw_output and (rc or not sections["parsed_ok"]):
            with events.open("r", encoding="utf-8", errors="replace") as event_log:
                raw_output = event_log.read(4001)
        results.append({**sections, **summary, "raw_output": raw_output})
        for key, value in (summary["usage"] or {}).items():
            if type(value) in (int, float):
                usage[key] = usage.get(key, 0) + value
        errors.extend({"shard": index, "error": err} for err in worker.get("errors", []))
        if rc and worker.get("stderr_tail"):
            errors.append({"shard": index, "error": worker["stderr_tail"]})
        update_progress(completed_shards=len(summaries), current_shard=None, active_shard_run_dir=None)
        if summary["quota_exceeded"]:
            quota_exceeded = True
            aborted_shards = plan["shards"][pos + 1:]
            break

    if aborted_shards:
        aborted_files = [p for s in aborted_shards for p in s["files"]]
        plan["unreviewed_files"] = list(dict.fromkeys(plan["unreviewed_files"] + aborted_files))
        plan["suggested_followup_pathspecs"] = list(
            dict.fromkeys(plan["suggested_followup_pathspecs"] + _suggest_pathspec_groups(aborted_files))
        )
        plan["collection_gaps"] = list(
            dict.fromkeys(
                plan.get("collection_gaps", [])
                + [f"Aborted remaining {len(aborted_shards)} shard(s) after Codex usage/quota limit was reached."]
            )
        )

    merged = merge_sharded_reviews(results, plan)
    # The single-pass cutoff describes a hypothetical prompt. Report actual shard coverage here.
    review_fields["prefetch"] = {**review_fields["prefetch"],
                                 "diff_truncated": bool(plan["unreviewed_files"]),
                                 "unreviewed_files": plan["unreviewed_files"],
                                 "suggested_followup_pathspecs": plan["suggested_followup_pathspecs"]}
    reply.write_text(merged["merged_markdown"], encoding="utf-8")
    if out_file != reply:
        out_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(reply, out_file)
    if args.events_file:
        with combined.open("a", encoding="utf-8") as target:
            for shard in summaries:
                with open(shard["events_file"], encoding="utf-8", errors="replace") as source:
                    for line in source:
                        try:
                            event = json.loads(line)
                        except ValueError:
                            continue
                        target.write(json.dumps(event) + "\n")
    rc = merged["exit_code"]
    ids = [s["thread_id"] for s in summaries if s["thread_id"]]
    executed = executed_live
    title = f"{options['title']} [{executed}/{plan['planned_shards']} shards]"
    if not args.ephemeral:
        # A partial excerpt cannot prove the entire file is unchanged on a later pass.
        inputs = {name: unit["text"] for name, unit in by_path.items() if name not in plan["omitted_files"]}
        inputs_path = os.path.join(run_dir, f"review_inputs.{_safe_filename(group_id)}.json")
        _atomic_write_json(inputs_path, inputs)
    update_progress(state="failed" if rc else "completed", exit_code=rc, review_verdict=merged["review_verdict"],
                    p0_count=merged["p0_count"], coverage_complete=merged["coverage_complete"], executed_shards=executed,
                    quota_exceeded=quota_exceeded, aborted_due_to_quota=bool(aborted_shards))
    if not args.ephemeral:
        record_thread(args.registry, thread_id=group_id, cwd=args.cwd, title=title, owner=args.owner, prompt=title,
                      model=args.model, reasoning_effort=options["reasoning_effort"], exit_code=rc,
                      out_file=str(out_file), events_file=group_status_file)
    summary = {**review_fields, "exit_code": rc, "elapsed_sec": round(sum(s["elapsed_sec"] for s in summaries), 2),
               "thread_id": group_id, "blocking_shards": blocking, "title": title, "out_file": str(out_file),
               "out_size_bytes": out_file.stat().st_size, "run_dir": run_dir, "review_verdict": merged["review_verdict"],
               "p0_count": merged["p0_count"], "quota_exceeded": quota_exceeded,
               "aborted_due_to_quota": bool(aborted_shards), "usage": usage, "errors": errors,
               "shell_exec_failures": sum(s["shell_exec_failures"] for s in summaries),
               "auto_sharded": True, "coverage_complete": merged["coverage_complete"],
               "planned_shards": plan["planned_shards"], "executed_shards": executed,
               "shards_truncated": plan["shards_truncated"], "shard_plan_file": public_plan["shard_plan_file"],
               "sharded_status_file": group_status_file, "shard_thread_ids": ids, "shards": summaries}
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return rc


def main() -> None:
    _configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args()

    if args.mode == "threads":
        print(
            json.dumps(
                list_threads(
                    args.registry,
                    args.cwd,
                    args.owner,
                    args.limit,
                    active_only=args.active_only,
                    prune_missing=args.prune_missing,
                ),
                ensure_ascii=False,
                indent=2,
            ),
            flush=True,
        )
        return

    if args.mode == "status":
        print(json.dumps(inspect_run_status(args.run_dir, args.events_file, args.tail), ensure_ascii=False, indent=2), flush=True)
        return

    if args.mode == "worker-brief":
        print(format_worker_brief(args), flush=True)
        return

    if getattr(args, "timeout_sec", None) is not None and args.timeout_sec <= 0:
        parser.error("--timeout must be positive")

    if args.mode == "review":
        if min(args.max_diff_chars, args.max_shards) < 1:
            parser.error("--max-diff-chars and --max-shards must be positive")
        if args.max_untracked_chars is not None and args.max_untracked_chars < 1:
            parser.error("--max-untracked-chars must be positive")
        sys.exit(_run_review(args))

    codex_exe = resolve_codex_exe(args.codex_exe)
    if args.mode == "probe":
        info = probe_environment(codex_exe, args.codex_home, args.registry)
        print(json.dumps(info, ensure_ascii=False, indent=2), flush=True)
        return

    if args.mode in ("start", "resume"):
        prompt = load_prompt(args.prompt, args.prompt_file)
        rc = execute_codex(
            codex_exe=codex_exe,
            exec_mode=args.mode,
            cwd=args.cwd,
            prompt=prompt,
            model=args.model,
            reasoning_effort=args.reasoning_effort,
            extra_configs=args.config or [],
            disable_heavy_mcp=args.disable_heavy_mcp,
            sandbox=args.sandbox,
            approve_for_me=args.approve_for_me,
            ephemeral=getattr(args, "ephemeral", False),
            worktree=getattr(args, "worktree", False),
            thread_id_in=getattr(args, "thread", None),
            title=args.title,
            owner=args.owner,
            run_dir=args.run_dir,
            events_file=args.events_file,
            out_file=args.out_file,
            registry_path=args.registry,
            reap_grace_sec=args.reap_grace_sec,
            timeout_sec=args.timeout_sec,
            collect_changes=True,
        )
        sys.exit(rc)

    if args.mode == "second-opinion":
        raw_req = load_prompt(args.prompt, args.prompt_file)
        snap = None if args.no_prefetch else collect_second_opinion_snapshot(args.cwd, args.files or [])
        prompt = build_second_opinion_prompt(raw_req, prefetched_snapshot=snap)
        rc = execute_codex(
            codex_exe=codex_exe,
            exec_mode="start",
            cwd=args.cwd,
            prompt=prompt,
            model=args.model,
            reasoning_effort=args.reasoning_effort,
            extra_configs=args.config or [],
            disable_heavy_mcp=not args.keep_mcp,
            sandbox="read-only",
            approve_for_me=False,
            ephemeral=args.ephemeral,
            worktree=False,
            thread_id_in=None,
            title=args.title or f"Second opinion: {_derive_title(raw_req, 48)}",
            owner=args.owner,
            run_dir=args.run_dir,
            events_file=args.events_file,
            out_file=args.out_file,
            registry_path=args.registry,
            reap_grace_sec=args.reap_grace_sec,
            timeout_sec=args.timeout_sec,
        )
        sys.exit(rc)


if __name__ == "__main__":
    main()
