#!/usr/bin/env python3
"""Coordinate fast Codex++ provider switches and recover failed updates.

The default assist mode quickly relabels local provider metadata, then lets an
already-running Codex++ restart finish.  It launches Codex++ itself only when
the manager did not bring the app back.  This keeps the sidebar populated
without two restart controllers launching at the same time.
"""

from __future__ import annotations

import argparse
import csv
import importlib.util
import io
import json
import msvcrt
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any
import urllib.error
import urllib.request


VERSION = "1.5.0"
CUSTOM_PROVIDER_ALIAS = "custom"
DATA_OWNER_IMAGES = ("ChatGPT.exe", "codex.exe", "codex-code-mode-host.exe")
CODEX_PACKAGE_NAME = "OpenAI.Codex"
CODEX_PLUS_DEBUG_PORT = 9229
PACKAGE_CHECK_SECONDS = 30.0
OWNER_CHECK_SECONDS = 5.0
UPDATE_RESTART_GRACE_SECONDS = 45.0
UPDATE_ACTIVE_WINDOW_SECONDS = 120.0
PROVIDER_ACTIONS = (
    "rewrite_session_meta_first_records",
    "update_state_provider_rows",
    "update_auxiliary_provider_rows",
)
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()


def load_sync_module(root: Path) -> Any:
    path = root / "tools" / "provider_catalog_sync.py"
    spec = importlib.util.spec_from_file_location("provider_catalog_sync_bridge", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load provider sync tool: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def log(root: Path, message: str) -> None:
    path = root / "log" / "provider_switch_bridge.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size > 1024 * 1024:
        rotated = path.with_suffix(".log.1")
        if rotated.exists():
            rotated.unlink()
        os.replace(path, rotated)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    with path.open("a", encoding="utf-8") as target:
        target.write(f"{stamp} {message}\n")


def normalize_explicit_provider_alias(root: Path, selected: dict[str, Any]) -> str:
    """Normalize every explicit third-party provider to the stable custom id."""
    provider = str(selected.get("provider") or "openai")
    if not selected.get("explicit") or provider == CUSTOM_PROVIDER_ALIAS:
        return provider

    path = root / "config.toml"
    original = path.read_text(encoding="utf-8")
    provider_assignment = re.compile(
        r'(?m)^(model_provider\s*=\s*)(["\'])' + re.escape(provider) + r'\2\s*$'
    )
    source_header = re.compile(
        r'(?m)^\[model_providers\.' + re.escape(provider) + r'\]\s*$'
    )
    alias_header = re.compile(
        r'(?m)^\[model_providers\.' + re.escape(CUSTOM_PROVIDER_ALIAS) + r'\]\s*$'
    )
    if not provider_assignment.search(original) or not source_header.search(original):
        log(root, f"provider alias normalization skipped; config entries not found: {provider}")
        return provider
    if provider != CUSTOM_PROVIDER_ALIAS and alias_header.search(original):
        log(root, f"provider alias normalization skipped; custom table already exists: {provider}")
        return provider

    changed = provider_assignment.sub(
        lambda match: f'{match.group(1)}{match.group(2)}{CUSTOM_PROVIDER_ALIAS}{match.group(2)}',
        original,
        count=1,
    )
    changed, header_count = source_header.subn(
        f"[model_providers.{CUSTOM_PROVIDER_ALIAS}]", changed, count=1
    )
    if header_count != 1 or changed == original:
        raise RuntimeError(f"Provider alias normalization did not produce a safe change: {provider}")

    backup_root = root / "backups_state" / "provider-alias"
    backup_root.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = backup_root / f"config-{stamp}-{provider}.toml"
    suffix = 1
    while backup.exists():
        backup = backup_root / f"config-{stamp}-{provider}-{suffix}.toml"
        suffix += 1
    shutil.copy2(path, backup)

    handle = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="", prefix=path.name + ".",
        suffix=".tmp", dir=path.parent, delete=False
    )
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(changed)
            handle.flush()
            os.fsync(handle.fileno())
        shutil.copystat(path, temporary)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()
    log(
        root,
        f"explicit provider normalized to {CUSTOM_PROVIDER_ALIAS}: {provider}; backup={backup}",
    )
    return CUSTOM_PROVIDER_ALIAS


