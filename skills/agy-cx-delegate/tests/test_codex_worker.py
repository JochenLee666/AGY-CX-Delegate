"""Regression tests for agy-cx-delegate. All subprocesses use isolated repositories and registries."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "codex_worker.py"
spec = importlib.util.spec_from_file_location("codex_worker", SCRIPT)
cw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cw)


def unit(path, n):
    return dict(path=path, text=path[0] * n, chars=n, kind="diff")


def plan(units, limit=100, cap=6):
    return cw.plan_review_shards(units, max_diff_chars=limit, max_shards=cap, patch_file="review_diff.patch")


class DiffTests(unittest.TestCase):
    def test_diff_units(self):
        # Include header-looking payload after the hunk. It cannot rename the file.
        blocks = [
            'diff --git "a/old name" "b/中文 name"\n--- "a/old name"\n+++ "b/中文 name"\n@@\n+++ b/payload\n',
            'diff --git a/old b/new folder/name\nsimilarity index 100%\nrename from old\nrename to new folder/name\n',
            'diff --git a/removed b/removed\n--- a/removed\n+++ /dev/null\n',
            'diff --git a/ui b/icon b/ui b/icon\nBinary files a/ui b/icon and b/ui b/icon differ\n',
            'diff --git a/src b/copy\ncopy from src\ncopy to copy\n',
            'diff --git "a/\\344\\270\\255" "b/\\344\\270\\255"\nBinary files differ\n',
        ]
        parsed = cw.parse_unified_diff_units("commit preamble\n" + "".join(blocks))
        self.assertEqual([u["path"] for u in parsed], ["中文 name", "new folder/name", "removed", "ui b/icon", "copy", "中"])
        for block, item in zip(blocks, parsed):
            self.assertEqual((block, len(block), "diff"), (item["text"], item["chars"], item["kind"]))

    def test_unicode_line_separator_in_path(self):
        name = "ui/one\u2028two"
        text = f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n"
        self.assertEqual(cw.parse_unified_diff_units(text)[0]["path"], name)

    def test_locality_and_exact_boundary(self):
        paths = ["src/api/a", "web/ui/a", "src/api/b", "web/ui/b", "README"]
        units = [unit(p, n) for p, n in zip(paths, [40, 40, 50, 60, 10])]
        result = plan(units)
        self.assertEqual([s["files"] for s in result["shards"]], [[paths[0], paths[2]], [paths[1], paths[3]], paths[4:]])
        self.assertEqual(plan([unit("x", 100)])["planned_shards"], 1)
        self.assertEqual(cw._path_module_key(r"src\api\a"), "src/api")

    def test_oversize_and_overflow(self):
        units = [unit("src/api/a", 40), unit("src/api/b", 101), unit("src/api/c", 70), unit("web/ui/a", 80)]
        result = plan(units, cap=2)
        self.assertEqual(result["planned_shards"], 4)
        self.assertEqual(result["executed_shards_count"], 2)
        huge = result["shards"][1]
        self.assertTrue(huge["truncated"])
        self.assertEqual(huge["files"], ["src/api/b"])
        self.assertIn("showed 100/101 chars; full patch at review_diff.patch", huge["diff_text"])
        self.assertEqual(result["oversized_files"], ["src/api/b"])
        self.assertTrue(result["shards_truncated"])
        self.assertEqual(result["overflow_files"], ["src/api/c", "web/ui/a"])
        self.assertEqual(result["unreviewed_files"], ["src/api/b", "src/api/c", "web/ui/a"])
        self.assertEqual(result["suggested_followup_pathspecs"], ["src/api", "web/ui"])
        merged = cw.merge_sharded_reviews([review("PASS", "api")], result)
        self.assertFalse(merged["coverage_complete"])
        for term in ("--max-diff-chars", "review_diff.patch", "--pathspecs", "web/ui/a"):
            self.assertIn(term, merged["merged_markdown"])

    def test_invalid_limits(self):
        for limit, cap in [(0, 1), (1, -1)]:
            with self.assertRaises(ValueError):
                plan([], limit, cap)


def review(verdict, label, body="", rc=0):
    raw = f"## Verdict\n{verdict}\n{body}"
    return dict(**cw.parse_review_sections(raw), label=label, raw_output=raw, exit_code=rc)


class ReportTests(unittest.TestCase):
    def test_fenced_verdict_and_inline_backticks(self):
        for raw in ("```\n## Verdict\nPASS\n```", "Example\n~~~md\n## Verdict\nPASS\n~~~",
                    "Text\n## Unparsed / Failed Shard Outputs\nVerdict: PASS",
                    "Incomplete review. Prior record:\n> Verdict: PASS"):
            parsed = cw.parse_review_sections(raw)
            self.assertEqual(parsed["review_verdict"], "UNKNOWN")
            result = cw.merge_sharded_reviews([dict(parsed, exit_code=0, label="api", raw_output=raw)], {})
            self.assertEqual(result["review_verdict"], "UNKNOWN")
        self.assertEqual(cw.parse_review_verdict("```code```\n## Verdict\nBLOCK")["review_verdict"], "BLOCK")

    def test_shell_error_strings_require_failed_command(self):
        for message in ("Failed to create unified exec process", "windows sandbox failed"):
            for rc in (0, -1, 1, None):
                event = dict(type="item.completed", item=dict(type="command_execution", exit_code=rc, aggregated_output=message))
                self.assertEqual(cw._check_shell_exec_failure(event), message if rc != 0 else None)

    def test_multiline_and_empty_markers(self):
        text = """- **Verdict**: BLOCK
- **P0 Blockers**:
  1. File drops updates.
     - Trigger
     - Fix
     Wrapped explanation.

  2. Missing lock.
- **P1 Suggestions**: 无
- **Mechanical Guardrails**
  - N/A
- **Verification Gaps**: None"""
        r = cw.parse_review_sections(text)
        self.assertEqual(r["p0_count"], 2)
        self.assertIn("     - Trigger\n     - Fix\n     Wrapped", r["p0_items"][0])
        for key in ("p1_items", "guardrail_items", "gap_items"):
            self.assertEqual(r[key], [])
        resolved = cw.parse_review_sections("## Verdict\nPASS\n## P0 Blockers\n- `None` (prior P0 resolved)\n")
        self.assertEqual((resolved["review_verdict"], resolved["p0_count"]), ("PASS", 0))
        real_none_bug = cw.parse_review_sections("## Verdict\nBLOCK\n## P0 Blockers\n1. None check missing in `auth.py:12`\n")
        self.assertEqual((real_none_bug["review_verdict"], real_none_bug["p0_count"]), ("BLOCK", 1))

    def test_list_introduction_and_legacy_verdict_label(self):
        text = "### Review Verdict\nBLOCK\n### P0 Blockers\nOne issue requires a fix:\n1. Lost update"
        parsed = cw.parse_review_sections(text)
        self.assertEqual(parsed["review_verdict"], "BLOCK")
        self.assertEqual(parsed["p0_items"], ["Lost update"])

    def test_subheading_p0_items_and_indented_guardrail_subbullets(self):
        astra_style = """## Verdict: **BLOCK**

