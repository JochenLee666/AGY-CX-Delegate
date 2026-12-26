---
name: autonomous-loop
description: >-
  Multi-file/cross-module engineering loop: quantified goal, slim vertical plan with interfaces, sliced build+test, bounded self-correction, de-biased review, and anti-cheat verification. Skip for simple 1-3 file edits, creative writing, or single-page HTML/UI design.
---

# Autonomous Loop（多步工程自主闭环）

面向**跨模块、多文件或长程软件工程任务**的单入口闭环。加载本技能后，无需再串联读取零散的 TDD/调试/规划/审查大文档，以最小上下文开销走完 5 阶段交付。

> **分流门控（保留原生创作力与速度）**：单文件小改、简单 Bug 修复、纯问答、中文写作、单页 HTML/PPT 视觉创作与多模态任务**不走本闭环**，直接读源码执行或走对应创意/UI 技能。

## 1. 量化定标（Outcome + Check）

开工前用 3–4 行锁定可观测目标（需求明确时直接推进，不反复反问）：
- **产物与契约**：改/建哪些文件，对外 CLI/API/数据格式与异常行为是什么。
- **验收命令**：仓库真实的测试、构建与端到端运行命令（优先复核 `README`/配置文件）。
- **边界约束**：明确不可触碰文件、安全/路径红线与只改当次范围（防范围漂移）。

## 2. 切片活计划（Plan + Interfaces）

- 2–4 个文件的中等任务：在工作清单里列出垂直切片顺序与跨模块签名（`consumes` / `produces`）即可开工。
- ≥5 个文件或预计跨会话的长程任务：按 [`./references/exec-plan-template.md`](./references/exec-plan-template.md) 在项目草稿夹写精简活计划（固定含 `## Global Constraints`、`Interfaces`、时间戳 `Progress`、`Surprises`、`Decisions`）。

## 3. 分片快速实现与分层测试（Build + Test）

- **分片落盘，避免思考死锁**：先读目标文件，**第一轮先落盘核心实现（1–2 个文件，新建/大改优先 `write_file`，不在单次 `apply_edits` 里塞 >3,500 tokens 多文件组合）**，下一轮再补测试并立即实跑验证；禁止把所有边角逻辑在单步脑内穷举到超时。
- **入口一次校验**：遵循简洁原则，在系统/函数入口严格校验一次非法输入与状态转换，不重复判空、不写空 `except`/`catch`、不留死代码。
- **分层门禁顺序**：`fast`（<5s 定向单测/语法检查）→ `task`（全量测试套件 + 端到端真实 CLI/产物运行）→ `full`（构建/打包，按任务需要）。

## 4. 范围收敛纠错与熔断（Self-Correct）

- 任一测试或命令失败时：**读全报错并一次修全相关问题后再重跑**，拒绝盲猜单行试错。
- **熔断上限**：同一失败路径最多修 **3 轮**；两种实质不同方案均无进展时立即停机汇报阻塞、已试方案与最小待确认项。
- 修复后只重跑受影响测试与增量复核（`FIX_BASE..HEAD`），无新改动不重复跑已通过套件。

## 5. 去偏盲审与防作弊验收（Verify + Ship）

按 [`./references/anti-cheat-and-review.md`](./references/anti-cheat-and-review.md) 收口：
1. **防降标作弊 Diff 自查（必做）**：核对 `git diff` 与新增文件，确认零新增抑制注释（`# type: ignore`、`# noqa`、`@ts-ignore`、`eslint-disable`）、零删除/跳过既有测试、零空异常吞错、零临时产物污染仓库根（可运行 `python tools/skill_audit.py check-diff --repo .`）。
2. **按风险触发异构盲审**：仅在跨多模块/核心架构/合入前调用 `agy-cx-delegate review`（传参只给 `ARTIFACT + CONTRACT`，剥离自身推演与 `CLAIM` 防确认偏误；最多 2 轮返工）。小型隔离改动不拉起外部审查。
3. **新鲜实证交付**：先写最终结论与改动清单，再附最后一次改动后的真实命令与通过结果，区分已实测项与未覆盖边界。
