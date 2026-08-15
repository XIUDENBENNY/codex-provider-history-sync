# Changelog

## 0.2.0 - 2026-08-15

- Upgrade provider catalog synchronization to 2.2.0 with fast first-line metadata updates and expanded project repair.
- Add the 3.0.0 history recovery tool for desktop catalog, recent-task, and project reconstruction.
- Add the 1.5.0 Codex++ provider-switch bridge with `assist`, `builtin`, `bridge`, and `off` modes.
- Make post-AppX-update recovery opt-in so the bridge does not compete with the official updater by default.
- Expand installation, control, uninstall, documentation, and Windows CI coverage for all three Python tools.

## 0.1.1-beta.1 - 2026-07-17

- Add an in-memory rollout metadata cache to avoid reopening unchanged `rollout-*.jsonl` files on every periodic verification.
- Keep the original one-second provider watch and 15-second repair cadence so Codex++ reindex repairs continue to work.
- Add `Once` to the PowerShell control script for manual one-shot synchronization.
- Refresh README documentation for the cache behavior and manual sync command.

## 0.1.0 - 2026-07-11

- Initial public release.
- Synchronize rollout, legacy SQLite, and local thread catalog provider metadata.
- Back up SQLite databases and original rollout metadata before changes.
- Watch provider changes and periodically repair reindexed catalog rows.
- Add Windows startup, status, disable, and uninstall controls.
- Add temporary-database self-tests and Windows CI coverage.