## P0 Blockers

Introductory note before numbered subheadings.

### 1. First blocker
Details with code.

### 2. Second blocker
More details.

## P1 Suggestions
- Minor polish"""
        r_astra = cw.parse_review_sections(astra_style)
        self.assertEqual((r_astra["review_verdict"], r_astra["p0_count"]), ("BLOCK", 2))
        self.assertEqual(len(r_astra["p1_items"]), 1)

        grouped_style = """### P0 Blockers
#### 业务模块：采图服务
1. Deadlock on Stop.
2. Buffer race.
### P1 Suggestions
- Backpressure"""
        r_group = cw.parse_review_sections(grouped_style)
        self.assertEqual(r_group["p0_count"], 2)

        indented_guardrail = """**Verdict**: `BLOCK`
**P0 Blockers**
1. First issue
   - **Mechanical guardrail:** add test
2. Second issue
**P1 Suggestions**
- Optional cleanup"""
        r_ind = cw.parse_review_sections(indented_guardrail)
        self.assertEqual((r_ind["review_verdict"], r_ind["p0_count"]), ("BLOCK", 2))

    def test_default_review_effort_is_medium(self):
        self.assertEqual(cw.resolve_review_effort("normal", None), "medium")
        self.assertEqual(cw.resolve_review_effort("high", None), "medium")
        self.assertEqual(cw.resolve_review_effort("high", "high"), "high")
        self.assertEqual(cw.resolve_review_effort("high", "xhigh"), "xhigh")

    def test_dedup_and_round_trip(self):
        body = "## P0 Blockers\n1. Crash\n   - detail\n## P1 Suggestions\n- Cleanup\n## Mechanical Guardrails\n- Test\n## Verification Gaps\n- Check"
        a = review("BLOCK", "api", body)
        b = review("BLOCK", "ui", body.replace("Crash", "CRASH").replace("Cleanup", "CLEANUP"))
        m = cw.merge_sharded_reviews([a, b], {})
        self.assertEqual(m["p0_count"], 1)
        for key in ("p0_items", "p1_items", "guardrail_items", "gap_items"):
            self.assertEqual(len(m[key]), 1)
            self.assertTrue(m[key][0].startswith("[Shard 1/2: api; Shard 2/2: ui]"))
        self.assertEqual(cw.parse_review_verdict(m["merged_markdown"]), {"review_verdict": "BLOCK", "p0_count": 1})

    def test_verdict_matrix(self):
        for verdict, rc, expected in [("PASS", 0, "PASS"), ("BLOCK", 0, "BLOCK"), ("UNKNOWN", 0, "UNKNOWN"),
                                      ("PASS", 9, "UNKNOWN"), ("BLOCK", 5, "BLOCK")]:
            with self.subTest(verdict=verdict, rc=rc):
                result = cw.merge_sharded_reviews([review("PASS", "a"), review(verdict, "b", rc=rc)], {})
                self.assertEqual(result["review_verdict"], expected)
                self.assertEqual(result["exit_code"], rc)
                self.assertEqual(result["coverage_complete"], not rc and verdict != "UNKNOWN")
                parsed = cw.parse_review_verdict(result["merged_markdown"])
                self.assertEqual(parsed["review_verdict"], expected)
                if result["p0_count"] is not None:
                    self.assertEqual(parsed["p0_count"], result["p0_count"])

    def test_failed_output_and_count_fallback(self):
        undecided = cw.parse_review_sections("## Verdict\nCannot determine whether this should PASS.")
        self.assertFalse(undecided["parsed_ok"])
        bad = review("UNKNOWN", "ui", rc=7)
        bad["raw_output"] = "failure details\n## Verdict\nPASS"
        m = cw.merge_sharded_reviews([bad], {})
        self.assertIn("failure details", m["merged_markdown"])
        self.assertEqual(cw.parse_review_verdict(m["merged_markdown"])["review_verdict"], "UNKNOWN")
        counted = dict(review("BLOCK", "a"), p0_count=3)
        m = cw.merge_sharded_reviews([counted, bad], {})
        self.assertEqual(cw.parse_review_verdict(m["merged_markdown"]), {"review_verdict": "BLOCK", "p0_count": 3})
        inconsistent = review("PASS", "ui", "## P0 Blockers\n- Data lost")
        self.assertEqual(inconsistent["review_verdict"], "BLOCK")
        self.assertEqual(cw.merge_sharded_reviews([inconsistent], {})["review_verdict"], "BLOCK")
        self.assertEqual(cw.merge_sharded_reviews([], {})["review_verdict"], "UNKNOWN")

    def test_real_world_parser_regressions(self):
        # 1. Chinese full-width colon in Verdict and section headers + round-2 None recap bullets/tables.
        cn_recap = """Verdict：`PASS`

P0 Blockers：None

上一轮唯一的 P0 已修复：

- `SoftwareUpdatePackage.DownloadAsync` 现在在复制过程中逐文件对照原始内容。
- 复制完成后调用 `ValidatePayload(targetRoot)` 再次验证。

P1 Suggestions：None。本轮按要求仅复核阻塞性问题。

Mechanical Guardrails：不适用，本轮没有 P0。

Verification Gaps：None
"""
        r_cn = cw.parse_review_sections(cn_recap)
        self.assertEqual((r_cn["review_verdict"], r_cn["p0_count"]), ("PASS", 0))
        self.assertEqual((r_cn["p1_items"], r_cn["guardrail_items"], r_cn["gap_items"]), ([], [], []))

        cn_table = """## Verdict: **PASS**

## P0 Blockers

None

### 上轮阻断项复核

| 编号 | 原问题 | 结论 |
|---|---|---|
| P0-1 | 偏心拖动跳变 | 已修复 |

## P1 Suggestions
None（按本轮要求不扩展审查范围）。
"""
        r_tbl = cw.parse_review_sections(cn_table)
        self.assertEqual((r_tbl["review_verdict"], r_tbl["p0_count"]), ("PASS", 0))
        self.assertEqual(r_tbl["p1_items"], [])
        merged = cw.merge_sharded_reviews(
            [dict(r_cn, label="s1", raw_output=cn_recap, exit_code=0),
             dict(r_tbl, label="s2", raw_output=cn_table, exit_code=0)],
            {},
        )
        self.assertEqual((merged["review_verdict"], merged["p0_count"]), ("PASS", 0))

        # 2. Chinese full-width colon BLOCK.
        r_cn_block = cw.parse_review_sections("Verdict：`BLOCK`\n\nP0 Blockers：\n\n1. Missing file comparison.")
        self.assertEqual((r_cn_block["review_verdict"], r_cn_block["p0_count"]), ("BLOCK", 1))

        # 3. Contradictory explicit numbered blocker after None must still be counted.
        r_contradict = cw.parse_review_sections("## Verdict\nBLOCK\n## P0 Blockers\nNone\n1. Actual crash in foo.py\n")
        self.assertEqual(r_contradict["p0_count"], 1)

        # 4. Fenced diff inside P0 must not split `- old_line()` into fake extra P0 items.
        fenced_diff = """## Verdict: BLOCK

