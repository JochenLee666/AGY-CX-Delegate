# 功能地图模板（`features/` 标准契约）

项目级 `.agents/skills/verify-<app>/features/` 目录由 1 个 `README.md` 索引文件 + 若干单功能 `.md` 文件组成。地图只记录**用户路径、稳定句柄、前置状态、字面命令与可观测证据**，不写内部实现细节。

## 1. `features/README.md` 骨架

```markdown
# <App> verification map

本目录是验证 <App> 用户可见行为的唯一真源。驱动前先读本索引，再按对应功能文件执行。

## Baseline preconditions
- 启动地址与隔离数据目录（如独立端口 + `<scratch>/verify-<run-id>`）。
- 初始种子数据清单。
- 先执行 `<doctor 命令>`，确认地址、数据目录与构建版本匹配。
- 严禁驱动非本次验收启动的实例。

## Driving conventions
- 每条配方默认从基线状态出发（另有前置说明除外）。
- 优先使用 ARIA role/name、`data-testid`、路由路径或 CLI `--json`。
- 写操作完成后通过第二只读视角确认持久化，并清理夹具数据；清理严禁删除证据目录。

## Proof and skip reporting
- 同时记录操作动作与结果态，不只截最终静态画面。
- UI 留证：ARIA/DOM 快照 + 带应用标识截图（截图审查委派 `research` `Flash` 纯文本返回）。
- CLI/API 留证：完整命令、标准输出/错误、退出码或响应体。
- 不可达路径如实记录尝试命令与缺失前置条件，严禁用另一入口冒充已验证。

## Feature entry contract
每个功能文件以 H1 标题 + 一段用户可见行为说明开头，随后固定包含 4 个 H2：`Sub-features`、`How to get to it (user POV)`、`Driving it with <harness>`、`Gotchas`。

## Features
- [<功能 A>](./<feature-a>.md) — 一句话覆盖范围。
- [<功能 B>](./<feature-b>.md) — 一句话覆盖范围。
```

## 2. 单功能文件骨架（示例：`features/create-item.md`）

```markdown
# <功能名>

一句话从用户视角说明该功能让用户完成什么、能观测到什么变化。

## Sub-features
- `<id>-open`：从各入口打开/触发该功能。
- `<id>-save`：提交并持久化核心数据。
- `<id>-cancel`：取消未完成操作且不留脏数据。

## How to get to it (user POV)
- 入口 1（如工具栏按钮 `New item`）。
- 入口 2（如快捷键或 CLI 命令 `<cli> create ...`）。

## Driving it with <harness>

Preconditions:
- `<doctor 命令>` 报告基线地址与独立临时数据目录正常。
- 基线中不存在同名测试记录。

- **步骤 1（触发）**：执行 `<精确命令或 browser 操作>` → 观测到 `<明确可见结果>`。
- **步骤 2（提交）**：执行 `<精确命令>` → 观测到 `<状态提示与新标题>`。
- **步骤 3（二次核验持久化）**：返回列表重新打开或通过只读查询确认数据真实落盘。
- **步骤 4（留证）**：保存快照/截图/输出至 `<evidence_dir>/<feature>/`。

## Gotchas
- 记录真实踩过的坑（如焦点在输入框时快捷键失效、提交会自动 trim、列表防抖需等待特定元素而非固定 sleep、夹具清理需删测试数据但保留证据目录）。
```
