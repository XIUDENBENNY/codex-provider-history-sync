# Codex Provider History Sync

Windows 本地兼容与恢复工具：在 Codex 官方订阅和第三方 API provider 之间切换时，保持本地历史任务、最近列表和项目归属可见。

> 工具会在显式执行修复或供应商切换同步时修改 `%CODEX_HOME%` 元数据。所有写入操作都会先创建备份；使用前仍建议备份重要数据。

## v0.2.0 包含什么

- `provider_catalog_sync.py` 2.2.0：审计、备份和同步三处 provider 元数据，并恢复项目归属。
- `codex_history_recovery.py` 3.0.0：重建新版桌面端本地目录、最近列表和项目映射。
- `codex_provider_switch_bridge.py` 1.5.0：在 Codex++ 切换供应商时快速同步元数据。
- `provider_catalog_sync_control.ps1`：统一安装后控制入口。

同步涉及：

1. `rollout-*.jsonl` 第一行的 `session_meta.model_provider`
2. `state_5.sqlite` 中的 `threads.model_provider`
3. `sqlite/codex-dev.db` 中的本地任务目录
4. `.codex-global-state.json` 中的项目和任务归属

用户消息、助手回复、API Key 和登录凭据不会写入仓库，也不会被恢复工具主动修改。

## 要求

- Windows 10/11
- Python 3.11 或更高版本
- Codex 默认目录 `%USERPROFILE%\.codex`，或已设置 `CODEX_HOME`

脚本仅使用 Python 标准库。

## 安装

下载并解压 Release，在 PowerShell 中运行：

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

默认安装后启用“安全延迟同步”：只有相关应用完全关闭后才写入。仅安装、不启用启动项：

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -NoStartup
```

## 常用命令

```powershell
$Control = "$HOME\.codex\tools\provider_catalog_sync_control.ps1"

# 只读检查
& $Control -Action Audit
& $Control -Action ProviderPlan
& $Control -Action HistoryPlan

# 显式修复；先关闭 Codex/ChatGPT
& $Control -Action ProviderSync
& $Control -Action HistoryRecover

# 快速供应商切换助手
& $Control -Action SwitchSyncStatus
& $Control -Action SwitchSyncEnable
& $Control -Action SwitchSyncDisable

# 完整自检
& $Control -Action SelfTest
```

### 更新恢复是可选功能

`SwitchSyncEnable` 默认只负责 provider 元数据同步，不参与官方 AppX 更新后的重启，避免与官方更新器竞争。

只有确实遇到“更新完成后应用无法自行恢复”时，才显式启用：

```powershell
& $Control -Action SwitchSyncEnable -EnableUpdateRecovery
```

该模式会在检测到 Codex 包版本变化后尝试关闭残留进程并通过 Codex++ 重新启动，启用前请理解其影响。

## 备份和日志

```text
%CODEX_HOME%\backups_state\history-recovery
%CODEX_HOME%\backups_state\provider-sync
%CODEX_HOME%\log\provider_switch_bridge.log
%CODEX_HOME%\log\provider_sync_safe.log
```

SQLite 使用一致性快照。JSONL 仅备份首行元数据、文件大小和修改时间，不复制完整聊天正文。

## 卸载

```powershell
& $Control -Action Uninstall
```

同时删除工具生成的恢复备份：

```powershell
& $Control -Action Uninstall -RemoveGeneratedData
```

卸载不会删除 Codex 会话正文。

## 风险说明

- provider 同步解决的是历史列表可见性，不保证跨供应商会话可继续解密或压缩。
- `HistoryRecover` 和写入型同步应在 Codex/ChatGPT 完全关闭时执行。
- Codex 数据格式未来可能变化；遇到异常先执行 `SwitchSyncDisable` 和 `Disable`。
- 不要连续快速切换多个供应商，先选定最终供应商再重启。

## License

[MIT](LICENSE)
