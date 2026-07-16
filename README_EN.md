# Codex Provider History Sync

A temporary Windows compatibility tool that keeps all local Codex conversations visible when switching between an official subscription and third-party API providers.

The native Codex++ fix is tracked in [CodexPlusPlus PR #1438](https://github.com/BigPizzaV3/CodexPlusPlus/pull/1438).

> This tool modifies local provider metadata. Back up important Codex data before using it.

## What it synchronizes

The active `model_provider` from `config.toml` is applied to:

1. `session_meta.model_provider` on the first line of each `rollout-*.jsonl`
2. `threads.model_provider` in `state_5.sqlite`
3. `local_thread_catalog.model_provider` in `sqlite/codex-dev.db`

User messages, assistant responses, API keys, authentication state, titles, and working directories are not modified.

## 0.1.1-beta.1 behavior

This beta keeps the original repair cadence:

- Read `config.toml` every second to detect provider switches.
- Synchronize immediately when the provider changes.
- Verify every 15 seconds to repair metadata rewritten by Codex or Codex++ reindexing.

The new optimization is a rollout metadata cache:

- The first scan reads the first line of each `rollout-*.jsonl` file and caches file size, modification time, and provider metadata.
- Later scans reuse the cache when file size and modification time have not changed.
- New or modified rollout files are still read and repaired normally.

This reduces repeated JSONL open/read/parse work without changing the original continuous repair model.

## Requirements

- Windows 10/11
- Python 3.11+
- The default `%USERPROFILE%\.codex` directory, or a configured `CODEX_HOME`

Only the Python standard library is used.

## Install

Download and extract a release, then run from PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

Install without enabling Windows startup:

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -NoStartup
```

## Control

```powershell
$Control = "$HOME\.codex\tools\provider_catalog_sync_control.ps1"

& $Control -Action Status
& $Control -Action Start
& $Control -Action Stop
& $Control -Action Once
& $Control -Action Disable
& $Control -Action Enable
& $Control -Action Uninstall
& $Control -Action Uninstall -RemoveGeneratedData
```

`Disable` stops the process and removes its startup shortcut while retaining the script and recovery data. Use it before testing a Codex++ release that includes native support.

## Backups and logs

```text
%CODEX_HOME%\backups_state\provider-catalog-sync
%CODEX_HOME%\logs\provider-catalog-sync.log
```

SQLite databases are backed up using consistent snapshots. For rollout files, the exact original first line and recovery metadata are stored; conversation bodies are not duplicated. The latest ten backup directories are retained.

## Manual commands

```powershell
python .\provider_catalog_sync.py --self-test
python .\provider_catalog_sync.py --status
python .\provider_catalog_sync.py --once
python .\provider_catalog_sync.py --version
```

## Limitations

- This addresses sidebar visibility, not cross-provider conversation compatibility.
- Provider-encrypted historical content may still fail to continue or compact after switching providers.
- Codex data formats can change. Run `Disable` immediately if a future Codex update causes unexpected behavior.

## License

[MIT](LICENSE)
