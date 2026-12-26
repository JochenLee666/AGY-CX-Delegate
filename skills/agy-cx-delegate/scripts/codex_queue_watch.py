#!/usr/bin/env python3
"""Queue instructions into a live Codex thread and wait via Win32 ReadDirectoryChangesW.

Zero third-party dependencies, zero polling, zero sleep (with default --probe-ms 0),
zero SQLite reads/writes. Uses OVERLAPPED ReadDirectoryChangesW + WaitForSingleObject
to block in the Windows kernel until Codex appends `event_msg:task_complete` (or
`turn_aborted`) to `~/.codex/sessions/**/rollout-*-<thread_id>.jsonl`.
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import glob
import inspect
import json
import os
import struct
import subprocess
import sys
import time
from typing import Any

# Reuse codex.exe auto-discovery from sibling script
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
from codex_worker import _ProcessTreeJob, _configure_utf8_stdio, _kill_process_tree, resolve_codex_exe  # noqa: E402

# Win32 constants
FILE_LIST_DIRECTORY = 0x0001
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
FILE_SHARE_DELETE = 0x00000004
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_FLAG_OVERLAPPED = 0x40000000
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

FILE_NOTIFY_CHANGE_FILE_NAME = 0x00000001
FILE_NOTIFY_CHANGE_SIZE = 0x00000008
FILE_NOTIFY_CHANGE_LAST_WRITE = 0x00000010

WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
ERROR_IO_PENDING = 997


class OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_void_p),
        ("InternalHigh", ctypes.c_void_p),
        ("Offset", wintypes.DWORD),
        ("OffsetHigh", wintypes.DWORD),
        ("hEvent", wintypes.HANDLE),
    ]


k32 = ctypes.WinDLL("kernel32", use_last_error=True)

k32.CreateFileW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.LPVOID,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HANDLE,
]
k32.CreateFileW.restype = wintypes.HANDLE

k32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
k32.CreateEventW.restype = wintypes.HANDLE

k32.ResetEvent.argtypes = [wintypes.HANDLE]
k32.ResetEvent.restype = wintypes.BOOL

k32.ReadDirectoryChangesW.argtypes = [
    wintypes.HANDLE,
    wintypes.LPVOID,
    wintypes.DWORD,
    wintypes.BOOL,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
    ctypes.POINTER(OVERLAPPED),
    wintypes.LPVOID,
]
k32.ReadDirectoryChangesW.restype = wintypes.BOOL

k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
k32.WaitForSingleObject.restype = wintypes.DWORD

k32.GetOverlappedResult.argtypes = [
    wintypes.HANDLE,
    ctypes.POINTER(OVERLAPPED),
    ctypes.POINTER(wintypes.DWORD),
    wintypes.BOOL,
]
k32.GetOverlappedResult.restype = wintypes.BOOL

k32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(OVERLAPPED)]
k32.CancelIoEx.restype = wintypes.BOOL

k32.CloseHandle.argtypes = [wintypes.HANDLE]
k32.CloseHandle.restype = wintypes.BOOL


def find_rollout(thread_id: str, codex_home: str) -> str:
    escaped = glob.escape(thread_id)
    pattern = os.path.join(codex_home, "sessions", "**", f"*{escaped}*.jsonl")
    matches = sorted(glob.glob(pattern, recursive=True), key=os.path.getmtime, reverse=True)
    if matches:
        return matches[0]

    # Fallback: match exact session id or thread name from recent session_meta headers (zero SQLite).
    all_rollouts = sorted(
        glob.glob(os.path.join(codex_home, "sessions", "**", "*.jsonl"), recursive=True),
        key=os.path.getmtime,
        reverse=True,
    )
    for path in all_rollouts[:50]:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for _ in range(5):
                    line = f.readline()
                    if not line:
                        break
                    obj = json.loads(line)
                    if isinstance(obj, dict) and obj.get("type") == "session_meta":
                        payload = obj.get("payload")
                        if isinstance(payload, dict) and thread_id in (
                            payload.get("id"),
                            payload.get("thread_name"),
                            payload.get("name"),
                        ):
                            return path
                        break
        except (OSError, ValueError):
            continue
    raise FileNotFoundError(f"No rollout JSONL found for thread_id={thread_id} under {codex_home}")


def parse_notify_buffer(raw: bytes) -> list[tuple[int, str]]:
    results: list[tuple[int, str]] = []
    pos = 0
    total = len(raw)
    while pos + 12 <= total:
        next_off, action, name_len = struct.unpack_from("<III", raw, pos)
        name_bytes = raw[pos + 12 : pos + 12 + name_len]
        fname = name_bytes.decode("utf-16-le", errors="replace")
        results.append((action, fname))
        if next_off == 0:
            break
        pos += next_off
    return results


def read_new_records(path: str, offset: int) -> tuple[int, list[dict[str, Any]]]:
    records: list[dict[str, Any]] = []
    size = os.path.getsize(path)
    if size < offset:
        # Rollout was truncated/compacted in place; restart from byte 0 instead of stalling at stale EOF.
        offset = 0
    with open(path, "rb") as f:
        f.seek(offset)
        chunk = f.read()
    if not chunk:
        return offset, records
    last_nl = chunk.rfind(b"\n")
    if last_nl == -1:
        return offset, records
    complete = chunk[: last_nl + 1]
    new_offset = offset + len(complete)
    for line in complete.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line.decode("utf-8"))
            if isinstance(obj, dict):
                records.append(obj)
        except json.JSONDecodeError:
            continue
    return new_offset, records


def _detect_inflight_turn_id(path: str, upto_offset: int, chunk_bytes: int = 65536) -> str | None:
    """Scan backward across the rollout up to `upto_offset` to find the latest turn lifecycle event."""
    if upto_offset <= 0:
        return None
    try:
        with open(path, "rb") as f:
            pos = upto_offset
            carry = b""
            while pos > 0:
                read_start = max(0, pos - chunk_bytes)
                f.seek(read_start)
                block = f.read(pos - read_start) + carry
                lines = block.split(b"\n")
                if read_start > 0:
                    carry = lines[0]
                    lines = lines[1:]
                else:
                    carry = b""
                for raw_line in reversed(lines):
                    line = raw_line.strip()
                    if not line:
                        continue
                    if b"task_started" not in line and b"task_complete" not in line and b"turn_aborted" not in line:
                        continue
                    try:
                        obj = json.loads(line.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if not isinstance(obj, dict) or obj.get("type") != "event_msg":
                        continue
                    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                    pt = payload.get("type")
                    if pt == "task_started":
                        return str(payload.get("turn_id") or "<active>")
                    if pt in ("task_complete", "turn_aborted"):
                        return None
                pos = read_start
    except OSError:
        return None
    return None


def extract_assistant_text(obj: dict[str, Any]) -> str | None:
    if obj.get("type") != "response_item":
        return None
    payload = obj.get("payload")
    if not isinstance(payload, dict) or payload.get("type") != "message" or payload.get("role") != "assistant":
        return None
    parts = [
        item["text"]
        for item in (payload.get("content") or [])
        if isinstance(item, dict) and item.get("type") == "output_text" and item.get("text")
    ]
    return "\n".join(parts) if parts else None


def extract_user_text(obj: dict[str, Any]) -> str | None:
    t = obj.get("type")
    payload = obj.get("payload")
    if not isinstance(payload, dict):
        return None
    if t == "event_msg" and payload.get("type") == "user_message":
        msg = payload.get("message")
        return msg if isinstance(msg, str) and msg else None
    if t == "response_item" and payload.get("type") == "message" and payload.get("role") == "user":
        parts = [
            item["text"]
            for item in (payload.get("content") or [])
            if isinstance(item, dict) and item.get("type") in ("input_text", "text") and item.get("text")
        ]
        return "\n".join(parts) if parts else None
    return None


def queue_message(
    codex_exe: str,
    thread_id: str,
    message: str,
    resume_flag: bool = False,
    cwd: str | None = None,
    timeout_sec: float | None = None,
) -> dict[str, Any]:
    is_batch = codex_exe.lower().endswith((".cmd", ".bat"))
    if is_batch and ("\n" in message or "\r" in message):
        raise ValueError(
            "Batch wrapper codex.cmd/.bat truncates multiline --message arguments on Windows. "
            "Pass native codex.exe (--codex-exe) or reference a prompt file in a short single-line message."
        )
    max_msg_chars = 6000 if is_batch else 28000
    if len(message) > max_msg_chars:
        raise ValueError(
            f"Queued message length ({len(message)} chars) exceeds safe Windows command-line limit "
            f"({max_msg_chars} chars for {os.path.basename(codex_exe)}). Write the instructions to a file and "
            "queue a short pointer message, or use `codex_worker.py resume --prompt-file`."
        )
    cmd = [codex_exe, "queue", "--thread", thread_id, "--message", message]
    if resume_flag:
        cmd.append("--resume")
    if cwd:
        cmd.extend(["-C", cwd])
    job = _ProcessTreeJob()
    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        job.assign(proc)
        try:
            stdout_txt, stderr_txt = proc.communicate(timeout=timeout_sec)
        except subprocess.TimeoutExpired as exc:
            if not job.terminate():
                _kill_process_tree(proc.pid)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
            raise TimeoutError(f"codex queue timed out after {timeout_sec}s") from exc
    finally:
        job.close()
    if proc.returncode != 0:
        raise RuntimeError(
            f"codex queue failed (rc={proc.returncode}): stdout={stdout_txt.strip()} stderr={stderr_txt.strip()}"
        )
    return {
        "codex_exe": codex_exe,
        "stdout": stdout_txt.strip(),
        "stderr": stderr_txt.strip(),
    }


def watch_rollout(
    path: str,
    start_offset: int | None,
    timeout_sec: float,
    probe_ms: int,
    on_armed: Any = None,
    wait_for_new_turn: bool = False,
    expected_user_message: str | None = None,
) -> dict[str, Any]:
    t_start = time.perf_counter()
    deadline = t_start + timeout_sec
    watch_dir = os.path.dirname(os.path.abspath(path))
    target_name = os.path.basename(path).lower()
    offset = os.path.getsize(path) if start_offset is None else start_offset
    inflight_turn_id = _detect_inflight_turn_id(path, offset) if wait_for_new_turn else None
    expected_needle = expected_user_message.strip() if expected_user_message else None
    # Tracks correlation when multiple queued turns run ahead of our submitted message.
    turn_matches_expected: bool | None = None

    h_dir = k32.CreateFileW(
        watch_dir,
        FILE_LIST_DIRECTORY,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        None,
        OPEN_EXISTING,
        FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OVERLAPPED,
        None,
    )
    if h_dir == INVALID_HANDLE_VALUE or not h_dir:
        raise OSError(ctypes.get_last_error(), "CreateFileW failed on watch directory")

    h_event = k32.CreateEventW(None, True, False, None)
    if not h_event:
        err = ctypes.get_last_error()
        k32.CloseHandle(h_dir)
        raise OSError(err, "CreateEventW failed")

    ov = OVERLAPPED()
    ov.hEvent = h_event
    buf = ctypes.create_string_buffer(65536)
    bytes_ret = wintypes.DWORD(0)
    notify_mask = FILE_NOTIFY_CHANGE_FILE_NAME | FILE_NOTIFY_CHANGE_SIZE | FILE_NOTIFY_CHANGE_LAST_WRITE

    def arm_watch() -> bool:
        k32.ResetEvent(h_event)
        ok = k32.ReadDirectoryChangesW(
            h_dir,
            buf,
            len(buf),
            False,
            notify_mask,
            ctypes.byref(bytes_ret),
            ctypes.byref(ov),
            None,
        )
        if not ok:
            err = ctypes.get_last_error()
            if err != ERROR_IO_PENDING:
                raise OSError(err, f"ReadDirectoryChangesW failed: {err}")
        return True

    pending = False
    kernel_wakes = 0
    target_kernel_wakes = 0
    timeout_probes = 0
    timeout_data_hits = 0
    seen_events: list[str] = []
    last_assistant_fallback: str | None = None
    queue_info: dict[str, Any] | None = None

    def process_records(source: str) -> dict[str, Any] | None:
        nonlocal offset, last_assistant_fallback, timeout_data_hits, inflight_turn_id, turn_matches_expected
        new_off, recs = read_new_records(path, offset)
        offset = new_off
        if not recs:
            return None
        if source == "TIMEOUT_PROBE":
            timeout_data_hits += 1
        for obj in recs:
            t = obj.get("type")
            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            pt = payload.get("type")
            seen_events.append(f"{time.perf_counter() - t_start:.3f}s [{source}] {t}:{pt}")
            if t == "event_msg" and pt == "task_started":
                started_id = payload.get("turn_id")
                if inflight_turn_id and started_id != inflight_turn_id:
                    inflight_turn_id = None
                    last_assistant_fallback = None
                if expected_needle:
                    turn_matches_expected = None
                continue
            user_txt = extract_user_text(obj)
            if user_txt is not None and expected_needle:
                if expected_needle in user_txt:
                    turn_matches_expected = True
                    inflight_turn_id = None
                elif turn_matches_expected is not True:
                    turn_matches_expected = False
                continue
            txt = extract_assistant_text(obj)
            if txt:
                last_assistant_fallback = txt
            if t == "event_msg" and pt in ("task_complete", "turn_aborted"):
                turn_id = payload.get("turn_id")
                if inflight_turn_id is not None and (
                    inflight_turn_id == "<active>" or turn_id in (None, inflight_turn_id)
                ):
                    seen_events.append(
                        f"{time.perf_counter() - t_start:.3f}s [{source}] skipped_inflight:{pt}:{turn_id}"
                    )
                    inflight_turn_id = None
                    last_assistant_fallback = None
                    turn_matches_expected = None
                    continue
                if expected_needle and turn_matches_expected is False:
                    seen_events.append(
                        f"{time.perf_counter() - t_start:.3f}s [{source}] skipped_other_queued_turn:{pt}:{turn_id}"
                    )
                    last_assistant_fallback = None
                    turn_matches_expected = None
                    continue
                return {
                    "status": pt,
                    "path": path,
                    "turn_id": turn_id,
                    "last_agent_message": payload.get("last_agent_message") or last_assistant_fallback,
                    "queue_info": queue_info,
                    "trigger_source": source,
                    "elapsed_sec": round(time.perf_counter() - t_start, 3),
                    "kernel_wakes": kernel_wakes,
                    "target_kernel_wakes": target_kernel_wakes,
                    "timeout_probes": timeout_probes,
                    "timeout_data_hits": timeout_data_hits,
                    "events_trace": seen_events[-20:],
                }
        return None

    def _timeout_payload() -> dict[str, Any]:
        return {
            "status": "timeout",
            "path": path,
            "queue_info": queue_info,
            "elapsed_sec": round(time.perf_counter() - t_start, 3),
            "kernel_wakes": kernel_wakes,
            "target_kernel_wakes": target_kernel_wakes,
            "timeout_probes": timeout_probes,
            "timeout_data_hits": timeout_data_hits,
            "events_trace": seen_events[-20:],
        }

    try:
        pending = arm_watch()
        if on_armed is not None:
            rem_before_queue = deadline - time.perf_counter()
            if rem_before_queue <= 0:
                return _timeout_payload()
            try:
                sig = inspect.signature(on_armed)
                accepts_arg = any(
                    p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL)
                    for p in sig.parameters.values()
                )
            except (TypeError, ValueError):
                accepts_arg = False
            try:
                queue_info = on_armed(rem_before_queue) if accepts_arg else on_armed()
            except TimeoutError:
                return _timeout_payload()

        if deadline - time.perf_counter() <= 0:
            return _timeout_payload()
        done = process_records("INITIAL_SCAN")
        if done:
            return done

        while True:
            rem_ms = int((deadline - time.perf_counter()) * 1000)
            if rem_ms <= 0:
                return _timeout_payload()

            wait_ms = min(rem_ms, probe_ms) if probe_ms > 0 else rem_ms
            res = k32.WaitForSingleObject(h_event, wait_ms)

            if res == WAIT_OBJECT_0:
                pending = False
                transferred = wintypes.DWORD(0)
                ok = k32.GetOverlappedResult(h_dir, ctypes.byref(ov), ctypes.byref(transferred), False)
                kernel_wakes += 1
                matched_target = False
                if ok and transferred.value > 0:
                    for _action, fname in parse_notify_buffer(buf.raw[: transferred.value]):
                        if fname.lower() == target_name:
                            matched_target = True
                            break
                elif ok and transferred.value == 0:
                    matched_target = True

                pending = arm_watch()
                if matched_target:
                    target_kernel_wakes += 1
                    done = process_records("RDCW_KERNEL_EVENT")
                    if done:
                        return done
            elif res == WAIT_TIMEOUT:
                timeout_probes += 1
                done = process_records("TIMEOUT_PROBE")
                if done:
                    return done
            else:
                raise OSError(ctypes.get_last_error(), f"WaitForSingleObject returned {res}")
    finally:
        if pending:
            k32.CancelIoEx(h_dir, ctypes.byref(ov))
            dummy = wintypes.DWORD(0)
            k32.GetOverlappedResult(h_dir, ctypes.byref(ov), ctypes.byref(dummy), True)
        k32.CloseHandle(h_event)
        k32.CloseHandle(h_dir)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Steer a live Codex thread via queue + Win32 ReadDirectoryChangesW.")
    sub = parser.add_subparsers(dest="mode", required=True)

    for name in ("watch", "send-and-watch"):
        p = sub.add_parser(name)
        p.add_argument("--thread", required=True, help="Live Codex Thread ID (UUID).")
        p.add_argument("--codex-home", default=os.path.expanduser("~/.codex"))
        p.add_argument("--start-offset", type=int, default=None)
        p.add_argument("--timeout", type=float, default=600.0, help="Total wait timeout in seconds.")
        p.add_argument(
            "--probe-ms",
            type=int,
            default=0,
            help="Fallback probe interval in ms (0 = pure kernel block, default).",
        )
        p.add_argument("--out-file", default=None, help="Optional file to save last_agent_message.")
        if name == "send-and-watch":
            p.add_argument("--message", default=None, help="Inline message text to queue.")
            p.add_argument("--message-file", default=None, help="UTF-8 file containing message text to queue.")
            p.add_argument("--codex-exe", default=None, help="Explicit codex executable path.")
            p.add_argument("--resume", action="store_true", help="Pass --resume to codex queue.")
            p.add_argument("--cwd", default=None, help="Optional -C working directory passed to codex queue.")

    return parser


def main() -> None:
    _configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    rollout_path = find_rollout(args.thread, args.codex_home)

    on_armed = None
    wait_for_new_turn = False
    expected_user_message = None
    if args.mode == "send-and-watch":
        if args.message_file:
            with open(args.message_file, "r", encoding="utf-8") as f:
                msg = f.read()
        elif args.message is not None:
            msg = args.message
        else:
            raise ValueError("Provide --message or --message-file for send-and-watch.")
        codex_exe = resolve_codex_exe(args.codex_exe)
        on_armed = lambda rem_sec: queue_message(
            codex_exe, args.thread, msg, resume_flag=args.resume, cwd=args.cwd, timeout_sec=rem_sec
        )
        wait_for_new_turn = args.start_offset is None
        expected_user_message = msg

    result = watch_rollout(
        rollout_path,
        args.start_offset,
        args.timeout,
        args.probe_ms,
        on_armed=on_armed,
        wait_for_new_turn=wait_for_new_turn,
        expected_user_message=expected_user_message,
    )
    if args.out_file and result.get("last_agent_message"):
        os.makedirs(os.path.dirname(os.path.abspath(args.out_file)), exist_ok=True)
        with open(args.out_file, "w", encoding="utf-8") as f:
            f.write(result["last_agent_message"])

    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    if result.get("status") not in ("task_complete", "turn_aborted"):
        sys.exit(2)


if __name__ == "__main__":
    main()