def acquire_lock(root: Path) -> Any | None:
    path = root / "tmp" / "provider-switch-bridge.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    if path.stat().st_size == 0:
        handle.write(b"0")
        handle.flush()
    handle.seek(0)
    try:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        return handle
    except OSError:
        handle.close()
        return None


def data_owner_processes() -> list[tuple[str, int]]:
    completed = subprocess.run(
        ["tasklist", "/FO", "CSV", "/NH"],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=CREATE_NO_WINDOW,
    )
    wanted = {name.casefold() for name in DATA_OWNER_IMAGES}
    found: list[tuple[str, int]] = []
    for row in csv.reader(io.StringIO(completed.stdout)):
        if len(row) < 2 or row[0].strip().casefold() not in wanted:
            continue
        try:
            found.append((row[0].strip(), int(row[1].strip())))
        except ValueError:
            continue
    return found


def is_elevated() -> bool:
    if os.name != "nt":
        return True
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def codex_plus_debug_ready(port: int = CODEX_PLUS_DEBUG_PORT) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2.0) as response:
            payload = json.load(response)
        return bool(payload.get("webSocketDebuggerUrl"))
    except (OSError, ValueError, urllib.error.URLError):
        return False


def wait_for_codex_plus_ready(timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if data_owner_processes() and codex_plus_debug_ready():
            return True
        time.sleep(0.25)
    return False


def codex_package_version() -> str | None:
    command = (
        f"$p=Get-AppxPackage -Name '{CODEX_PACKAGE_NAME}' -ErrorAction SilentlyContinue; "
        "if ($null -ne $p) { $p.Version.ToString() }"
    )
    try:
        completed = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15.0,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    return lines[-1] if completed.returncode == 0 and lines else None


def stop_data_owners(root: Path, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        running = data_owner_processes()
        if not running:
            return
        log(root, "stopping data owners: " + ", ".join(f"{n}:{p}" for n, p in running))
        for image in sorted({name for name, _ in running}):
            subprocess.run(
                ["taskkill", "/F", "/T", "/IM", image],
                check=False,
                capture_output=True,
                creationflags=CREATE_NO_WINDOW,
            )
        time.sleep(0.5)
    names = ", ".join(name for name, _ in data_owner_processes())
    raise RuntimeError(f"Codex data-owner processes did not stop: {names}")


def provider_change_count(plan: dict[str, Any]) -> int:
    actions = plan.get("actions") or {}
    return sum(int(actions.get(name) or 0) for name in PROVIDER_ACTIONS)


def safe_summary(plan: dict[str, Any]) -> dict[str, Any]:
    actions = plan.get("actions") or {}
    return {
        "target_provider": plan.get("target_provider"),
        "provider_changes": provider_change_count(plan),
        "session_meta": int(actions.get("rewrite_session_meta_first_records") or 0),
        "state_rows": int(actions.get("update_state_provider_rows") or 0),
        "catalog_rows": int(actions.get("update_auxiliary_provider_rows") or 0),
    }


def relaunch_codex_plus(root: Path) -> None:
    launcher = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Codex++" / "codex-plus-plus.exe"
    if not launcher.exists():
        raise RuntimeError(f"Codex++ launcher not found: {launcher}")
    if not is_elevated():
        raise PermissionError(
            "Codex++ requires administrator privileges; enable the provider switch task with RunLevel Highest"
        )
    last_error: Exception | None = None
    for attempt in range(1, 3):
        try:
            subprocess.Popen(
                [str(launcher)],
                close_fds=True,
                creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            deadline = time.monotonic() + 45.0
            while time.monotonic() < deadline:
                if data_owner_processes() and codex_plus_debug_ready():
                    log(root, f"Codex++ launcher and debug port verified on attempt {attempt}")
                    return
                time.sleep(0.5)
            last_error = RuntimeError("Codex++ data owner/debug port was not ready within 45 seconds")
        except (OSError, subprocess.SubprocessError) as error:
            last_error = error
        log(root, f"Codex++ launcher attempt {attempt} failed: {last_error}")
        if attempt < 2 and data_owner_processes():
            stop_data_owners(root)
        time.sleep(1.0)
    raise RuntimeError(f"Codex++ launcher failed after two attempts: {last_error}")


def synchronize(
    root: Path, sync: Any, target: str, launch_policy: str = "always"
) -> dict[str, Any]:
    started = time.monotonic()
    before = sync.provider_sync_plan(root, target)
    summary = safe_summary(before)
    if summary["provider_changes"] == 0:
        return {"changed": False, **summary}
    log(root, "provider mismatch confirmed: " + json.dumps(summary, ensure_ascii=False))
    stop_data_owners(root)
    time.sleep(0.2)
    result = sync.apply_provider_sync(root, target, skip_process_check=True)
    after = sync.provider_sync_plan(root, target)
    after_summary = safe_summary(after)
    if after_summary["provider_changes"] != 0:
        raise RuntimeError("Provider synchronization verification failed")
    applied = {
        "changed": True,
        "target_provider": target,
        "backup": result.get("backup"),
        "session_meta_modified": result.get("session_meta_first_records_modified"),
        "session_meta_in_place": result.get("session_meta_in_place_modified"),
        "session_meta_expanded": result.get("session_meta_expanded_header_modified"),
        "state_rows_modified": result.get("state_provider_rows_modified"),
        "catalog_rows_modified": result.get("auxiliary_provider_rows_modified"),
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }
    log(root, "provider sync completed: " + json.dumps(applied, ensure_ascii=False))
    if launch_policy == "assist" and wait_for_codex_plus_ready(3.0):
        log(root, "Codex++ manager restart detected; bridge launch skipped")
    else:
        relaunch_codex_plus(root)
    return applied


def watch(
    root: Path,
    poll_seconds: float,
    stable_seconds: float,
    provider_mode: str,
    update_recovery: bool,
) -> int:
    lock = acquire_lock(root)
    if lock is None:
        log(root, "watcher not started: another instance owns the lock")
        return 0
    sync = load_sync_module(root)
    candidate: str | None = None
    candidate_since = 0.0
    last_synced: str | None = None
    now = time.monotonic()
    package_version = codex_package_version()
    owners_running = bool(data_owner_processes())
    last_owner_seen = now if owners_running else 0.0
    next_owner_check = now + OWNER_CHECK_SECONDS
    next_package_check = now + PACKAGE_CHECK_SECONDS
    update_recovery_due = 0.0
    update_recovery_attempts = 0
    log(
        root,
        f"watcher started, version={VERSION}, elevated={is_elevated()}, "
        f"provider_mode={provider_mode}, "
        f"update_recovery={update_recovery}, "
        f"codex_package={package_version or 'unknown'}",
    )
    try:
        while True:
            try:
                selected = sync.active_provider(root)
                if selected.get("error"):
                    raise RuntimeError(str(selected["error"]))
                provider = str(selected.get("provider") or "openai")
                if provider_mode in {"assist", "bridge"}:
                    provider = normalize_explicit_provider_alias(root, selected)
                now = time.monotonic()
                if provider != candidate:
                    candidate = provider
                    candidate_since = now
                    log(root, f"provider candidate observed: {provider}")
                elif now - candidate_since >= stable_seconds and provider != last_synced:
                    if provider_mode == "bridge":
                        plan = sync.provider_sync_plan(root, provider)
                        if provider_change_count(plan):
                            synchronize(root, sync, provider)
                            time.sleep(2.0)
                    elif provider_mode == "assist":
                        plan = sync.provider_sync_plan(root, provider)
                        if provider_change_count(plan):
                            synchronize(root, sync, provider, launch_policy="assist")
                            time.sleep(0.5)
                    elif provider_mode == "builtin":
                        plan = sync.provider_sync_plan(root, provider)
                        summary = safe_summary(plan)
                        log(
                            root,
                            "provider switch delegated to Codex++ built-in Provider Sync; "
                            "watcher will not stop or relaunch Codex: "
                            + json.dumps(summary, ensure_ascii=False),
                        )
                    else:
                        log(root, f"provider change ignored by watcher: {provider}")
                    last_synced = provider

                now = time.monotonic()
                if now >= next_owner_check:
                    owners_running = bool(data_owner_processes())
                    if owners_running:
                        last_owner_seen = now
                    next_owner_check = now + OWNER_CHECK_SECONDS

                if update_recovery and now >= next_package_check:
                    observed_version = codex_package_version()
                    if observed_version and package_version and observed_version != package_version:
                        was_active = last_owner_seen > 0 and now - last_owner_seen <= UPDATE_ACTIVE_WINDOW_SECONDS
                        log(
                            root,
                            f"Codex package changed {package_version} -> {observed_version}; "
                            f"recently_active={was_active}",
                        )
                        if was_active:
                            update_recovery_due = now + UPDATE_RESTART_GRACE_SECONDS
                            update_recovery_attempts = 0
                        package_version = observed_version
                    elif observed_version and not package_version:
                        package_version = observed_version
                    next_package_check = now + PACKAGE_CHECK_SECONDS

                if update_recovery_due and now >= update_recovery_due:
                    if owners_running and codex_plus_debug_ready():
                        log(root, "post-update Codex++ readiness verified without recovery")
                        update_recovery_due = 0.0
                    elif update_recovery_attempts >= 3:
                        log(root, "post-update recovery abandoned after three failed attempts")
                        update_recovery_due = 0.0
                    else:
                        update_recovery_attempts += 1
                        log(root, f"post-update recovery attempt {update_recovery_attempts} starting")
                        if data_owner_processes():
                            stop_data_owners(root)
                        relaunch_codex_plus(root)
                        update_recovery_due = 0.0
            except Exception as error:
                log(root, f"watch iteration failed; will retry: {error}")
                if update_recovery_due:
                    update_recovery_due = time.monotonic() + 60.0
            time.sleep(poll_seconds)
    finally:
        try:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        lock.close()


def self_test() -> None:
    with tempfile.TemporaryDirectory(prefix="codex-provider-bridge-") as temp_dir:
        root = Path(temp_dir)
        config = root / "config.toml"
        config.write_text(
            'model_provider = "gragonapi"\n'
            '[model_providers.gragonapi]\n'
            'name = "gragonapi"\n'
            'base_url = "https://example.invalid/v1"\n',
            encoding="utf-8",
        )
        target = normalize_explicit_provider_alias(
            root, {"provider": "gragonapi", "explicit": True}
        )
        assert target == "custom", target
        changed = config.read_text(encoding="utf-8")
        assert 'model_provider = "custom"' in changed, changed
        assert "[model_providers.custom]" in changed, changed
        assert 'name = "gragonapi"' in changed, changed
        backups = list((root / "backups_state" / "provider-alias").glob("config-*.toml"))
        assert len(backups) == 1, backups
    print("SELF_TEST_OK")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--watch", action="store_true", help="Watch for provider changes (default).")
    parser.add_argument("--once", action="store_true", help="Print a read-only provider mismatch check.")
    parser.add_argument("--apply", action="store_true", help="With --once, apply a required sync.")
    parser.add_argument("--self-test", action="store_true", help="Run isolated alias-normalization tests.")
    parser.add_argument("--poll-seconds", type=float, default=0.25)
    parser.add_argument("--stable-seconds", type=float, default=0.5)
    parser.add_argument(
        "--update-recovery",
        action="store_true",
        help=(
            "After an AppX package update, relaunch Codex++ if the app does not "
            "recover on its own. Disabled by default to avoid competing with "
            "the official updater."
        ),
    )
    parser.add_argument(
        "--provider-mode",
        choices=("assist", "builtin", "bridge", "off"),
        default="assist",
        help=(
            "assist performs fast sync and only launches when Codex++ did not (default); "
            "builtin delegates provider sync/restart entirely to Codex++; "
            "bridge enables the older automatic close/sync/relaunch fallback; "
            "off ignores provider changes"
        ),
    )
    parser.add_argument("--version", action="version", version=VERSION)
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return 0
    root = codex_home()
    sync = load_sync_module(root)
    if args.once:
        selected = sync.active_provider(root)
        if selected.get("error"):
            raise RuntimeError(str(selected["error"]))
        target = str(selected.get("provider") or "openai")
        plan = sync.provider_sync_plan(root, target)
        summary = safe_summary(plan)
        if args.apply and summary["provider_changes"]:
            summary = synchronize(root, sync, target)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    return watch(
        root,
        max(args.poll_seconds, 0.25),
        max(args.stable_seconds, 0.5),
        args.provider_mode,
        args.update_recovery,
    )


if __name__ == "__main__":
    raise SystemExit(main())
