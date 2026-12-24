# AGY-CX-Delegate

在 Windows 上，通过 Google Antigravity 等支持 Agent Skills 的助手，把任务交给本机安装的 OpenAI Codex CLI。可以新建任务、继续已有会话，或向指定会话追加消息。

本项目由 JochenLee666 独立发布，使用 AI 辅助整理和编写文档。项目与 Google、OpenAI 无隶属或赞助关系。产品名称仅用于说明兼容性。

## 安装

在目标项目根目录执行以下命令，按 [Agent Skills 规范](https://agentskills.io/specification) 使用小写目录名。也可以下载源码，把含有 `SKILL.md` 的目录放到同一位置。

```powershell
git clone https://github.com/JochenLee666/AGY-CX-Delegate.git .agents/skills/agy-cx-delegate
cd .agents/skills/agy-cx-delegate
```

安装前请查看 [Skill 指令](SKILL.md) 和 [脚本](scripts/)。各宿主的发现路径可能不同，详见 [Antigravity 的 Skill 说明](https://antigravity.google/docs/skills/)。

## 使用前检查

需要 Python 3 和已登录的 Codex CLI。两个脚本只用 Python 标准库。在仓库根目录打开 PowerShell，检查脚本选中了哪个 CLI。

```powershell
python -B .\scripts\codex_worker.py probe
```

如果装了多个版本，可以通过 `--codex-exe` 指定可执行文件，或在当前终端设置 `CODEX_EXE` 环境变量。模型清单来自本机缓存。使用消息队列前，请确认对应 CLI 的 `queue --help` 明确列出 `--thread` 和 `--message`。有些版本只显示通用帮助，脚本仍可能报告支持队列。

## 两种用法

| 脚本 | 适用场景 | 输出 |
| --- | --- | --- |
| [codex_worker.py](scripts/codex_worker.py) | 用 `start` 新建任务，或用 `resume` 继续会话 | 运行目录中的 `events.jsonl`、`reply.md` 和终端摘要 |
| [codex_queue_watch.py](scripts/codex_queue_watch.py) | 用 `watch` 监听本地会话，或用 `send-and-watch` 发送消息并等待 | 终端输出的事件状态和回复 |

完整调用示例见 [SKILL.md](SKILL.md)。其中的异步唤醒依赖上层助手提供后台任务通知。

## 数据与权限

- 仅处理你有权访问的工作区和会话。请分别通过官方客户端登录各服务。不要在工具之间复制登录令牌、共享账号、转售额度或绕过服务限制。
- 脚本在本机执行。CLI 可把任务和相关文件内容发送给配置的模型服务，调用方也可能收到回复。涉及公司代码、个人数据或第三方资料时，先确认允许交给这些服务处理。
- 优先使用[非交互模式](https://developers.openai.com/codex/noninteractive/)的结构化输出。只读任务显式传入 `--sandbox read-only`。只在已授权写入的工作区内启用写权限。
- 可选的会话监听会读取指定会话的本地记录并返回回复。只用完整的会话 UUID，避免并行向同一会话派发任务。会话记录的[文件格式可能变化](https://developers.openai.com/codex/hooks/)。如果账户条款或组织规则不允许读取或传递这些记录，请停用监听。

## 已知限制

- 部分 CLI 版本拒绝脚本放在 `exec resume` 后的 `--approve-for-me` 或 `-s` 参数。需要这些选项时，请先确认版本和参数顺序。只读任务应保留只读权限。
- 监听脚本会返回开始监听后遇到的首个完成或中止事件。若同一会话还有其他任务，请核对返回的轮次和实际回复。
- 提示词、事件日志和回复可能包含工作区路径、代码和会话信息。请将运行目录放在仓库外，分享前检查内容。

## 许可

本仓库的脚本和文档采用 [MIT 许可证](LICENSE)，允许使用、修改、分发和商用。复制或分发本软件或其实质部分时，应保留版权声明和许可声明。

本仓库不附带 Codex CLI、Antigravity、模型或账号权益。各服务的使用另受适用条款约束，参见 [OpenAI 使用条款](https://openai.com/policies/terms-of-use/)、[OpenAI 服务协议](https://openai.com/policies/services-agreement/) 和 [Antigravity 服务条款](https://antigravity.google/terms/)。生成内容可能涉及第三方权利，发布前请单独核对。
