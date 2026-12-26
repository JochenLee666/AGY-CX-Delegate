# ExecPlan & 磁盘进度账本模板（长程多步任务按需读取）

仅当任务涉及 ≥5 个文件、跨模块架构迁移或预计跨越上下文压缩时，在项目草稿夹（不提交入库）维护单份活文档，支持压缩或切新会话后零外部上下文续跑。

```markdown
# ExecPlan: <任务名称>

## Outcome & Verification
- 可观测终态：<用户能看到或跑出的真实结果>
- 验收命令：`<fast 命令>` / `<full 命令>` / `<E2E 命令>`
- 完成门槛：<二元或定量标准>

## Global Constraints
- 不可违背的业务口径、安全边界、性能上限与禁止触碰目录。

## Vertical Slices & Interfaces
1. [ ] Slice 1: <名称>
   - Files: `<path1>`, `<path2>`
   - Interfaces: consumes `<输入签名/格式>` -> produces `<输出签名/状态>`
   - Verify: `<具体命令>`
2. [ ] Slice 2: <名称>
   ...

## Progress (append with timestamp)
- [YYYY-MM-DD HH:MM] 完成 Slice 1，pytest 8/8 通过。

## Surprises & Discoveries
- <实测暴露的意外行为 + 终端/行号证据>

## Decision Log
- [Ruling] <关键取舍与理由>
```
