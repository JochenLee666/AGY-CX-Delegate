---
name: create-verification-skill
description: >-
  Generate or maintain a project-local `.agents/skills/verify-<app>/` E2E verification skill and feature map (launch, doctor, drive, proof, cleanup). Trigger: 生成项目验收技能 / 维护功能地图.
---

# Create Verification Skill（项目级端到端验收技能生成与维护）

为具体仓库生成项目级验收技能 `.agents/skills/verify-<app>/` 及用户视角功能地图 `features/`，让后续任意冷启动会话都能按真实用户路径启动、自检、驱动、留证并干净清理。

- **新建验收技能**：执行下方第 1–4 步。
- **巡检/校准已有 `verify-*` 技能**：项目已存在 `.agents/skills/verify-*/` 且随功能演进发生漂移时，读取 [`./references/maintain-pass.md`](./references/maintain-pass.md) 执行维护巡检。

## 1. 先查仓库，少问用户

直接从代码库、脚本和文档摸清 5 件事，仅把仓库里观察不到的信息问用户：

- **Surface（交互面）**：用户实际接触什么——Web UI、CLI/TUI、桌面端、HTTP API 还是库？多交互面时选主交互面并注明其余面。
- **Run（启动方式）**：优先用仓库自带开发/运行命令，记录端口、环境变量、种子数据、迁移与鉴权要求（执行前按需激活项目开发环境）。
- **Drive（驱动方式）**：优先复用仓库已有 harness（Playwright/Cypress/Pytest/集成脚本/调试接口），其次选通用方案：Web/Electron 用 Antigravity 内置 `browser` 子智能体或 CDP；CLI/桌面/API 用 PowerShell 隔离进程与 `Invoke-RestMethod`/`curl.exe`。
- **Observe（可观测证据）**：截图、ARIA/DOM 快照、终端输出与退出码、接口响应体、日志、数据库或落盘文件状态。
- **Isolate（实例隔离）**：能否用独立端口与临时数据目录双开？若不能双开，必须在生成的技能中明确禁止驱动非本次拉起的共享实例，避免污染用户现场。

若项目当前本身无法构建或启动，先修复或精准上报，不在坏基线上编写假步骤。若仅缺少无关静态文件/示例配置导致无法启动，可在生成技能中明确标注为“验收临时脚手架”并在清理阶段移除。

## 2. 生成 `.agents/skills/verify-<app>/SKILL.md`

写入项目级技能文件（严禁在仓库中生成自定义 `agents/`），必须带有效 YAML frontmatter（`name: verify-<app>` 与含应用名、交互面和触发条件的 `description`），且以下 6 节全部基于第 1 步实查结果填实，不留占位符：

- **Launch**：从空数据目录到达**真正可用状态**的精确启动命令与就绪判据（如特定日志行、迁移与种子完成检查，非仅端口连通）及对应停机方式；短生命周期 CLI 为一次构建 + 每次在独立临时目录执行。
- **Doctor**：单条只读自检命令，回答“这个实例是否值得驱动”——进程存活、构建/版本匹配、端口归属本次运行、鉴权有效。异常时一律先跑 Doctor。
- **Drive**：基于本项目真实稳定句柄（ARIA role/name、`data-testid`、路由、CLI `--json`、固定提示符）的驱动配方，避开脆性像素坐标与 Tab 顺序。
- **Evidence**：指定证据存放目录（置于项目草稿/验收产物夹）与验收硬标准：走真实用户路径（非内部 setter 或测试后门）、同时记录动作与结果态、核验真实副作用（写文件/写库/发消息）；仅对生产已隔离的外部依赖使用 mock；若依赖 dry-run 模式，须实测确认其真实跳过边界。涉及 UI 截图视觉核验时，统一委派 `research`（`Model: "flash"`）只返回纯文本核验结论。
- **Cleanup**：只停止本次启动记录下来的精确 PID / 容器（严禁按进程名强杀），只清临时夹具与临时数据目录，**严禁删除证据目录**（符合回收站删除与成品保留红线）。
- **Helpers**：随技能附带的脚本必须可直接执行，并在正文给出完整调用命令与参数。

## 3. 建立功能地图 `.agents/skills/verify-<app>/features/`

参照 [`./references/feature-map-template.md`](./references/feature-map-template.md) 创建 `features/README.md` 索引，并从路由、菜单、命令或文档中挑出首批 3–5 个核心用户功能，每个功能一个独立 `.md` 文件。

- 每个功能文件严格使用 4 个二级标题：`Sub-features`、`How to get to it (user POV)`、`Driving it with <harness>`、`Gotchas`。
- 若种子数据缺少某条路径的前置条件，验收须如实报失败并将原因写入 `Gotchas`，绝不为了通过而弱化验收路径。

## 4. 交付前全链路实跑证通

未经实跑的验收技能只是草稿，不能交付。必须按刚生成的 `SKILL.md` 完整执行一遍：

1. `Launch` 启动并确认就绪；
2. `Doctor` 只读自检通过；
3. 完整驱动功能地图中的 **1 个核心功能**并按要求落盘证据；
4. 执行 `Cleanup` 清理进程与临时状态；
5. **清理后二次核验**：确认证据文件仍完好存在于约定路径，且本次拉起的进程/端口无残留。

任一步骤失败都必须先执行 Cleanup 再修复重跑。若实跑基于替代环境（如本地模拟替代真实硬件工位或远端环境），在交付中逐项列出替代环境与目标环境的差异及未覆盖步骤。
