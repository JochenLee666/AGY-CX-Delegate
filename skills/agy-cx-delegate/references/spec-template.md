# Codex Dispatch, Rework & Review Templates

Load this reference when drafting a multi-file implementation spec (Part A), an autonomous review rework sheet (Part B), a post-delivery polish brief (Part C), or calibrating a two-tier code review (Part D). Keep specs concrete and verifiable; omit sections that do not apply.

---

## Part A — Initial Engineering Spec (`start` / new feature)

```markdown
# Task: <Concise Feature / Objective>

## 0. Premise Check (Mandatory — Anti-Blind-Execution)
Before editing any file, verify every file path, table/column, symbol signature, and assumption below against the actual repository. If any premise conflicts with reality or reveals a broken constraint, **STOP immediately and report the exact contradiction**—never implement against a wrong premise.

## 1. Context & Verified Reuse
- Target workspace: `<abs_path>`
- Reference implementation (if any): `<sibling_path_or_files>` — borrow `<specific_patterns>`, adapt to this repo's conventions.
- Verified existing assets: `<existing tables, services, routes, helpers, or installed libs confirmed in Stage 1>`.

## 2. Business & Permission Rules (Hard Requirements)
- Roles / access control: `<exact role checks, forbidden status codes, scope isolation>`.
- Explicit non-goals: `<what NOT to build in this iteration>`.

## 3. Security Redlines & Don't-Touch Guardrails
- Security / sanitization: `<forbidden raw fields, secrets, PII, stack traces; strict response field whitelist>`.
- Do NOT modify: `<protected docs, unrelated modules, config files>`.
- Do NOT touch live/prod resources: `<prod containers, prod DBs, global user configs>`.

## 4. Implementation Specification
- Data / migrations: `<migration file/version, indexes, reversible downgrade()>`.
- Backend / core logic: `<exact module paths, functions, batch lookup to avoid N+1, idempotency / deduplication rules>`.
- Sibling consistency: `<all related code, config, tests, docs, and copy that share this contract>`.
- Edge cases: `<empty states, deleted entities, partial failures, encoding/path rules>`.

## 5. Isolated Verification & Deliverables
- Run tests against isolated fixtures/DB only (e.g., `<compose.test.yaml / temp dir>`), and clean up (`down -v` / remove temp artifacts) when done.
- Required checks: `<exact test / typecheck / build commands>`.
- Final reply must report: verified premises (or contradictions), modified/created file paths, exact test pass counts, and cleanup confirmation.
```

---

## Part B — Autonomous Code-Review Rework Sheet (`resume`)

Use when Stage 3 review finds concrete P0 defects (either your own diff audit or `codex_worker.py review`):

```markdown
Overall implementation is solid (<1-line summary of verified good parts so they stay intact>). Independent review found <N> P0 items to fix before sign-off:

1. `<relative/path/to/file.py>` (`<symbol_or_section>`):
   - Defect & trigger: `<exact condition observed in diff and how it fails>`.
   - Required fix: `<exact target behavior>`.
   - Mechanical guardrail: `<type constraint, structural fix, or regression guard test with clear failure message so this class of bug cannot recur>`.

2. Sibling sweep:
   - Check all sibling paths/endpoints/configs sharing the same pattern and fix any matching gaps in the same pass.

Re-run affected test suites against the isolated test environment, clean up temporary test containers/files, and report updated pass counts.
```

---

## Part C — Incremental User Polish Brief (`resume`)

Use when the user gives a short tweak or screenshot after trying the delivered result:

```markdown
User follow-up tweak on `<feature>`:
- Requested change: `<plain-language user request translated into exact behavior>`.
- Guardrails to preserve: `<existing security/sanitization/permission checks that must remain intact>`.
- Sibling & coupled adjustments: `<search/filter behavior, column width/layout, copy consistency, and any sibling spots>`.
- Mechanical guardrail: `<regression test locking in this user correction so it never regresses>`.
- Run full relevant suite in isolated test environment and clean up.
```

---

## Part D — Two-Tier Code Review Policy (`codex_worker.py review`)

- **Model & Risk Depth**: All code reviews default to **`gpt-6.3-astra`** with **`medium`** effort (both `--risk normal` and `--risk high` default to `medium`; use `--risk high` to emphasize checks for **auth/permissions, security/sanitization, money/core metrics, data migrations/deletions, or external messaging**). If Codex hits a usage/quota limit, fall back to an isolated read-only blind review on **`Gemini 4 Neon` (`XHigh`)** (never downgrade fallback review to `flash`).
- **P0 Blockers (block delivery)**: Concrete bug with an explicit trigger path that causes wrong core results/money, data loss/corruption, auth bypass/data leak, unintended external send, or build/runtime crash.
- **P1 Suggestions (record only, never block)**: Extreme multi-coincidence edge cases, style preferences, or optional refactors.
- **2-Round Circuit Breaker**: Cap review-rework loops at **2 rounds**. If round 2 still has unresolved P0 disagreements, stop looping and present the concise trade-off to the user to decide.
