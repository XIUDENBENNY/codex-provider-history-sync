# Codex Provider History Sync

Windows compatibility and recovery tools that keep local Codex history, recent tasks, and project assignments visible when switching between the official subscription and third-party API providers.

> Explicit repair and provider-sync actions modify metadata under `%CODEX_HOME%`. Every write operation creates a backup first, but you should still back up important data before use.

## What's included in v0.2.0

- `provider_catalog_sync.py` 2.2.0: audits, backs up, and synchronizes provider metadata and project assignments.
- `codex_history_recovery.py` 3.0.0: rebuilds the desktop catalog, recent-task metadata, and project mappings.
- `codex_provider_switch_bridge.py` 1.5.0: performs fast metadata synchronization around Codex++ provider switches.
- `provider_catalog_sync_control.ps1`: provides a single post-install control surface.

The tools can reconcile:

1. `session_meta.model_provider` on the first line of each `rollout-*.jsonl`
2. `threads.model_provider` in `state_5.sqlite`
3. the local thread catalog in `sqlite/codex-dev.db`
4. project and task assignments in `.codex-global-state.json`

Conversation bodies, API keys, and authentication credentials are not published and are not intentionally modified.

## Requirements

- Windows 10/11
- Python 3.11+
- The default `%USERPROFILE%\.codex` directory, or a configured `CODEX_HOME`

Only the Python standard library is required.

## Install

Download and extract a release, then run:

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

The default installation enables deferred safe synchronization, which writes only after related apps have closed. Install without a startup entry:

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -NoStartup
```

## Common commands

```powershell
$Control = "$HOME\.codex\tools\provider_catalog_sync_control.ps1"

# Read-only checks
& $Control -Action Audit
& $Control -Action ProviderPlan
& $Control -Action HistoryPlan

# Explicit repair; close Codex/ChatGPT first
& $Control -Action ProviderSync
& $Control -Action HistoryRecover

# Fast provider-switch assistant
& $Control -Action SwitchSyncStatus
& $Control -Action SwitchSyncEnable
& $Control -Action SwitchSyncDisable

# Isolated self-tests
& $Control -Action SelfTest
```

### Update recovery is opt-in

`SwitchSyncEnable` synchronizes provider metadata but does not participate in post-AppX-update restarts by default. This avoids competing with the official updater.

Enable recovery only if Codex repeatedly fails to return after a successful package update:

```powershell
& $Control -Action SwitchSyncEnable -EnableUpdateRecovery
```

This mode may terminate stale Codex processes and relaunch Codex++ after a detected package-version change.

## Backups and logs

```text
%CODEX_HOME%\backups_state\history-recovery
%CODEX_HOME%\backups_state\provider-sync
%CODEX_HOME%\log\provider_switch_bridge.log
%CODEX_HOME%\log\provider_sync_safe.log
```

SQLite databases use consistent snapshots. Rollout backups contain first-line metadata, file size, and timestamps rather than complete conversation bodies.

## Uninstall

```powershell
& $Control -Action Uninstall
& $Control -Action Uninstall -RemoveGeneratedData
```

Uninstalling does not delete Codex conversation bodies.

## Limitations

- Provider synchronization fixes history visibility; it cannot guarantee that encrypted sessions remain resumable across providers.
- Close Codex/ChatGPT before running write-enabled history recovery.
- Codex data formats may change. Disable the watchers if a future update causes unexpected behavior.

## License

[MIT](LICENSE)
