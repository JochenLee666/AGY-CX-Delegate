---
name: perf-experiment
description: >-
  7-point benchmark verification audit and frozen-harness hillclimb optimization loop (single hypothesis, A/B median+range, keep-or-revert). Trigger: 性能优化 / 基准测试 / 压测对比 / 指标爬山.
---

# Perf Experiment（性能验真与指标爬山）

用于两类性能工作：**模式 A（基准验真）**对任意性能数字、回归结论或技术选型做 7 问实证审查；**模式 B（指标爬山）**在冻结评测 harness 后做多轮单假设迭代优化。

- 任何时候汇报性能数字、对比方案或评估单次优化，执行本文件 **模式 A**。
- 当需要对单一可量化指标进行多轮持续优化直到达标，先按模式 A 验真基线与评测脚本，再读取 [`./references/hillclimb-loop.md`](./references/hillclimb-loop.md) 进入 **模式 B**。

## 开跑前准备（模式 A 必做）

1. **先写待验证声明**：用最终要交付的口径写下一句话（如“6 万行导出 p50 提速 30%”），后续 7 问专门检验这句话。
2. **精读评测脚本**：确认脚本计时边界、统计口径与忽略项；执行前按需激活项目开发环境。
3. **检查本机负载**：Windows 下查看逻辑核数与当前 CPU/内存占用（`[Environment]::ProcessorCount; Get-CimInstance Win32_Processor | Select-Object LoadPercentage; Get-Process | Sort-Object CPU -Descending | Select-Object -First 8 Name, CPU, WorkingSet64`）；Linux/WSL 下用 `uptime` 与 `nproc`。若机器存在无法停掉的后台噪声，采用 A/B 交替轮次运行并在报告中如实注明。

> **快速估算例外**：仅当用户明确要求快速摸底（ballpark）时可跑单轮，但仍须核查第 4、7 项并明确标注“仅单轮估算”。**技术选型、方案对比与正式回归判断一律不走单轮例外。**

## 基准验真 7 问（逐项以实跑证据作答）

1. **为什么不能再快一倍（真实瓶颈 `limiter`）**：单独跑一次 profiling（不计入正式成绩，防探针拖慢），定位真实瓶颈到源码行（Python `cProfile`/`py-spy`、Node `node --cpu-prof`、.NET `dotnet-trace`、Linux `perf`/`strace -c`，Windows 进程 CPU/IO 监控）。同时检查压测端/造数端是否先饱和。改动无效时，必须先查明 `limiter` 再下结论。
2. **配置是否对齐生产（`tuned`）**：对比双方都必须以生产形态运行——Release 构建、生产开关与环境变量、连接池与批量提交、与线上一致的冷热缓存、相同版本与数据集。把某一方的 Debug/默认配置当瓶颈视为未调优，必须先对齐再重测；无法对齐时禁止据此选型。
3. **有没有突破物理或理论上限（`limits`）**：动手算账——对比吞吐与磁盘/网卡带宽、单次开销×QPS 与核数、以及 Amdahl 上限（删掉占 10% 耗时的模块最多提速约 11%）。超过上限的结果几乎必然测到了缓存、空转或逻辑 Bug。
4. **有没有出错（`errors`）**：统计失败数、非成功响应与异常，并抽验输出正确性（非仅非空）。报错返回往往极快，超时重试极慢。脚本未统计错误时先补齐错误计数。
5. **能否稳定复现（`repeatability`）**：双方**交替运行至少 5 轮**（A, B, A, B…）抵消预热、懒加载与漂移，汇报**中位数与区间（range）**。差值落在波动区间内即判无显著差异；接近时补充秩和检验或统计置信度。
6. **端到端占比大不大（`relevance`）**：任何微基准旁都必须给出真实数据规模与并发下的端到端耗时占比。仅占请求总耗时 1% 的函数，优化到零也最多让端到端快 1%。
7. **活到底干了没有（`did it happen`）**：证实计时区间内工作确实执行完毕——请求抵达服务端、数据真正落盘、字节被完整读取且结果被消费。排查未遍历生成器、未 `await` 的异步调用、被 JIT 消除的死代码与静默超时。

## 裁决口径与交付格式

- **四选一结论先行**：`faster` / `slower` / `no measurable difference` / `inconclusive`。
- **强制 `inconclusive` 条件**：声称有差异但说不出 `limiter`、任一方未按生产配置对齐、或未能核查第 4/7 项时，必须判为 **`inconclusive`** 并点明缺口。
- **主数据表达**：带单位指标 + 轮次 + 中位数与区间 + 真实瓶颈（例：`p50 41 ms → 33 ms，双方各交替 7 轮中位数，优化后区间 32–35 ms，瓶颈位于单核 JSON 解析`）。
- **报告精简**：对外摘要或 PR 只放 1 个核心主指标；原始每轮记录、profile 证据与脚本放项目草稿夹或独立产物文件。
