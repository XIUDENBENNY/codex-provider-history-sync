# Codex Provider History Sync

Windows 本地兼容工具：在 Codex 官方订阅和第三方 API provider 之间切换时，让本地历史聊天记录继续显示。

该工具用于补足旧版 Codex++ provider sync 对新版 Codex 桌面历史目录兼容不足的问题。对应的上游原生修复正在 [CodexPlusPlus PR #1438](https://github.com/BigPizzaV3/CodexPlusPlus/pull/1438) 中推进。

> 这是会修改本地元数据的工具。使用前请阅读“修改范围”和“备份”部分。

## 原理

新版 Codex 可能同时根据三处 provider 元数据筛选历史记录：

1. `rollout-*.jsonl` 第一行的 `session_meta.model_provider`
2. `state_5.sqlite` 中的 `threads.model_provider`
3. `sqlite/codex-dev.db` 中的 `local_thread_catalog.model_provider`

本工具读取 `config.toml` 当前的 `model_provider`，把三处元数据同步为当前 provider。用户消息、助手回复、API Key、登录状态、标题和工作目录不会修改。

## 0.1.1-beta.1 变化

测试版保留原版触发机制：

- 每 1 秒读取一次 `config.toml`，检测 provider 切换。
- provider 改变时立即同步三处元数据。
- 每 15 秒兜底验证一次，修复 Codex 或 Codex++ 重新索引造成的标签回写。

新增的优化是会话文件扫描缓存：

- 第一次检查会读取每个 `rollout-*.jsonl` 第一行，并缓存文件大小、修改时间和 provider。
- 后续检查如果文件大小和修改时间没变，就复用缓存，不再打开 JSONL 文件读取第一行。
- 新增或变动的会话文件仍会重新读取和同步。

这样不会改变原版“持续修正”的工作方式，只减少重复打开历史 JSONL 文件带来的磁盘 I/O。

## 要求

- Windows 10/11
- Python 3.11 或更新版本
- Codex 使用默认 `%USERPROFILE%\.codex`，或已经设置 `CODEX_HOME`

脚本只使用 Python 标准库，不需要 `pip install`。

## 安装

下载并解压 Release，在 PowerShell 中进入解压目录后运行：

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

安装程序将：

- 复制同步器到 `%CODEX_HOME%\tools`
- 执行临时数据库自检
- 创建 Windows 登录启动快捷方式
- 使用 `pythonw.exe` 在后台启动同步器

不需要开机启动时：

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -NoStartup
```

## 状态和控制

```powershell
$Control = "$HOME\.codex\tools\provider_catalog_sync_control.ps1"

# 查看状态
& $Control -Action Status

# 立即启动，不改变开机启动设置
& $Control -Action Start

# 临时停止；下次登录 Windows 仍会启动
& $Control -Action Stop

# 手动同步一次，不常驻
& $Control -Action Once

# 停止并取消开机启动，保留脚本和恢复数据
& $Control -Action Disable

# 恢复开机启动并立即运行
& $Control -Action Enable

# 卸载主体，保留日志和恢复备份
& $Control -Action Uninstall

# 同时删除日志和恢复备份
& $Control -Action Uninstall -RemoveGeneratedData
```

使用自定义 `CODEX_HOME` 时，请在运行控制命令前设置相同的环境变量。

## 备份

默认位置：

```text
%CODEX_HOME%\backups_state\provider-catalog-sync
```

每次发生修改时：

- SQLite 使用一致性完整快照。
- JSONL 备份保存原始第一行、相对路径、文件大小和修改时间。
- 不重复复制聊天正文，因此备份体积远小于完整 `sessions` 目录。

日志位置：

```text
%CODEX_HOME%\logs\provider-catalog-sync.log
```

最多保留最近 10 次同步备份。

## 大文件处理

第一次把较短 provider 改成较长 provider 时，脚本会为 JSONL 第一行增加固定空白槽，并顺序复制文件一次。以后常见 provider 之间切换通常只需要原位更新固定长度的第一行，不会反复重写全部聊天正文。

## Codex++ 更新后的退出流程

1. 确认新版 Codex++ 已原生支持 `local_thread_catalog`。
2. 执行 `Disable`，避免两个同步器同时运行。
3. 使用 Codex++ 分别切换官方订阅和第三方 API。
4. 确认全部历史记录仍然显示。
5. 稳定使用后执行 `Uninstall`。
6. 最后再决定是否删除恢复备份。

## 手动运行和自检

```powershell
python .\provider_catalog_sync.py --self-test
python .\provider_catalog_sync.py --status
python .\provider_catalog_sync.py --once
python .\provider_catalog_sync.py --version
```

## 风险说明

- 请先完整备份重要的 `%CODEX_HOME%` 数据。
- provider 同步解决的是历史列表可见性，不保证不同供应商之间的旧会话可以无损续聊。
- 包含供应商加密内容的旧会话，切换供应商后仍可能无法继续或压缩。
- Codex 数据格式未来可能再次变化；遇到异常请先执行 `Disable`。

## License

[MIT](LICENSE)
