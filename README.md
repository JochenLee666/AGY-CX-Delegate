# Codex Delegate

一个适用于 Windows 的 Skill，让上层助手把任务交给本机 Codex CLI，并取回结果。可以新建任务、继续已有会话，或向正在使用的会话追加消息。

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

## 使用限制

- 部分 CLI 版本拒绝脚本放在 `exec resume` 后的 `--approve-for-me` 或 `-s` 参数。需要这些选项时，请先确认版本和参数顺序。只读任务应保留只读权限。
- 监听脚本会返回开始监听后遇到的首个完成或中止事件。若同一会话还有其他任务，请核对返回的轮次和实际回复。
- 提示词、事件日志和回复可能包含工作区路径、代码和会话信息。请将运行目录放在仓库外，分享前检查内容。
