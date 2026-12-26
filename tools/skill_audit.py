#!/usr/bin/env python3
"""Reusable skill library auditor and anti-cheat diff guard for Antigravity.

Synthesizes progressive-disclosure checks (openai/skills), token-budget hygiene
(chrome-devtools-mcp & writing-for-agents), Default-agent guardrails, and
5-class anti-cheat diff verification (constraint-driven-development).
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

GEMINI_ROOT = Path.home() / ".gemini"

FORBIDDEN_SKILL_DOCS = {"README.md", "CHANGELOG.md", "INSTALLATION_GUIDE.md", "QUICK_REFERENCE.md"}

ANTI_CHEAT_RULES: list[tuple[str, re.Pattern[str], str]] = [
    (
        "suppress_comment",
        re.compile(r"(?i)(#\s*(type:\s*ignore|noqa|pragma:\s*no\s*cover)|//\s*@(ts-ignore|ts-nocheck|ts-expect-error)|eslint-disable|nosemgrep)"),
        "Added lint/type/coverage suppression comment instead of fixing root cause",
    ),
    (
        "skip_or_xfail_test",
        re.compile(r"(?i)(@pytest\.mark\.(skip|xfail)|pytest\.skip\(|\b(it|test|describe)\.skip\(|\bxit\(|\bxdescribe\()"),
        "Skipped or xfailed test to manufacture green build",
    ),
    (
        "empty_exception_swallow",
        re.compile(r"(except\b[^\n]*:\s*\n\s*pass\b|catch\s*\([^)]*\)\s*\{\s*\})"),
        "Empty exception handler swallowing errors silently",
    ),
    (
        "threshold_relaxation",
        re.compile(r"(?i)(coverageThreshold|min_coverage|fail_under|max-warnings).{0,20}\b0\b"),
        "Suspicious quality/coverage threshold lowered to zero",
    ),
]


def _extract_frontmatter(text: str) -> tuple[str | None, str]:
    m = re.match(r"^---\s*\r?\n(.*?)\r?\n---\s*\r?\n?(.*)$", text, re.S)
    if not m:
        return None, text
    return m.group(1), m.group(2)


def _check_skill_dir(skill_dir: Path, source: str) -> dict[str, Any]:
    skill_md = skill_dir / "SKILL.md"
    issues: list[str] = []
    warnings: list[str] = []

    if not skill_md.exists():
        return {"source": source, "name": skill_dir.name, "issues": ["Missing SKILL.md"], "warnings": []}

    raw = skill_md.read_text(encoding="utf-8", errors="replace")
    fm, body = _extract_frontmatter(raw)
    fm_chars = len(fm) if fm is not None else 0
    body_lines = len(body.splitlines())
    total_lines = len(raw.splitlines())

    if fm is None:
        issues.append("Missing or malformed YAML frontmatter")
    else:
        if not re.search(r"(?m)^name\s*:\s*\S+", fm):
            issues.append("Frontmatter missing 'name'")
        if not re.search(r"(?m)^description\s*:", fm):
            issues.append("Frontmatter missing 'description'")
        if fm_chars > 520:
            warnings.append(f"Heavy frontmatter ({fm_chars} chars > 520)")

    if total_lines > 500:
        warnings.append(f"SKILL.md exceeds 500 lines ({total_lines} lines; move examples to references/)")

    # Check Default-agent guardrail (only flag markdown agent definitions; treat Codex openai.yaml metadata as info)
    agents_dir = skill_dir / "agents"
    if agents_dir.exists():
        md_agents = list(agents_dir.glob("*.md"))
        if md_agents:
            issues.append("Forbidden 'agents/*.md' definition inside skill (violates Default-agent guardrail)")
        else:
            warnings.append("Residual metadata folder 'agents/' (no *.md agent definitions)")

    # Check redundant human docs inside skill folder (openai/skills rule)
    for doc_name in FORBIDDEN_SKILL_DOCS:
        if (skill_dir / doc_name).exists():
            warnings.append(f"Redundant human doc '{doc_name}' in skill folder")

    # Verify relative markdown links in SKILL.md
    for m in re.finditer(r"\[[^\]]+\]\(([^)]+)\)", body):
        target = m.group(1).strip().split("#")[0]
        if not target or target.startswith(("http://", "https://", "mailto:", "file://", "customization://")):
            continue
        if target.startswith("<") or "{" in target:
            continue
        resolved = (skill_dir / target).resolve()
        if not resolved.exists():
            # Some upstream skills reference sibling files that are optional
            warnings.append(f"Unresolved relative link: {target}")

    return {
        "source": source,
        "name": skill_dir.name,
        "fm_chars": fm_chars,
        "total_lines": total_lines,
        "total_chars": len(raw),
        "issues": issues,
        "warnings": warnings,
    }


def cmd_audit_skills(gemini_root: Path, as_json: bool) -> int:
    cfg_path = gemini_root / "config" / "config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
    enabled_plugins = {k for k, v in cfg.get("plugins", {}).items() if v.get("enabled")}

    records: list[dict[str, Any]] = []
    global_issues: list[str] = []

    # Default-agent guardrail check on global & enabled plugins
    if (gemini_root / "config" / "agents").exists():
        global_issues.append("Forbidden global ~/.gemini/config/agents/ directory exists")

    def scan_root(root: Path, src: str) -> None:
        if not root.exists():
            return
        for d in sorted(p for p in root.iterdir() if p.is_dir()):
            records.append(_check_skill_dir(d, src))

    scan_root(gemini_root / "config" / "skills", "global")
    scan_root(gemini_root / "antigravity" / "builtin" / "skills", "builtin")
    for pname in sorted(enabled_plugins):
        pdir = gemini_root / "config" / "plugins" / pname
        if (pdir / "agents").exists():
            global_issues.append(f"Enabled plugin '{pname}' contains forbidden 'agents/' directory")
        scan_root(pdir / "skills", f"plugin:{pname}")

    gem_md = gemini_root / "GEMINI.md"
    gem_text = gem_md.read_text(encoding="utf-8", errors="replace") if gem_md.exists() else ""
    rule_chars = len(gem_text)
    for pname in sorted(enabled_plugins):
        rdir = gemini_root / "config" / "plugins" / pname / "rules"
        if rdir.exists():
            for rf in rdir.glob("*.md"):
                rule_chars += len(rf.read_text(encoding="utf-8", errors="replace"))

    fm_total = sum(r.get("fm_chars", 0) for r in records)
    issue_count = len(global_issues) + sum(len(r["issues"]) for r in records)
    warn_count = sum(len(r["warnings"]) for r in records)

    report = {
        "gemini_md_lines": len(gem_text.splitlines()),
        "gemini_md_chars": len(gem_text),
        "active_skills": len(records),
        "always_loaded_rule_chars": rule_chars,
        "always_loaded_frontmatter_chars": fm_total,
        "always_loaded_total_chars": rule_chars + fm_total,
        "global_issues": global_issues,
        "issue_count": issue_count,
        "warning_count": warn_count,
        "skills_with_issues": [r for r in records if r["issues"]],
        "skills_with_warnings": [r for r in records if r["warnings"]],
        "top_heavy_frontmatter": sorted(records, key=lambda x: -x.get("fm_chars", 0))[:8],
        "top_long_bodies": sorted(records, key=lambda x: -x.get("total_lines", 0))[:8],
    }

    if as_json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(
            f"Skills: {report['active_skills']} | GEMINI.md: {report['gemini_md_lines']}L ({report['gemini_md_chars']}c) | "
            f"Always-loaded: {report['always_loaded_total_chars']} chars (rules={rule_chars}, fm={fm_total})"
        )
        print(f"Issues: {issue_count} | Warnings: {warn_count}")
        for gi in global_issues:
            print(f"  [ERROR] {gi}")
        for r in report["skills_with_issues"]:
            print(f"  [ERROR] {r['source']}/{r['name']}: {'; '.join(r['issues'])}")
        for r in report["skills_with_warnings"]:
            print(f"  [WARN]  {r['source']}/{r['name']}: {'; '.join(r['warnings'])}")
    return 1 if issue_count > 0 else 0


def cmd_check_diff(repo: Path, base: str, as_json: bool) -> int:
    diff_proc = subprocess.run(
        ["git", "diff", base], cwd=str(repo), capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    if diff_proc.returncode != 0:
        print(f"git diff failed: {diff_proc.stderr.strip()}", file=sys.stderr)
        return 2

    findings: list[dict[str, str]] = []
    current_file = ""
    added_by_file: dict[str, list[str]] = {}
    deleted_tests: list[str] = []

    for line in diff_proc.stdout.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:]
        elif line.startswith("+") and not line.startswith("+++"):
            added_by_file.setdefault(current_file, []).append(line[1:])
        elif line.startswith("-") and not line.startswith("---"):
            if re.match(r"-\s*(def test_|it\(|test\()", line):
                deleted_tests.append(f"{current_file}: {line[1:].strip()}")

    # Also inspect untracked code files
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        cwd=str(repo), capture_output=True, text=True, encoding="utf-8", errors="replace"
    ).stdout.splitlines()
    for rel in untracked:
        p = repo / rel
        if p.suffix in {".py", ".ts", ".tsx", ".js", ".jsx", ".cs", ".cpp", ".h"} and p.exists():
            added_by_file[rel] = p.read_text(encoding="utf-8", errors="replace").splitlines()

    if deleted_tests:
        findings.append({"rule": "deleted_test", "detail": "; ".join(deleted_tests[:5])})

    for fpath, lines in added_by_file.items():
        # Skip test files only for suppress comments if explicitly testing bad inputs? No—flag production files strictly, warn on all.
        blob = "\n".join(lines)
        for rule_id, pattern, desc in ANTI_CHEAT_RULES:
            m = pattern.search(blob)
            if m:
                findings.append({
                    "rule": rule_id,
                    "file": fpath,
                    "match": m.group(0).strip()[:80],
                    "detail": desc,
                })

    result = {"repo": str(repo), "base": base, "clean": len(findings) == 0, "findings": findings}
    if as_json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        if result["clean"]:
            print(f"ANTI-CHEAT DIFF CHECK PASS ({repo})")
        else:
            print(f"ANTI-CHEAT DIFF CHECK FAILED ({len(findings)} finding(s)):")
            for f in findings:
                print(f"  - [{f['rule']}] {f.get('file', '')} {f.get('match', '')} -> {f['detail']}")
    return 0 if result["clean"] else 1


def main() -> int:
    ap = argparse.ArgumentParser(prog="skill_audit")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_audit = sub.add_parser("audit-skills")
    p_audit.add_argument("--gemini-root", type=Path, default=GEMINI_ROOT)
    p_audit.add_argument("--json", action="store_true", dest="as_json")

    p_diff = sub.add_parser("check-diff")
    p_diff.add_argument("--repo", type=Path, default=Path.cwd())
    p_diff.add_argument("--base", default="HEAD")
    p_diff.add_argument("--json", action="store_true", dest="as_json")

    args = ap.parse_args()
    if args.cmd == "audit-skills":
        return cmd_audit_skills(args.gemini_root, args.as_json)
    return cmd_check_diff(args.repo, args.base, args.as_json)


if __name__ == "__main__":
    raise SystemExit(main())