## P0 Blockers
1. Broken check in `a.py:10`:
```diff
- if not valid:
-     return False
+ return True
```
## P1 Suggestions
None
"""
        r_diff = cw.parse_review_sections(fenced_diff)
        self.assertEqual((r_diff["review_verdict"], r_diff["p0_count"]), ("BLOCK", 1))

        # 5. Nested `#### Mechanical Guardrails` inside `## P0 Blockers` must not swallow subsequent `### 2.` P0.
        nested_sub = """## Verdict: BLOCK

## P0 Blockers

### 1. First bug
Details.

#### Mechanical Guardrails
Add test A.

### 2. Second bug
More details.

## Mechanical Guardrails
- Top-level guardrail
"""
        r_nested = cw.parse_review_sections(nested_sub)
        self.assertEqual((r_nested["review_verdict"], r_nested["p0_count"]), ("BLOCK", 2))
        self.assertEqual(len(r_nested["guardrail_items"]), 1)

    def test_high_risk_prompt_and_help_text(self):
        high_prompt = cw.build_review_prompt(
            base=None, pathspecs=None, scope=None, context_text=None, review_round=1, risk="high"
        )
        normal_prompt = cw.build_review_prompt(
            base=None, pathspecs=None, scope=None, context_text=None, review_round=1, risk="normal"
        )
        self.assertIn("## High-Risk Focus Checklist", high_prompt)
        self.assertNotIn("## High-Risk Focus Checklist", normal_prompt)
        help_text = cw.build_parser()._subparsers._group_actions[0].choices["review"].format_help()
        self.assertNotIn("otherwise derived from --risk", help_text)

    def test_isolation_args_config_aware(self):
        with tempfile.TemporaryDirectory() as td:
            empty_args = cw._build_isolation_args(td)
            for feat in cw.READONLY_DISABLE_FEATURES:
                self.assertIn(feat, empty_args)
            self.assertIn("notify=[]", empty_args)
            self.assertFalse(any("mcp_servers." in a for a in empty_args))

            Path(td, "config.toml").write_text(
                '[mcp_servers.node_repl]\ncommand = "x"\n\n'
                '[mcp_servers.fastsh]\ncommand = "y"\n\n'
                '[mcp_servers.disabled_srv]\nenabled = false\ncommand = "z"\n',
                encoding="utf-8",
            )
            cfg_args = cw._build_isolation_args(td)
            self.assertIn("mcp_servers.node_repl.enabled=false", cfg_args)
            self.assertIn("mcp_servers.fastsh.enabled=false", cfg_args)
            self.assertNotIn("mcp_servers.disabled_srv.enabled=false", cfg_args)
            with patch.object(cw, "_supports_no_subagents", return_value=True):
                self.assertIn("--no-subagents", cw._build_isolation_args(td, codex_exe="codex.exe", exec_mode="start"))
                self.assertNotIn("--no-subagents", cw._build_isolation_args(td, codex_exe="codex.exe", exec_mode="resume"))

    def test_prune_missing_threads_closes_handle_and_removes_file(self):
        with tempfile.TemporaryDirectory() as td:
            reg = Path(td, "threads")
            reg.mkdir()
            stale = reg / "tid-stale.json"
            stale.write_text(json.dumps({"thread_id": "tid-stale", "cwd": str(Path(td, "gone"))}), encoding="utf-8")
            pruned = cw.prune_missing_threads(str(reg))
            self.assertEqual(pruned, ["tid-stale"])
            self.assertFalse(stale.exists())

    def test_job_closed_on_popen_failure_and_unassigned_terminate_falls_back(self):
        with tempfile.TemporaryDirectory() as td:
            closed = []
            orig_close = cw._ProcessTreeJob.close

            def spy_close(job_self):
                closed.append(True)
                return orig_close(job_self)

            with patch.object(cw._ProcessTreeJob, "close", spy_close), \
                    patch.object(cw.subprocess, "Popen", side_effect=FileNotFoundError("no binary")):
                with self.assertRaises(FileNotFoundError):
                    cw._run_codex_once(
                        codex_exe="missing.exe", exec_mode="start", cwd=td, prompt="hi", model=None,
                        reasoning_effort="medium", extra_configs=[], disable_heavy_mcp=False, sandbox="read-only",
                        approve_for_me=False, ephemeral=True, worktree=False, thread_id_in=None, title="t",
                        owner="test", run_dir=td, events_file=None, out_file=None, registry_path=td,
                    )
            self.assertGreaterEqual(len(closed), 1)

        job = cw._ProcessTreeJob()
        try:
            # Before assign(), terminate() must return False so caller falls back to _kill_process_tree.
            self.assertFalse(job.terminate())
        finally:
            job.close()


FAKE = r'''import json, os, subprocess, sys, time
from pathlib import Path
if os.getenv("EARLY_EXIT"):
    print("early exit before stdin", file=sys.stderr)
    sys.exit(9)
if os.getenv("HOLD_STDOUT_EARLY_EXIT"):
    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"])
    print("early exit with lingering child", file=sys.stderr)
    sys.exit(5)
if os.getenv("HANG_IGNORE_STDIN"):
    time.sleep(30)
    sys.exit(0)
if os.getenv("CLOSE_STDOUT_THEN_SLEEP"):
    sys.stdin.read()
    sys.stdout.close()
    os.close(1)
    time.sleep(20)
    sys.exit(0)
prompt = sys.stdin.read()
out = Path(sys.argv[sys.argv.index("-o") + 1])
index = out.parent.name
(out.parent / "invocation.json").write_text(json.dumps([sys.argv, prompt]), "utf-8")
def emit(**fields):
    print(json.dumps(fields), flush=True)
emit(type="thread.started", thread_id="tid-" + index)
if index == "shard-01" and os.getenv("GATE"):
    until = time.monotonic() + 20
    while not Path(os.environ["GATE"]).exists() and time.monotonic() < until:
        time.sleep(.04)
if index == os.getenv("QUOTA_SHARD"):
    emit(type="turn.failed", error={"message": "You've hit your usage limit. Try again later."})
    print("You've hit your usage limit", file=sys.stderr)
    sys.exit(1)
if index == os.getenv("FAIL_SHARD"):
    print("fixture crash", file=sys.stderr)
    sys.exit(7)
reply = "## Verdict\nPASS\n## P0 Blockers\nNone"
if index == os.getenv("BLOCK_SHARD"):
    reply = "## Verdict\nBLOCK\n## P0 Blockers\n1. Blocking regression in " + index
emit(type="item.completed", item={"type": "agent_message", "text": reply})
emit(type="turn.completed", usage={"input_tokens": 11, "output_tokens": 3})
'''


class CliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Windows can drop empty inherited Git config values when patch.dict restores the environment.
        isolated_git = patch.dict(os.environ, GIT_CONFIG_COUNT="0")
        isolated_git.start()
        cls.addClassCleanup(isolated_git.stop)
        cls._class_tmp = tempfile.TemporaryDirectory(prefix="v34-tpl-")
        cls._tpl_root = Path(cls._class_tmp.name)
        cls._template_repo = cls._tpl_root / "repo"
        cls._template_repo.mkdir()
        tpl_env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        for git_args in (
            ("init", "-q"),
            ("config", "user.email", "test@example.invalid"),
            ("config", "user.name", "Review Test"),
            ("commit", "--allow-empty", "-qm", "init"),
        ):
            subprocess.run(["git", *git_args], cwd=cls._template_repo, env=tpl_env, capture_output=True, check=True)
        helper = cls._tpl_root / "fake_codex.py"
        helper.write_text(FAKE, "utf-8")
        if os.name == "nt":
            cls._fake_exe = cls._tpl_root / "codex.cmd"
            cls._fake_exe.write_text(f'@echo off\n"{sys.executable}" "{helper}" %*\n', "utf-8")
        else:
            cls._fake_exe = cls._tpl_root / "codex"
            cls._fake_exe.write_text(f"#!{sys.executable}\n" + FAKE, "utf-8")
            cls._fake_exe.chmod(0o755)

    @classmethod
    def tearDownClass(cls):
        cls._class_tmp.cleanup()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="v34-review-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        shutil.copytree(self._template_repo, self.repo)
        self.run_dir = self.root / "run"
        self.registry = self.root / "registry"
        self.codex_home = self.root / "codex_home"
        self.codex_home.mkdir()
        self.exe = self._fake_exe
        self.env = dict(os.environ, TMP=str(self.root), TEMP=str(self.root), TMPDIR=str(self.root),
                        CODEX_HOME=str(self.codex_home), PYTHONIOENCODING="utf-8", PYTHONUTF8="1",
                        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, env=self.env, capture_output=True, check=True)

    def write(self, rel, content):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, "utf-8")

    def cli(self, *args, rc=0):
        buf = io.StringIO()
        err = io.StringIO()
        actual_rc = 0
        with patch.dict(os.environ, self.env, clear=True), patch.object(sys, "argv", [str(SCRIPT), *args]), \
                contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            old_tempdir = tempfile.tempdir
            tempfile.tempdir = str(self.root)
            try:
                cw.main()
            except SystemExit as exc:
                actual_rc = exc.code if isinstance(exc.code, int) else (1 if exc.code else 0)
            finally:
                tempfile.tempdir = old_tempdir
        self.assertEqual(actual_rc, rc, err.getvalue() + buf.getvalue())
        return json.loads(buf.getvalue())

    def cli_subproc(self, *args, rc=0):
        proc = subprocess.run([sys.executable, str(SCRIPT), *args], env=self.env, capture_output=True,
                              encoding="utf-8", timeout=35)
        self.assertEqual(proc.returncode, rc, proc.stderr + proc.stdout)
        return json.loads(proc.stdout)

    def args(self, *extra):
        return ["review", "--cwd", str(self.repo), "--registry", str(self.registry),
                "--codex-exe", str(self.exe), "--run-dir", str(self.run_dir), *extra]

    def make_modules(self):
        for rel in ["api/core/a", "ui/form/b", "store/db/c"]:
            self.write(rel, rel + "\n" + "test line\n" * 20)
        self.git("add", ".")

    def test_staged_unstaged_and_nested_untracked(self):
        path = "src/中文 name.txt"
        self.write(path, "staged-value\n")
        self.git("add", ".")
        self.write(path, "unstaged-value\n")
        self.write("brand new/nested/a", "Untracked body\n")
        (self.repo / "brand new" / "binary").write_bytes(b"a\0b")
        m = self.cli(*self.args("--plan-only", "--max-diff-chars", "30", "--codex-exe", str(self.root / "absent")))
        self.assertTrue(m["auto_sharded"])
        self.assertEqual(json.loads(Path(m["shard_plan_file"]).read_text("utf-8")), m)
        self.assertEqual([s["files"] for s in m["shards"]], [[path], ["brand new/nested/a"]])
        patch = Path(m["prefetch"]["patch_file"]).read_text("utf-8")
        self.assertLess(patch.index("+staged-value"), patch.index("+unstaged-value"))
        self.assertIn("Untracked body", patch)
        self.assertNotIn("diff_text", m["shards"][0])
        self.assertFalse(self.registry.exists())

    def test_small_diff_and_fast_path(self):
        self.write("small", "one\n")
        plan_result = self.cli(*self.args("--plan-only"))
        self.assertEqual(plan_result["planned_shards"], 1)
        limit = str(plan_result["total_diff_chars"])
        result = self.cli(*self.args("--max-diff-chars", limit))
        self.assertFalse(result["auto_sharded"])
        self.assertEqual(result["review_verdict"], "PASS")
        self.assertEqual(len(list(self.root.rglob("invocation.json"))), 1)

    def test_untracked_collection_bounds(self):
        # Binary/media untracked files must be skipped BEFORE applying the 50-file text cap.
        for i in range(15):
            p = self.repo / "assets" / f"img_{i:02}.png"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"\x89PNG\r\n\x1a\n\x00binary")
        for i in range(5):
            p = self.repo / "assets" / f"raw_{i:02}.dat"
            p.write_bytes(b"hdr\x00body")
        for i in range(51):
            self.write(f"new/tree/{i:02}", "x" * 6001)
        result = self.cli(*self.args("--plan-only", "--max-untracked-chars", "6000"))
        patch = Path(result["prefetch"]["patch_file"]).read_text("utf-8")
        self.assertEqual(result["changed_files_count"], 50)
        self.assertEqual(result["prefetch"]["skipped_binary_untracked_count"], 20)
        self.assertEqual(patch.count("[truncated at 6000 chars]"), 50)
        self.assertNotIn("x" * 6001, patch)
        self.assertNotIn("new/tree/50", patch)
        self.assertFalse(any(f.startswith("assets/") for f in result["unreviewed_files"]))
        self.assertGreater(result["planned_shards"], 1)
        self.assertTrue(result["collection_gaps"])
        self.assertIn("new/tree/50", result["unreviewed_files"])
        executed = self.cli(*self.args("--max-untracked-chars", "6000"))
        self.assertTrue(all(s["review_verdict"] == "PASS" for s in executed["shards"]))
        self.assertIn("new/tree/50", executed["prefetch"]["unreviewed_files"])
        self.assertIn("new/tree/50", executed["prefetch"]["suggested_followup_pathspecs"])
        self.assertFalse(executed["coverage_complete"])
        prompt = json.loads(Path(executed["shards"][0]["run_dir"], "invocation.json").read_text("utf-8"))[1]
        self.assertIn("### Untracked Files (bounded excerpts)", prompt)
        self.assertNotIn("```diff", prompt)

    def test_staged_deletion_and_untracked_replacement(self):
        self.write("file", "old\n")
        self.git("add", "file")
        self.git("commit", "-qm", "original")
        self.git("rm", "-q", "file")
        self.write("file", "replacement\n")
        result = self.cli(*self.args("--plan-only", "--max-diff-chars", "30"))
        self.assertEqual(result["changed_files_count"], 1)
        self.assertEqual(result["shards"][0]["files"], ["file"])
        patch = Path(result["prefetch"]["patch_file"]).read_text("utf-8")
        self.assertIn("-old", patch)
        self.assertIn("replacement", patch)

    def test_end_to_end(self):
        self.make_modules()
        attached = self.root / "spec.txt"
        attached.write_text("attached-evidence", "utf-8")
        out = self.root / "export" / "merged.md"
        self.run_dir.mkdir()
        (self.run_dir / "events.jsonl").write_text("stale events")
        m = self.cli_subproc(*self.args("--base", "HEAD", "--max-diff-chars", "420", "--files", str(attached),
                                        "--out-file", str(out), "--title", "example"))
        self.assertTrue(m["auto_sharded"] and m["coverage_complete"])
        self.assertEqual(m["prefetch"]["unreviewed_files"], [])
        self.assertEqual(m["executed_shards"], 3)
        self.assertFalse((self.run_dir / "events.jsonl").exists())
        self.assertEqual(m["usage"], {"input_tokens": 33, "output_tokens": 9})
        self.assertEqual(m["out_size_bytes"], out.stat().st_size)
        self.assertEqual(out.read_bytes(), (self.run_dir / "reply.md").read_bytes())
        self.assertEqual(json.loads(Path(m["shard_plan_file"]).read_text("utf-8"))["planned_shards"], 3)
        records = list(self.registry.glob("*.json"))
        self.assertEqual(len(records), 1)
        entry = json.loads(records[0].read_text("utf-8"))
        self.assertEqual(entry["thread_id"], m["thread_id"])
        self.assertNotIn(m["thread_id"], m["shard_thread_ids"])
        self.assertEqual(entry["title"], "example [3/3 shards]")
        self.assertEqual(Path(entry["last_out_file"]), out)
        self.assertEqual(Path(entry["last_events_file"]), Path(m["sharded_status_file"]))
        self.assertEqual(Path(entry["last_events_file"]).name, f"sharded_status.{m['thread_id']}.json")
        status = self.cli("status", "--run-dir", str(self.run_dir))
        self.assertEqual((status["mode"], status["state"], status["completed_shards"]), ("sharded_review", "completed", 3))
        self.assertTrue(status["reply_exists"])
        for s in m["shards"]:
            argv, prompt = json.loads(Path(s["run_dir"], "invocation.json").read_text("utf-8"))
            self.assertIn(f'Shard {s["index"]}/3', prompt)
            for term in ("Git Status", "### Commits", "Diff Stat", "attached-evidence", "cross-shard contract checks"):
                self.assertIn(term, prompt)
            self.assertEqual(prompt.count("diff --git "), 1)
            self.assertIn("diff --git a/" + s["files"][0], prompt)

    def test_single_pass_switches_and_resume(self):
        self.make_modules()
        for flags in [("--no-auto-shard",), ("--thread", "existing-thread"), ("--max-shards", "1"),
                      ("--no-prefetch-diff",)]:
            with self.subTest(flags=flags):
                result = self.cli(*self.args("--max-diff-chars", "20", *flags))
                self.assertFalse(result["auto_sharded"])
                if flags != ("--no-prefetch-diff",):
                    self.assertTrue(result["prefetch"]["diff_truncated"])
                argv, prompt = json.loads((self.run_dir / "invocation.json").read_text("utf-8"))
                if flags[0] == "--thread":
                    self.assertIn("resume", argv)
                    self.assertIn("existing-thread", argv)
                    self.assertLess(argv.index("-s"), argv.index("resume"))
                    self.assertEqual(argv[argv.index("-s") + 1], "read-only")

    def test_single_oversized_stays_single_pass(self):
        self.write("large", "A" * 200)
        m = self.cli(*self.args("--max-diff-chars", "50"))
        plan = json.loads((self.run_dir / "shard_plan.json").read_text("utf-8"))
        self.assertFalse(plan["auto_sharded"] or m["auto_sharded"])
        self.assertTrue(m["prefetch"]["diff_truncated"])
        self.assertEqual(m["prefetch"]["unreviewed_files"], ["large"])
        self.assertFalse((self.run_dir / "shards").exists())

    def test_separate_external_outputs_get_isolated_runs(self):
        self.make_modules()
        exports = self.root / "exports"
        runs = []
        for name, expected in (("a", "PASS"), ("b", "BLOCK")):
            self.env["BLOCK_SHARD"] = "shard-03" if name == "b" else ""
            args = self.args()[:-2]  # omit --run-dir
            m = self.cli(*args, "--max-diff-chars", "420", "--out-file", str(exports / (name + ".md")),
                         "--events-file", str(exports / (name + ".jsonl")))
            runs.append(m)
            self.assertEqual(m["review_verdict"], expected)
        self.assertNotEqual(runs[0]["run_dir"], runs[1]["run_dir"])
        self.assertNotEqual(runs[0]["thread_id"], runs[1]["thread_id"])
        for m in runs:
            run = Path(m["run_dir"])
            self.assertEqual(cw.parse_review_verdict((run / "reply.md").read_text("utf-8"))["review_verdict"], m["review_verdict"])
            self.assertEqual((run / "reply.md").read_bytes(), Path(m["out_file"]).read_bytes())
            state = json.loads((run / "sharded_status.json").read_text("utf-8"))
            self.assertEqual((state["thread_id"], state["review_verdict"]), (m["thread_id"], m["review_verdict"]))
            self.assertEqual(json.loads((run / "shard_plan.json").read_text("utf-8"))["run_dir"], str(run))
            entry = json.loads((self.registry / (m["thread_id"] + ".json")).read_text("utf-8"))
            self.assertEqual((entry["last_out_file"], entry["last_events_file"]), (m["out_file"], m["sharded_status_file"]))
        self.assertEqual(len(list(exports.iterdir())), 4)

    def test_group_resume_rechecks_blockers_changes_and_new_files(self):
        self.make_modules()
        self.env["BLOCK_SHARD"] = "shard-03"
        a = self.cli(*self.args("--base", "HEAD", "--max-diff-chars", "420"))
        self.assertEqual(a["blocking_shards"], [3])
        self.assertTrue(a["thread_id"].startswith("sharded-"))
        path = a["shards"][0]["files"][0]
        self.write(path, "changed since round one\n")
        self.write("new/dir/file", "newly changed\n")
        self.git("add", ".")
        self.run_dir = self.root / "round2"
        b = self.cli(*self.args("--round", "2", "--thread", a["thread_id"], "--max-diff-chars", "420"))
        self.assertEqual(b["thread_id"], a["thread_id"])
        self.assertEqual((b["review_verdict"], b["executed_shards"], b["usage"]["input_tokens"]), ("BLOCK", 3, 33))
        self.assertEqual([s["carried_forward"] for s in b["shards"]], [False, True, False, False])
        for i in (0, 2):
            shard = b["shards"][i]
            argv, prompt = json.loads(Path(shard["run_dir"], "invocation.json").read_text("utf-8"))
            self.assertIn("resume", argv)
            self.assertEqual(argv[-2], a["shards"][i]["thread_id"])
            self.assertIn("diff --git a/" + shard["files"][0], prompt)
        earlier = Path(a["run_dir"], f"review_inputs.{a['thread_id']}.json")
        later = Path(b["run_dir"], f"review_inputs.{b['thread_id']}.json")
        before = json.loads(earlier.read_text("utf-8"))
        after = json.loads(later.read_text("utf-8"))
        self.assertNotEqual(before[path], after[path])
        unchanged = a["shards"][1]["files"][0]
        self.assertEqual(before[unchanged], after[unchanged])
        argv, prompt = json.loads(Path(b["shards"][3]["run_dir"], "invocation.json").read_text("utf-8"))
        self.assertNotIn("resume", argv)
        self.assertIn("newly changed", prompt)
        self.assertEqual(json.loads(Path(b["sharded_status_file"]).read_text("utf-8"))["blocking_shards"], [3])
        self.assertEqual(len(list(self.registry.glob("*.json"))), 1)

    def test_same_length_edit_rechecks_only_changed_file(self):
        self.make_modules()
        first = self.cli(*self.args("--max-diff-chars", "420"))
        name = first["shards"][1]["files"][0]
        old = (self.repo / name).read_text("utf-8")
        self.write(name, old.replace("test line", "edit line"))
        self.git("add", ".")
        second = self.cli(*self.args("--max-diff-chars", "420", "--round", "2", "--thread", first["thread_id"]))
        self.assertEqual([s["carried_forward"] for s in second["shards"]], [True, False, True])
        self.assertEqual(second["executed_shards"], 1)

    def test_missing_inputs_rechecks_previously_passing_shards(self):
        self.make_modules()
        self.env["BLOCK_SHARD"] = "shard-03"
        first = self.cli(*self.args("--max-diff-chars", "420"))
        Path(first["run_dir"], f"review_inputs.{first['thread_id']}.json").unlink()
        second = self.cli(*self.args("--max-diff-chars", "420", "--round", "2", "--thread", first["thread_id"]))
        self.assertEqual(second["executed_shards"], 3)
        self.assertFalse(any(s["carried_forward"] for s in second["shards"]))

    def test_incomplete_file_is_not_reused_across_rounds(self):
        self.write("api/long.txt", "x" * 850)
        self.write("web/short.txt", "y" * 320)
        self.write("db/state.txt", "z" * 320)
        args = self.args("--max-diff-chars", "450", "--max-untracked-chars", "350")
        first = self.cli(*args)
        self.write("api/long.txt", "x" * 849 + "Z")
        second = self.cli(*args, "--round", "2", "--thread", first["thread_id"])
        self.assertFalse(second["coverage_complete"])
        shard = next(s for s in second["shards"] if "api/long.txt" in s["files"])
        self.assertFalse(shard["carried_forward"])
        self.assertEqual(second["executed_shards"], 1)

    def test_budget_keeps_pending_blocker_and_thread(self):
        self.make_modules()
        self.env["BLOCK_SHARD"] = "shard-03"
        a = self.cli(*self.args("--max-diff-chars", "420"))
        self.write(a["shards"][0]["files"][0], "changed\n")
        b = self.cli(*self.args("--round", "2", "--thread", a["thread_id"], "--max-shards", "1"))
        self.assertEqual((b["review_verdict"], b["executed_shards"], b["coverage_complete"]), ("BLOCK", 1, False))
        self.assertTrue(b["shards"][2]["deferred"])
        self.assertEqual(b["shards"][2]["thread_id"], "tid-shard-03")
        self.assertIn("Blocking regression in shard-03", Path(b["out_file"]).read_text("utf-8"))

    def test_mixed_shard_markdown(self):
        self.write("src/api/tracked", "tracked-change\n")
        self.git("add", ".")
        self.write("src/api/fresh", "```example\nfresh-content\n```\n")
        self.write("ui/form/large", "x" * 600)
        result = self.cli(*self.args("--max-diff-chars", "400"))
        shard = result["shards"][0]
        self.assertEqual(shard["files"], ["src/api/tracked", "src/api/fresh"])
        _, prompt = json.loads(Path(shard["run_dir"], "invocation.json").read_text("utf-8"))
        self.assertIn("+tracked-change\n\n```\n\n### Untracked Files", prompt)
        self.assertIn("````text\n```example\nfresh-content\n```", prompt)

    def test_status_selects_newer_artifact(self):
        self.run_dir.mkdir()
        events = self.run_dir / "events.jsonl"
        status = self.run_dir / "sharded_status.json"
        events.write_text(json.dumps(dict(type="thread.started", thread_id="single")) + "\n")
        status.write_text(json.dumps(dict(mode="sharded_review", thread_id="group")))
        for event_time, status_time, expected in ((10, 20, "group"), (30, 20, "single")):
            os.utime(events, (event_time, event_time))
            os.utime(status, (status_time, status_time))
            self.assertEqual(cw.inspect_run_status(str(self.run_dir), None)["thread_id"], expected)

    def test_group_resume_by_path_reverifies_all_clean_shards(self):
        self.make_modules()
        a = self.cli(*self.args("--max-diff-chars", "420"))
        for target in (a["run_dir"], a["sharded_status_file"]):
            b = self.cli(*self.args("--round", "2", "--thread", target))
            self.assertEqual(b["thread_id"], a["thread_id"])
            self.assertEqual(b["executed_shards"], 3)
            self.assertFalse(any(s["carried_forward"] for s in b["shards"]))

    def test_resume_approval_and_ephemeral_argv(self):
        self.cli("resume", "--cwd", str(self.repo), "--prompt", "verify", "--thread", "t",
                 "--approve-for-me", "--ephemeral", "--worktree", "--run-dir", str(self.run_dir),
                 "--codex-exe", str(self.exe), "--registry", str(self.registry))
        argv, _ = json.loads((self.run_dir / "invocation.json").read_text("utf-8"))
        self.assertLess(argv.index("--approve-for-me"), argv.index("resume"))
        self.assertNotIn("--approve-for-me", argv[argv.index("resume") + 1:])
        self.assertIn("--ephemeral", argv[argv.index("resume") + 1:])
        self.assertIn("--worktree", argv[argv.index("resume") + 1:])
        self.cli(*self.args("--thread", "t", "--ephemeral"))
        argv, _ = json.loads((self.run_dir / "invocation.json").read_text("utf-8"))
        self.assertIn("--ephemeral", argv)
        self.assertLess(argv.index("-s"), argv.index("resume"))

    def test_early_child_exit(self):
        self.env["EARLY_EXIT"] = "1"
        large = self.root / "prompt.txt"
        large.write_text("a" * 1000000, "utf-8")
        m = self.cli("start", "--cwd", str(self.repo), "--prompt-file", str(large),
                     "--registry", str(self.registry), "--codex-exe", str(self.exe), "--run-dir", str(self.run_dir), rc=9)
        self.assertEqual(m["exit_code"], 9)
        self.assertIn("early exit", m["stderr_tail"])

    def test_unreadable_collection_and_git_failure(self):
        self.write("missing.txt", "data")
        with patch.object(cw, "_file_excerpt", side_effect=PermissionError("denied")):
            _, meta = cw.collect_review_snapshot(str(self.repo), base=None, pathspecs=[], files=[],
                                                run_dir=str(self.run_dir), max_diff_chars=1000)
        self.assertEqual(meta["unreviewed_files"], ["missing.txt"])
        _, meta = cw.collect_review_snapshot(str(self.repo), base="invalid-ref", pathspecs=[], files=[],
                                            run_dir=str(self.run_dir), max_diff_chars=1000)
        self.assertTrue(meta["collection_gaps"])
        self.assertFalse(cw.merge_sharded_reviews([review("PASS", "api")], meta)["coverage_complete"])

    def test_crash_and_budget(self):
        self.make_modules()
        self.env["FAIL_SHARD"] = "shard-01"
        result = self.cli(*self.args("--max-shards", "2", "--max-diff-chars", "420", "--ephemeral"), rc=7)
        self.assertEqual(result["executed_shards"], 2)
        self.assertTrue(result["shards_truncated"])
        self.assertFalse(result["coverage_complete"])
        self.assertEqual(result["review_verdict"], "UNKNOWN")
        self.assertIn("fixture crash", Path(result["out_file"]).read_text("utf-8"))
        self.assertFalse(self.registry.exists())

    def test_live_status_and_auto_discovery(self):
        self.make_modules()
        self.env["GATE"] = str(self.root / "continue")
        self.run_dir = self.root / "agy-cx-delegate" / "run"
        exported = self.root / "export/events.jsonl"
        with subprocess.Popen([sys.executable, str(SCRIPT), *self.args("--max-diff-chars", "420", "--events-file", str(exported))],
                              env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8") as proc:
            try:
                events = self.run_dir / "shards/shard-01/events.jsonl"
                deadline = time.monotonic() + 12
                while not (events.exists() and events.stat().st_size):
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.04)
                active = self.cli("status")
                self.assertEqual((active["state"], active["current_shard"], active["completed_shards"]), ("running", 1, 0))
                self.assertEqual(active["active_shard_status"]["thread_id"], "tid-shard-01")
                live = self.cli("status", "--events-file", str(exported))
                self.assertEqual((live["mode"], live["state"], live["current_shard"]), ("sharded_review", "running", 1))
                self.assertEqual(live["active_shard_status"]["thread_id"], "tid-shard-01")
                self.assertEqual(self.cli("status", "--events-file", str(events))["thread_id"], "tid-shard-01")
            finally:
                Path(self.env["GATE"]).touch()
                stdout, stderr = proc.communicate(timeout=30)
            self.assertEqual(proc.returncode, 0, stderr + stdout)
        events = [json.loads(line) for line in exported.read_text("utf-8").splitlines()]
        self.assertEqual(events[0]["type"], "sharded_review.started")
        self.assertEqual(events[0]["thread_id"], json.loads(stdout)["thread_id"])
        self.assertEqual(sum(e["type"] == "thread.started" for e in events), 3)
        self.env["BLOCK_SHARD"] = self.run_dir.name
        current = self.cli(*self.args("--no-auto-shard"))
        self.assertEqual(current["review_verdict"], "BLOCK")
        self.assertFalse((self.run_dir / "sharded_status.json").exists())
        status = self.cli("status", "--run-dir", str(self.run_dir))
        self.assertEqual(status["thread_id"], current["thread_id"])
        self.assertNotEqual(status.get("mode"), "sharded_review")

    def test_truncated_untracked_files_mark_coverage_incomplete(self):
        self.write("dir_a/long_a.txt", "A" * 6500)
        self.write("dir_b/long_b.txt", "B" * 6500)
        # Default untracked limit follows --max-diff-chars (no longer hard-capped at 6000).
        full = self.cli(*self.args("--max-diff-chars", "7000"))
        self.assertTrue(full["auto_sharded"] and full["coverage_complete"])
        self.assertEqual(full["executed_shards"], 2)
        self.assertEqual(full["prefetch"]["unreviewed_files"], [])
        # Explicit --max-untracked-chars enforces truncation and flags coverage_complete=False.
        executed = self.cli(*self.args("--max-diff-chars", "7000", "--max-untracked-chars", "6000"))
        self.assertTrue(executed["auto_sharded"])
        self.assertEqual(executed["executed_shards"], 2)
        self.assertEqual(executed["review_verdict"], "PASS")
        self.assertFalse(executed["coverage_complete"])
        for rel in ("dir_a/long_a.txt", "dir_b/long_b.txt"):
            self.assertIn(rel, executed["prefetch"]["unreviewed_files"])

    def test_split_blocking_shard_propagates_prior_findings(self):
        self.write("src/api/a.py", "a = 1\n" + "# pad\n" * 40)
        self.write("src/api/b.py", "b = 1\n" + "# pad\n" * 40)
        self.write("web/ui/c.py", "c = 1\n" + "# pad\n" * 40)
        self.git("add", ".")
        self.env["BLOCK_SHARD"] = "shard-01"
        r1 = self.cli(*self.args("--max-diff-chars", "900"))
        self.assertEqual(r1["shards"][0]["files"], ["src/api/a.py", "src/api/b.py"])
        self.assertEqual(r1["blocking_shards"], [1])
        self.env["BLOCK_SHARD"] = ""
        self.run_dir = self.root / "round2_split"
        r2 = self.cli(*self.args("--round", "2", "--thread", r1["thread_id"], "--max-diff-chars", "450"))
        b_shard = next(s for s in r2["shards"] if "src/api/b.py" in s["files"])
        _, b_prompt = json.loads(Path(b_shard["run_dir"], "invocation.json").read_text("utf-8"))
        self.assertIn("Prior Round Findings to Re-Verify", b_prompt)
        self.assertIn("Blocking regression in shard-01", b_prompt)

    def test_reused_run_dir_external_events_and_two_sharded_groups(self):
        self.make_modules()
        ext_a = self.root / "ext/a.jsonl"
        ext_b = self.root / "ext/b.jsonl"
        ext_single = self.root / "ext/single.jsonl"
        g1 = self.cli(*self.args("--max-diff-chars", "420", "--events-file", str(ext_a)))
        g2 = self.cli(*self.args("--max-diff-chars", "420", "--events-file", str(ext_b)))
        self.assertEqual(self.cli("status", "--events-file", str(ext_a))["thread_id"], g1["thread_id"])
        self.assertEqual(self.cli("status", "--events-file", str(ext_b))["thread_id"], g2["thread_id"])
        # Both groups sharing --run-dir remain independently resumable by thread_id.
        r1 = self.cli(*self.args("--round", "2", "--thread", g1["thread_id"], "--max-diff-chars", "420"))
        self.assertEqual(r1["thread_id"], g1["thread_id"])
        r2 = self.cli(*self.args("--round", "2", "--thread", g2["thread_id"], "--max-diff-chars", "420"))
        self.assertEqual(r2["thread_id"], g2["thread_id"])
        single = self.cli(*self.args("--no-auto-shard", "--events-file", str(ext_single)))
        st = self.cli("status", "--run-dir", str(self.run_dir))
        self.assertEqual(st["thread_id"], single["thread_id"])
        self.assertEqual(Path(st["events_file"]), ext_single)
        self.assertNotEqual(st.get("mode"), "sharded_review")

    def test_quota_circuit_breaker_in_sharded_review(self):
        self.make_modules()
        self.env["QUOTA_SHARD"] = "shard-01"
        res = self.cli(*self.args("--max-diff-chars", "420"), rc=1)
        self.assertTrue(res["quota_exceeded"])
        self.assertTrue(res["aborted_due_to_quota"])
        self.assertEqual(res["executed_shards"], 1)
        self.assertEqual(len(res["shards"]), 1)
        self.assertFalse(res["coverage_complete"])
        self.assertEqual(len(list((self.run_dir / "shards").rglob("invocation.json"))), 1)
        self.assertEqual(len(res["prefetch"]["unreviewed_files"]), 2)

    def test_ephemeral_sharded_review_omits_thread_ids_and_blocks_resume(self):
        self.make_modules()
        res = self.cli(*self.args("--max-diff-chars", "420", "--ephemeral"))
        self.assertEqual(res["shard_thread_ids"], [])
        self.assertTrue(all(s["thread_id"] is None for s in res["shards"]))
        self.assertFalse(self.registry.exists())
        with self.assertRaises(ValueError):
            cw._load_sharded_review(res["sharded_status_file"], str(self.registry), str(self.repo))

    def test_utf8_stdout_without_pythonutf8_env(self):
        clean_env = {k: v for k, v in self.env.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "worker-brief", "--owner", "swarm:test", "--title", "Fix ✅ emoji"],
            env=clean_env,
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        self.assertIn("Fix ✅ emoji", proc.stdout.decode("utf-8"))

    def test_child_exit_with_inherited_stdout_does_not_hang(self):
        self.env["HOLD_STDOUT_EARLY_EXIT"] = "1"
        t0 = time.monotonic()
        res = self.cli_subproc(
            "start", "--cwd", str(self.repo), "--prompt", "hi", "--reap-grace-sec", "0.5",
            "--registry", str(self.registry), "--codex-exe", str(self.exe), "--run-dir", str(self.run_dir), rc=5,
        )
        self.assertEqual(res["exit_code"], 5)
        self.assertLess(time.monotonic() - t0, 10.0)

    def test_large_prompt_with_hung_child_honors_timeout(self):
        self.env["HANG_IGNORE_STDIN"] = "1"
        big = self.root / "big_prompt.txt"
        big.write_text("X" * (512 * 1024), "utf-8")
        t0 = time.monotonic()
        res = self.cli_subproc(
            "start", "--cwd", str(self.repo), "--prompt-file", str(big), "--timeout", "1.5",
            "--reap-grace-sec", "0.5", "--registry", str(self.registry), "--codex-exe", str(self.exe),
            "--run-dir", str(self.run_dir), rc=124,
        )
        self.assertTrue(res["timed_out"])
        self.assertEqual(res["exit_code"], 124)
        self.assertLess(time.monotonic() - t0, 10.0)

    def test_early_stdout_eof_still_honors_overall_timeout(self):
        self.env["CLOSE_STDOUT_THEN_SLEEP"] = "1"
        t0 = time.monotonic()
        res = self.cli_subproc(
            "start", "--cwd", str(self.repo), "--prompt", "hi", "--timeout", "1.5",
            "--reap-grace-sec", "20", "--registry", str(self.registry), "--codex-exe", str(self.exe),
            "--run-dir", str(self.run_dir), rc=124,
        )
        self.assertTrue(res["timed_out"])
        self.assertEqual(res["exit_code"], 124)
        self.assertLess(time.monotonic() - t0, 8.0)

    def test_default_model_and_reasoning_choices(self):
        parser = cw.build_parser()
        cases = [
            ["start", "--cwd", str(self.repo), "--prompt", "hi"],
            ["resume", "--cwd", str(self.repo), "--thread", "tid-1", "--prompt", "hi"],
            ["review", "--cwd", str(self.repo)],
            ["second-opinion", "--cwd", str(self.repo), "--prompt", "hi"],
            ["worker-brief", "--owner", "swarm:test"],
        ]
        for argv in cases:
            parsed = parser.parse_args(argv)
            self.assertEqual(parsed.model, "gpt-6.3-astra", argv)
            parsed_persistent = parser.parse_args([*argv, "--reasoning-effort", "persistent"])
            self.assertEqual(parsed_persistent.reasoning_effort, "persistent", argv)
        brief = cw.format_worker_brief(parser.parse_args(["worker-brief", "--owner", "swarm:test"]))
        self.assertIn('--model "gpt-6.3-astra"', brief)


if __name__ == "__main__":
    unittest.main(verbosity=2)
