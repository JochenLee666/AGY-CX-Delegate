# AGY-CX-Delegate

**v3.4 · Windows · Python 3.10+ · [MIT](LICENSE)**

在 Antigravity 里把任务交给本机的 Codex CLI，接着用同一轮对话跟进修改、审查代码和查看结果。你也可以直接在 PowerShell 中运行脚本。

例如，提交前想检查一个改动较大的仓库，可以先在本地预览哪些文件会送审，确认范围后再让 Codex 分批阅读。修复问题后，第二轮会逐文件对照两轮的审查内容，重点复查改动过的文件和上次没通过的部分。

[快速安装](#快速安装) · [第一次审查](#第一次审查) · [继续上一轮](#继续上一轮) · [命令速查](#命令速查) · [数据与权限](#数据与权限)

## 快速安装

准备 Windows 10 或 11、PowerShell 5.1 或更高版本、Python 3.10+ 和 Git。脚本只使用 Python 标准库。要调用模型，还需要安装 Codex CLI 并用自己的账号登录。

在 PowerShell 中执行以下命令。也可以[下载源码 ZIP](https://github.com/JochenLee666/AGY-CX-Delegate/archive/refs/heads/main.zip)，解压后进入含有 `install.ps1` 的目录。

```powershell
git clone https://github.com/JochenLee666/AGY-CX-Delegate.git
Set-Location .\AGY-CX-Delegate
python --version
git --version
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -RunTests
```

默认只安装核心技能。如果还需要另外 4 个配套技能，在仓库根目录运行下面这条命令。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -IncludeSuite -RunTests
```

- 默认安装到 `%USERPROFILE%\.gemini\config\skills\`。可用 `-TargetRoot` 指定其他技能目录。脚本会覆盖同名文件，保留已有的 `.state` 会话记录。
- 从旧版升级时，请从仓库根目录运行安装脚本。新版的核心入口在 [skills/agy-cx-delegate/SKILL.md](skills/agy-cx-delegate/SKILL.md)。如果宿主还在加载旧副本，请检查技能目录，避免重复加载。
- 安装后在 Antigravity 中新建会话，尝试输入「用 agy-cx-delegate 预演当前仓库的审查范围，先不要调用模型。」如果只想用命令行，可以跳过安装，直接运行下方示例。

## 第一次审查

以下命令都在下载的 **AGY-CX-Delegate 仓库根目录** 中执行。把 `$repo` 改成你要审查的 Git 项目路径。

### 1. 预览范围

```powershell
$worker = '.\skills\agy-cx-delegate\scripts\codex_worker.py'
$repo = 'D:\work\my-project'
python $worker review --cwd $repo --plan-only
```

这一步只在本地收集改动并生成计划，不调用模型。查看 `planned_shards`（计划批数）、`shards`（各批文件）和 `unreviewed_files`（未完整覆盖的文件）。如果范围不对，先调整参数。

| 想检查的内容 | 参数 |
| --- | --- |
| 已暂存、未暂存及未跟踪的文本改动 | 默认范围 |
| 与指定分支或提交相比的改动 | `--base main` |
| 只看某些目录或文件 | `--pathspecs src tests` |
| 补充需求或接口说明 | `--context-file .\spec.txt` |
| 调整每批字符数及最多执行批数 | `--max-diff-chars 90000 --max-shards 6` |

默认最多收集 50 个未跟踪的文本文件，跳过识别出的二进制文件。超长单个文件可能被截断。可以用 `--max-untracked-chars` 调整未跟踪文件的读取上限。

### 2. 发起只读审查

先用 `probe` 查看实际调用的 CLI 路径、版本和缓存模型。以下第二条命令会把审查内容交给模型，消耗账户额度。

```powershell
python $worker probe
python $worker review --cwd $repo --risk normal --round 1
```

如果预览时用了 `--base`、`--pathspecs` 等参数，正式审查时也要带上。默认模型为 `gpt-6.3-astra`，可用 `--model` 指定账号可用的模型。涉及权限、付款、数据迁移等改动时，可用 `--risk high` 增加检查项。两种风险等级默认都使用 `medium` 推理强度。

### 3. 判断结果

终端输出 JSON，`out_file` 指向可直接阅读的 Markdown 报告。大批量改动默认按目录分组并依次审查，最后合并为一份报告。

| 字段 | 如何使用 |
| --- | --- |
| `review_verdict` | `PASS` 表示已审内容未发现阻塞问题，`BLOCK` 表示需要修复，`UNKNOWN` 表示未能判定。 |
| `p0_count` | 需要优先修复的阻塞问题数量。 |
| `coverage_complete` | 分批审查是否完整。若为 `false`，即使显示 `PASS` 也应补查遗漏。 |
| `prefetch.unreviewed_files` | 查看未覆盖或只读到一部分的文件。单批审查也应检查此项及 `collection_gaps`。 |
| `quota_exceeded` | 检测到额度不足。分批审查会停止后续调用，应确认剩余范围。 |
| `thread_id` | 继续审查时使用。多批任务通常返回以 `sharded-` 开头的组 ID。 |

## 继续上一轮

修复后，在同一项目中传入第一轮返回的 `thread_id`。保留第一轮的运行目录，并沿用原来的审查条件。

```powershell
$reviewId = Read-Host '粘贴第一轮返回的 thread_id'
python $worker review --cwd $repo --round 2 --thread $reviewId
```

多批审查会逐文件直接比较两轮收集到的改动文本。文件内容没变、上轮审查完整且通过的批次可以沿用旧结果。如果所有批次均符合沿用条件，脚本会重新审查全部批次。单批任务则继续原会话。

- 查看每批的 `carried_forward` 可判断是否沿用了上次结果。即使文件长度相同，只要改动文本不同，也会复查。
- 旧版任务缺少对照记录时，脚本会重新审查。使用 `--ephemeral` 的分批任务不能续审。
- 如果需求、审查重点或补充材料有变化，建议新开一轮完整审查，避免沿用旧条件下的结论。

## 命令速查

| 目的 | 命令或入口 |
| --- | --- |
| 新建只读任务 | `python $worker start --cwd $repo --sandbox read-only --prompt "说明项目如何运行测试"` |
| 继续已有任务 | `python $worker resume --cwd $repo --sandbox read-only --thread $taskId --prompt "列出需要补测的分支"` |
| 独立评估一个方案 | `python $worker second-opinion --cwd $repo --prompt-file .\request.txt` |
| 查看最近一次任务进度 | `python $worker status`，也可附加 `--run-dir` 指定运行目录 |
| 查找本项目的会话 | `python $worker threads --cwd $repo` |
| 生成给协作者的任务指令 | `python $worker worker-brief --owner reviewer` |
| 监听或追加消息到已打开的会话 | [codex_queue_watch.py](skills/agy-cx-delegate/scripts/codex_queue_watch.py) 的 `watch` 和 `send-and-watch` |

`$taskId` 来自 `start` 返回的会话 ID。向已有会话发送消息前，确认目标 CLI 的 `queue --help` 中同时列出 `--thread` 和 `--message`。部分旧版 CLI 只返回通用帮助，可能使 `probe` 误报支持。多版本共存时可用 `$env:CODEX_EXE = (Get-Command codex.exe).Source` 指定原生程序。

```powershell
$relay = '.\skills\agy-cx-delegate\scripts\codex_queue_watch.py'
$session = Read-Host '粘贴已打开的 Codex 会话 UUID'
python $relay send-and-watch --thread $session --message '请汇总刚才的检查结果' --timeout 600
```

监听依赖 Windows 文件通知和本机会话记录。脚本会尝试排除发送前已有的任务和其他排队消息。查看 `status`、`turn_id` 和实际回复，确认收到本次结果。中止或超时都不能视为成功。

## 配套技能与离线检查

| 技能 | 适用场景 |
| --- | --- |
| [agy-cx-delegate](skills/agy-cx-delegate/SKILL.md) | 分派任务、收集变更、审查代码和跟进会话。 |
| [autonomous-loop](skills/autonomous-loop/SKILL.md) | 把跨模块工作拆成能逐步验证的小任务。 |
| [blast-radius](skills/blast-radius/SKILL.md) | 追踪接口、时序或协议变化会影响哪些模块。 |
| [create-verification-skill](skills/create-verification-skill/SKILL.md) | 为项目编写可重复执行的端到端验收流程。 |
| [perf-experiment](skills/perf-experiment/SKILL.md) | 固定测试条件，对照优化前后的性能数据。 |

仓库提供 [任务规格](skills/agy-cx-delegate/references/spec-template.md)、[跨会话交接](skills/agy-cx-delegate/references/handoff-template.md) 和 [多助手协作](skills/agy-cx-delegate/references/multi-agent-orchestration.md) 模板。多助手调度和备用模型切换依赖宿主及账号能力。

```powershell
python -m unittest discover -s skills/agy-cx-delegate/tests -p "test_*.py" -v
python tools/skill_audit.py audit-skills
python tools/skill_audit.py check-diff --repo $repo --base HEAD
```

离线测试使用临时 Git 仓库和模拟 CLI。第一条检查脚本行为，第二条检查已安装技能的结构和说明长度，第三条提示删除或跳过测试、压低门槛、忽略错误等可疑改动。请结合实际代码判断提示。

## 数据与权限

- 脚本使用本机 CLI，不修改 `~/.codex/config.toml`。模型调用可能发送代码、提示词和未跟踪文件内容。审查前请确认项目和接收服务都允许这样处理数据。
- 运行目录默认在 `%TEMP%\agy-cx-delegate\` 下。报告、日志、`review_diff.patch` 和分批对照文件 `review_inputs.*.json` 都可能含有源码。请勿公开这些文件或技能目录里的 `.state\threads\`。使用 `--ephemeral` 仍会生成本地运行文件。
- 只操作已获授权的项目和会话。各服务分别登录，按任务需要授予权限。涉及写入时，先确认可修改的目录，完成后检查实际变更并运行项目测试。

## 许可

本项目按 [MIT 许可证](LICENSE) 发布，由社区独立维护，文档使用 AI 辅助编写。Google Antigravity、OpenAI Codex 及模型名称仅用于说明兼容性。仓库不包含这些服务的软件、账号或使用额度。
