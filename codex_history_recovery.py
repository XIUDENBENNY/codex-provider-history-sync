#!/usr/bin/env python3
"""One-shot recovery for Codex Desktop local projects and conversation catalog.

The recovery is additive: it backs up metadata databases/state, inserts missing
catalog rows, recreates still-existing legacy projects, and classifies every
active interactive local thread. It never edits or deletes rollout JSONL files.
"""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any
import uuid


VERSION = "3.0.0"
STATE_DB = Path("state_5.sqlite")
CATALOG_DB = Path("sqlite") / "codex-dev.db"
GLOBAL_STATE = Path(".codex-global-state.json")
SESSION_INDEX = Path("session_index.jsonl")
REQUIRED_CATALOG_COLUMNS = {
    "host_id",
    "thread_id",
    "display_title",
    "source_created_at",
    "source_updated_at",
    "cwd",
    "source_kind",
    "model_provider",
    "observation_sequence",
}


def codex_home(explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    configured = os.environ.get("CODEX_HOME")
    return (
        Path(configured).expanduser().resolve()
        if configured
        else (Path.home() / ".codex").resolve()
    )


def table_columns(connection: sqlite3.Connection, table: str) -> list[str]:
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if not exists:
        return []
    return [str(row[1]) for row in connection.execute(f'PRAGMA table_info("{table}")')]


def connect_readonly(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=10)
    connection.execute("PRAGMA query_only=ON")
    connection.execute("PRAGMA busy_timeout=10000")
    return connection


def desktop_windows_path(value: str | Path) -> str:
    text = str(value).strip().replace("/", "\\")
    if text.startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[8:]
    elif text.startswith("\\\\?\\"):
        text = text[4:]
    return os.path.normpath(text) if text else ""


def canonical_windows_path(value: str | Path) -> str:
    text = desktop_windows_path(value)
    if not text:
        return ""
    return os.path.normcase(os.path.abspath(text))


def path_is_within(path: str, root: str) -> bool:
    try:
        canonical_path = canonical_windows_path(path)
        canonical_root = canonical_windows_path(root)
        return bool(canonical_path and canonical_root) and os.path.commonpath(
            (canonical_path, canonical_root)
        ) == canonical_root
    except (OSError, ValueError):
        return False


def load_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"JSON root is not an object: {path}")
    return value


def atomic_write_json(path: Path, value: Any) -> None:
    handle = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        newline="\n",
        prefix=path.name + ".",
        suffix=".tmp",
        dir=path.parent,
        delete=False,
    )
    temporary = Path(handle.name)
    try:
        with handle:
            json.dump(value, handle, ensure_ascii=False, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if path.exists():
            shutil.copystat(path, temporary)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def sqlite_backup(source_path: Path, destination_path: Path) -> None:
    with closing(connect_readonly(source_path)) as source:
        with closing(sqlite3.connect(destination_path)) as destination:
            source.backup(destination)
    with closing(connect_readonly(destination_path)) as check:
        result = check.execute("PRAGMA quick_check").fetchone()
        if not result or result[0] != "ok":
            raise RuntimeError(f"Backup quick_check failed: {destination_path}")


def state_rows(root: Path) -> dict[str, dict[str, Any]]:
    database = root / STATE_DB
    if not database.exists():
        raise FileNotFoundError(database)
    wanted = [
        "id",
        "rollout_path",
        "created_at",
        "created_at_ms",
        "updated_at",
        "updated_at_ms",
        "recency_at",
        "recency_at_ms",
        "source",
        "model_provider",
        "cwd",
        "title",
        "name",
        "preview",
        "first_user_message",
        "archived",
        "git_branch",
        "thread_source",
    ]
    with closing(connect_readonly(database)) as connection:
        columns = table_columns(connection, "threads")
        selected = [name for name in wanted if name in columns]
        if "id" not in selected:
            raise RuntimeError("state_5.sqlite has no threads.id column")
        rows = connection.execute(
            "SELECT " + ",".join(f'"{name}"' for name in selected) + " FROM threads"
        ).fetchall()
    return {str(row[0]): dict(zip(selected, row)) for row in rows}


def is_sidebar_thread(row: dict[str, Any]) -> bool:
    return (
        int(row.get("archived") or 0) == 0
        and str(row.get("source") or "") == "vscode"
        and bool(str(row.get("preview") or "").strip())
    )


def find_legacy_project_source(root: Path) -> tuple[Path | None, list[str]]:
    backup_root = root / "backups_state"
    candidates: list[tuple[int, Path, list[str]]] = []
    if not backup_root.exists():
        return None, []
    for path in backup_root.rglob(GLOBAL_STATE.name):
        try:
            state = load_json(path)
            order = state.get("project-order")
            if not isinstance(order, list):
                continue
            roots = [
                value
                for value in order
                if isinstance(value, str)
                and value.strip()
                and (":\\" in value or value.startswith("\\\\"))
            ]
            if roots:
                candidates.append((path.stat().st_mtime_ns, path, roots))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            continue
    if not candidates:
        return None, []
    _, source, paths = max(candidates, key=lambda item: item[0])
    deduped: list[str] = []
    seen: set[str] = set()
    for value in paths:
        canonical = canonical_windows_path(value)
        if canonical and canonical not in seen:
            seen.add(canonical)
            deduped.append(desktop_windows_path(value))
    return source, deduped


def stable_project_id(path: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "codex-local-project:" + canonical_windows_path(path)))


def current_project_roots(state: dict[str, Any]) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    projects = state.get("local-projects")
    if not isinstance(projects, dict):
        return result
    for project_id, project in projects.items():
        if not isinstance(project, dict):
            continue
        roots = project.get("rootPaths")
        if not isinstance(roots, list):
            continue
        for value in roots:
            if isinstance(value, str) and value.strip():
                result.append(
                    {
                        "project_id": str(project_id),
                        "root_path": desktop_windows_path(value),
                        "existing": "true",
                    }
                )
    return result


def project_plan(root: Path, include_ids: bool = False) -> dict[str, Any]:
    global_path = root / GLOBAL_STATE
    state = load_json(global_path)
    rows = state_rows(root)
    projects = state.get("local-projects") if isinstance(state.get("local-projects"), dict) else {}
    assignments = (
        state.get("thread-project-assignments")
        if isinstance(state.get("thread-project-assignments"), dict)
        else {}
    )
    existing_projectless = {
        value
        for value in state.get("projectless-thread-ids", [])
        if isinstance(value, str)
    }

    source, legacy_paths = find_legacy_project_source(root)
    roots = current_project_roots(state)
    current_canonical = {canonical_windows_path(item["root_path"]) for item in roots}
    recovered_projects: list[dict[str, Any]] = []
    missing_paths: list[str] = []
    for value in legacy_paths:
        canonical = canonical_windows_path(value)
        if canonical in current_canonical:
            continue
        if Path(value).is_dir():
            item = {
                "id": stable_project_id(value),
                "name": Path(value).name,
                "root_path": desktop_windows_path(value),
                "unassigned_threads_to_attach": 0,
            }
            recovered_projects.append(item)
            roots.append(
                {
                    "project_id": item["id"],
                    "root_path": item["root_path"],
                    "existing": "false",
                }
            )
        else:
            missing_paths.append(desktop_windows_path(value))

    roots.sort(key=lambda item: len(canonical_windows_path(item["root_path"])), reverse=True)
    eligible_ids = {thread_id for thread_id, row in rows.items() if is_sidebar_thread(row)}
    already_classified = eligible_ids & (set(assignments) | existing_projectless)
    assignment_ids: dict[str, dict[str, str]] = {}
    projectless_additions: list[str] = []
    recovered_ids = {item["id"] for item in recovered_projects}
    recovered_counts = {item["id"]: 0 for item in recovered_projects}

    for thread_id in sorted(eligible_ids - already_classified):
        cwd = str(rows[thread_id].get("cwd") or "")
        match = next((item for item in roots if path_is_within(cwd, item["root_path"])), None)
        if match:
            assignment_ids[thread_id] = {
                "project_id": match["project_id"],
                "root_path": match["root_path"],
            }
            if match["project_id"] in recovered_ids:
                recovered_counts[match["project_id"]] += 1
        else:
            projectless_additions.append(thread_id)

    for item in recovered_projects:
        item["unassigned_threads_to_attach"] = recovered_counts[item["id"]]

    result: dict[str, Any] = {
        "legacy_source": str(source) if source else None,
        "legacy_paths": len(legacy_paths),
        "existing_legacy_paths": len(recovered_projects),
        "missing_legacy_paths": missing_paths,
        "eligible_active_threads": len(eligible_ids),
        "already_classified_active_threads": len(already_classified),
        "unclassified_active_threads": len(eligible_ids - already_classified),
        "projects_current": len(projects),
        "projects_to_create": len(recovered_projects),
        "project_assignments_current": len(assignments),
        "project_assignments_to_add": len(assignment_ids),
        "projectless_current": len(existing_projectless),
        "projectless_to_add": len(projectless_additions),
        "expected_unclassified_after": 0,
        "projects": recovered_projects,
        "deletes": 0,
    }
    if include_ids:
        result["assignment_ids"] = assignment_ids
        result["projectless_additions"] = projectless_additions
    return result


def catalog_host_id(connection: sqlite3.Connection) -> str:
    columns = table_columns(connection, "local_thread_catalog_hosts")
    if "host_id" not in columns:
        return "local"
    row = connection.execute(
        "SELECT host_id FROM local_thread_catalog_hosts ORDER BY host_id LIMIT 1"
    ).fetchone()
    return str(row[0]) if row and str(row[0]).strip() else "local"


def catalog_plan(root: Path, include_ids: bool = False) -> dict[str, Any]:
    rows = state_rows(root)
    database = root / CATALOG_DB
    if not database.exists():
        raise FileNotFoundError(database)
    with closing(connect_readonly(database)) as connection:
        columns = table_columns(connection, "local_thread_catalog")
        unsupported = sorted(REQUIRED_CATALOG_COLUMNS - set(columns))
        if unsupported:
            raise RuntimeError("Unsupported local_thread_catalog schema: " + ", ".join(unsupported))
        host_id = catalog_host_id(connection)
        catalog_ids = {
            str(item[0])
            for item in connection.execute(
                "SELECT thread_id FROM local_thread_catalog WHERE host_id=?", (host_id,)
            )
        }
        metadata = connection.execute(
            "SELECT catalog_revision FROM local_thread_catalog_metadata WHERE id=1"
        ).fetchone()
        sync = connection.execute(
            "SELECT watermark_updated_at,initial_build_complete,observation_sequence,last_full_reconciled_at "
            "FROM local_thread_catalog_sync_state WHERE host_id=?",
            (host_id,),
        ).fetchone()
    missing = sorted(set(rows) - catalog_ids)
    stale = sorted(catalog_ids - set(rows))
    result: dict[str, Any] = {
        "host_id": host_id,
        "state_rows": len(rows),
        "catalog_rows": len(catalog_ids),
        "missing_catalog_rows": len(missing),
        "missing_active_sidebar_rows": sum(is_sidebar_thread(rows[item]) for item in missing),
        "stale_catalog_rows_preserved": len(stale),
        "catalog_revision": int(metadata[0]) if metadata else 0,
        "sync_state": list(sync) if sync else None,
        "deletes": 0,
    }
    if include_ids:
        result["missing_ids"] = missing
        result["stale_ids"] = stale
    return result


def recovery_plan(root: Path, include_ids: bool = False) -> dict[str, Any]:
    rows = state_rows(root)
    return {
        "tool_version": VERSION,
        "mode": "dry_run" if not include_ids else "internal_apply_plan",
        "codex_home": str(root),
        "state_db": {
            "rows": len(rows),
            "active": sum(int(row.get("archived") or 0) == 0 for row in rows.values()),
            "archived": sum(int(row.get("archived") or 0) == 1 for row in rows.values()),
            "quick_check": sqlite_quick_check(root / STATE_DB),
        },
        "catalog": catalog_plan(root, include_ids),
        "projects": project_plan(root, include_ids),
        "safety": {
            "requires_apps_closed": True,
            "automatic_backup": True,
            "rollout_jsonl_modified": 0,
            "rows_deleted": 0,
            "provider_metadata_modified": 0,
        },
    }


def sqlite_quick_check(path: Path) -> str:
    with closing(connect_readonly(path)) as connection:
        row = connection.execute("PRAGMA quick_check").fetchone()
    return str(row[0]) if row else "no result"


def rollout_inventory(root: Path) -> dict[str, Any]:
    files = sorted((root / "sessions").rglob("rollout-*.jsonl")) if (root / "sessions").exists() else []
    archived = (
        sorted((root / "archived_sessions").rglob("rollout-*.jsonl"))
        if (root / "archived_sessions").exists()
        else []
    )
    all_files = files + archived
    return {
        "active_files": len(files),
        "archived_files": len(archived),
        "total_files": len(all_files),
        "total_bytes": sum(path.stat().st_size for path in all_files),
        "latest_mtime_ns": max((path.stat().st_mtime_ns for path in all_files), default=0),
    }


def create_backup(root: Path, before: dict[str, Any]) -> Path:
    base = root / "backups_state" / "history-recovery-v3"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    destination = base / stamp
    suffix = 1
    while destination.exists():
        destination = base / f"{stamp}-{suffix}"
        suffix += 1
    destination.mkdir(parents=True)
    copied: list[dict[str, Any]] = []
    for relative in (STATE_DB, CATALOG_DB):
        source = root / relative
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        sqlite_backup(source, target)
        copied.append(
            {
                "path": relative.as_posix(),
                "bytes": target.stat().st_size,
                "sha256": sha256_file(target),
                "quick_check": sqlite_quick_check(target),
            }
        )
    for relative in (GLOBAL_STATE, SESSION_INDEX):
        source = root / relative
        if not source.exists():
            continue
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        copied.append(
            {
                "path": relative.as_posix(),
                "bytes": target.stat().st_size,
                "sha256": sha256_file(target),
            }
        )
    manifest = {
        "tool_version": VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "codex_home": str(root),
        "copied": copied,
        "before": before,
        "rollouts": rollout_inventory(root),
        "rollout_transcripts_copied": False,
        "rollout_transcripts_modified": False,
    }
    (destination / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return destination


def seconds_value(row: dict[str, Any], ms_key: str, seconds_key: str) -> float:
    value = row.get(ms_key)
    if value is not None:
        try:
            return float(value) / 1000.0
        except (TypeError, ValueError):
            pass
    try:
        return float(row.get(seconds_key) or 0)
    except (TypeError, ValueError):
        return 0.0


def first_text(row: dict[str, Any], names: tuple[str, ...], fallback: str) -> str:
    for name in names:
        value = row.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return fallback


def apply_catalog(root: Path, plan: dict[str, Any]) -> int:
    rows = state_rows(root)
    missing = list(plan["missing_ids"])
    database = root / CATALOG_DB
    with closing(sqlite3.connect(database, timeout=30)) as connection:
        connection.execute("PRAGMA busy_timeout=30000")
        columns = set(table_columns(connection, "local_thread_catalog"))
        host_id = str(plan["host_id"])
        sequence_row = connection.execute(
            "SELECT COALESCE(MAX(observation_sequence),0) FROM local_thread_catalog"
        ).fetchone()
        sequence = int(sequence_row[0]) if sequence_row else 0
        insert_columns = [
            name
            for name in (
                "host_id",
                "thread_id",
                "display_title",
                "source_created_at",
                "source_updated_at",
                "cwd",
                "source_kind",
                "source_detail",
                "model_provider",
                "git_branch",
                "observation_sequence",
                "missing_candidate",
                "thread_source",
                "source_recency_at",
                "pending_observed_title",
            )
            if name in columns
        ]
        sql = (
            "INSERT OR IGNORE INTO local_thread_catalog ("
            + ",".join(f'"{name}"' for name in insert_columns)
            + ") VALUES ("
            + ",".join("?" for _ in insert_columns)
            + ")"
        )
        inserted = 0
        max_updated = 0.0
        connection.execute("BEGIN IMMEDIATE")
        try:
            for thread_id in missing:
                row = rows[thread_id]
                sequence += 1
                created = seconds_value(row, "created_at_ms", "created_at")
                updated = seconds_value(row, "updated_at_ms", "updated_at")
                recency = seconds_value(row, "recency_at_ms", "recency_at") or updated
                values: dict[str, Any] = {
                    "host_id": host_id,
                    "thread_id": thread_id,
                    "display_title": first_text(
                        row, ("name", "title", "preview", "first_user_message"), thread_id
                    ),
                    "source_created_at": created,
                    "source_updated_at": updated,
                    "cwd": desktop_windows_path(str(row.get("cwd") or "")),
                    "source_kind": str(row.get("source") or "cli"),
                    "source_detail": desktop_windows_path(str(row.get("rollout_path") or "")),
                    "model_provider": str(row.get("model_provider") or "openai"),
                    "git_branch": row.get("git_branch"),
                    "observation_sequence": sequence,
                    "missing_candidate": 0,
                    "thread_source": row.get("thread_source"),
                    "source_recency_at": recency,
                    "pending_observed_title": 0,
                }
                cursor = connection.execute(sql, tuple(values[name] for name in insert_columns))
                if cursor.rowcount > 0:
                    inserted += int(cursor.rowcount)
                    max_updated = max(max_updated, updated)

            if inserted:
                metadata_columns = set(table_columns(connection, "local_thread_catalog_metadata"))
                if "catalog_revision" in metadata_columns:
                    cursor = connection.execute(
                        "UPDATE local_thread_catalog_metadata "
                        "SET catalog_revision=catalog_revision+? WHERE id=1",
                        (inserted,),
                    )
                    if cursor.rowcount == 0 and "id" in metadata_columns:
                        connection.execute(
                            "INSERT INTO local_thread_catalog_metadata (id,catalog_revision) VALUES (1,?)",
                            (inserted,),
                        )
                sync_columns = set(table_columns(connection, "local_thread_catalog_sync_state"))
                if "host_id" in sync_columns:
                    now = int(time.time())
                    existing = connection.execute(
                        "SELECT 1 FROM local_thread_catalog_sync_state WHERE host_id=?", (host_id,)
                    ).fetchone()
                    if existing:
                        updates: list[str] = []
                        values: list[Any] = []
                        if "initial_build_complete" in sync_columns:
                            updates.append("initial_build_complete=1")
                        if "observation_sequence" in sync_columns:
                            updates.append(
                                "observation_sequence=MAX(COALESCE(observation_sequence,0),?)"
                            )
                            values.append(sequence)
                        if "watermark_updated_at" in sync_columns:
                            updates.append(
                                "watermark_updated_at=MAX(COALESCE(watermark_updated_at,0),?)"
                            )
                            values.append(max_updated)
                        if "last_full_reconciled_at" in sync_columns:
                            updates.append(
                                "last_full_reconciled_at=MAX(COALESCE(last_full_reconciled_at,0),?)"
                            )
                            values.append(now)
                        values.append(host_id)
                        connection.execute(
                            "UPDATE local_thread_catalog_sync_state SET "
                            + ",".join(updates)
                            + " WHERE host_id=?",
                            tuple(values),
                        )
                    else:
                        names = ["host_id"]
                        values = [host_id]
                        optional = {
                            "watermark_updated_at": max_updated,
                            "initial_build_complete": 1,
                            "observation_sequence": sequence,
                            "last_full_reconciled_at": now,
                        }
                        for name, value in optional.items():
                            if name in sync_columns:
                                names.append(name)
                                values.append(value)
                        connection.execute(
                            "INSERT INTO local_thread_catalog_sync_state ("
                            + ",".join(names)
                            + ") VALUES ("
                            + ",".join("?" for _ in names)
                            + ")",
                            tuple(values),
                        )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
    return inserted


def apply_projects(root: Path, plan: dict[str, Any]) -> dict[str, int]:
    path = root / GLOBAL_STATE
    state = load_json(path)
    projects = state.get("local-projects")
    if not isinstance(projects, dict):
        projects = {}
        state["local-projects"] = projects
    order = state.get("project-order")
    if not isinstance(order, list):
        order = []
        state["project-order"] = order
    assignments = state.get("thread-project-assignments")
    if not isinstance(assignments, dict):
        assignments = {}
        state["thread-project-assignments"] = assignments
    projectless = [
        value
        for value in state.get("projectless-thread-ids", [])
        if isinstance(value, str)
    ]
    now_ms = int(time.time() * 1000)
    created = 0
    for item in plan["projects"]:
        project_id = item["id"]
        if project_id not in projects:
            projects[project_id] = {
                "id": project_id,
                "name": item["name"],
                "rootPaths": [item["root_path"]],
                "createdAt": now_ms,
                "updatedAt": now_ms,
            }
            created += 1
        if project_id not in order:
            order.append(project_id)

    attached = 0
    for thread_id, target in plan["assignment_ids"].items():
        if thread_id in assignments:
            continue
        assignments[thread_id] = {
            "projectKind": "local",
            "projectId": target["project_id"],
            "cwd": target["root_path"],
            "pendingCoreUpdate": False,
        }
        attached += 1

    assigned_ids = set(assignments)
    merged_projectless: list[str] = []
    seen: set[str] = set()
    for thread_id in projectless + list(plan["projectless_additions"]):
        if thread_id in assigned_ids or thread_id in seen:
            continue
        seen.add(thread_id)
        merged_projectless.append(thread_id)
    state["projectless-thread-ids"] = merged_projectless
    atomic_write_json(path, state)
    return {
        "projects_created": created,
        "thread_assignments_added": attached,
        "projectless_added": len(set(plan["projectless_additions"]) - set(projectless)),
    }


def related_processes() -> list[str] | None:
    if os.name != "nt":
        return []
    command = [
        "powershell.exe",
        "-NoProfile",
        "-Command",
        "$names=@('ChatGPT','codex','codex-code-mode-host');"
        "Get-Process -ErrorAction SilentlyContinue | Where-Object {$names -contains $_.ProcessName} | "
        "Select-Object -ExpandProperty ProcessName -Unique",
    ]
    try:
        completed = subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return sorted({line.strip() for line in completed.stdout.splitlines() if line.strip()})
    except (OSError, subprocess.SubprocessError):
        return None


def require_apps_closed(skip_process_check: bool = False) -> None:
    if skip_process_check:
        return
    running = related_processes()
    if running is None:
        raise RuntimeError("Cannot verify that Codex-related apps are closed")
    if running:
        raise RuntimeError("Codex-related apps are still running: " + ", ".join(running))


def apply_recovery(root: Path, skip_process_check: bool = False) -> dict[str, Any]:
    require_apps_closed(skip_process_check)
    before = recovery_plan(root, include_ids=True)
    if before["state_db"]["quick_check"] != "ok":
        raise RuntimeError("state_5.sqlite quick_check failed; no changes were made")
    if sqlite_quick_check(root / CATALOG_DB) != "ok":
        raise RuntimeError("codex-dev.db quick_check failed; no changes were made")
    rollout_before = rollout_inventory(root)
    backup = create_backup(root, before)
    inserted = apply_catalog(root, before["catalog"])
    project_changes = apply_projects(root, before["projects"])
    after = recovery_plan(root)
    rollout_after = rollout_inventory(root)
    verified = (
        after["catalog"]["missing_catalog_rows"] == 0
        and after["projects"]["unclassified_active_threads"] == 0
        and after["projects"]["project_assignments_to_add"] == 0
        and after["projects"]["projectless_to_add"] == 0
        and rollout_before == rollout_after
        and after["state_db"]["quick_check"] == "ok"
        and sqlite_quick_check(root / CATALOG_DB) == "ok"
    )
    result = {
        "tool_version": VERSION,
        "mode": "applied",
        "verified": verified,
        "backup": str(backup),
        "catalog_rows_inserted": inserted,
        **project_changes,
        "rollout_transcripts_modified": 0,
        "rows_deleted": 0,
        "before_summary": {
            "catalog_missing": before["catalog"]["missing_catalog_rows"],
            "unclassified_active": before["projects"]["unclassified_active_threads"],
        },
        "after": after,
    }
    (backup / "recovery-result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    if not verified:
        raise RuntimeError(
            "Recovery writes completed but verification failed; restore from " + str(backup)
        )
    return result


def create_test_state(path: Path) -> None:
    with closing(sqlite3.connect(path)) as db:
        db.executescript(
            """
            CREATE TABLE threads (
              id TEXT PRIMARY KEY, rollout_path TEXT, created_at INTEGER, created_at_ms INTEGER,
              updated_at INTEGER, updated_at_ms INTEGER, recency_at INTEGER, recency_at_ms INTEGER,
              source TEXT, model_provider TEXT, cwd TEXT, title TEXT, name TEXT, preview TEXT,
              first_user_message TEXT, archived INTEGER, git_branch TEXT, thread_source TEXT
            );
            """
        )
        db.execute(
            "INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "thread-1", "C:\\fake.jsonl", 1, 1000, 2, 2000, 2, 2000,
                "vscode", "openai", "\\\\?\\D:\\demo", "Demo", None,
                "hello", "hello", 0, None, "user",
            ),
        )
        db.commit()


def create_test_catalog(path: Path) -> None:
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as db:
        db.executescript(
            """
            CREATE TABLE local_thread_catalog_hosts (host_id TEXT PRIMARY KEY, host_kind TEXT);
            INSERT INTO local_thread_catalog_hosts VALUES ('local','local');
            CREATE TABLE local_thread_catalog (
              host_id TEXT NOT NULL, thread_id TEXT NOT NULL, display_title TEXT NOT NULL,
              source_created_at REAL NOT NULL, source_updated_at REAL NOT NULL, cwd TEXT NOT NULL,
              source_kind TEXT NOT NULL, source_detail TEXT, model_provider TEXT NOT NULL,
              git_branch TEXT, observation_sequence INTEGER NOT NULL, missing_candidate INTEGER NOT NULL DEFAULT 0,
              thread_source TEXT, source_recency_at REAL NOT NULL DEFAULT 0,
              pending_observed_title INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(host_id,thread_id)
            );
            CREATE TABLE local_thread_catalog_metadata (id INTEGER PRIMARY KEY, catalog_revision INTEGER NOT NULL);
            INSERT INTO local_thread_catalog_metadata VALUES (1,0);
            CREATE TABLE local_thread_catalog_sync_state (
              host_id TEXT PRIMARY KEY, watermark_updated_at REAL, initial_build_complete INTEGER NOT NULL DEFAULT 0,
              observation_sequence INTEGER NOT NULL DEFAULT 0, last_full_reconciled_at INTEGER
            );
            INSERT INTO local_thread_catalog_sync_state VALUES ('local',NULL,0,0,NULL);
            """
        )
        db.commit()


def self_test() -> None:
    with tempfile.TemporaryDirectory(prefix="codex-history-recovery-") as temporary:
        root = Path(temporary) / ".codex"
        root.mkdir()
        project = root.parent / "demo"
        project.mkdir()
        create_test_state(root / STATE_DB)
        create_test_catalog(root / CATALOG_DB)
        (root / GLOBAL_STATE).write_text(
            json.dumps(
                {
                    "local-projects": {},
                    "project-order": [],
                    "thread-project-assignments": {},
                    "projectless-thread-ids": [],
                }
            ),
            encoding="utf-8",
        )
        legacy = root / "backups_state" / "provider-sync" / "old"
        legacy.mkdir(parents=True)
        (legacy / GLOBAL_STATE.name).write_text(
            json.dumps({"project-order": [str(project)]}), encoding="utf-8"
        )
        # Point the test thread at the real temporary project.
        with closing(sqlite3.connect(root / STATE_DB)) as db:
            db.execute("UPDATE threads SET cwd=?", (str(project),))
            db.commit()
        plan = recovery_plan(root)
        assert plan["catalog"]["missing_catalog_rows"] == 1, plan
        assert plan["projects"]["projects_to_create"] == 1, plan
        assert plan["projects"]["project_assignments_to_add"] == 1, plan
        result = apply_recovery(root, skip_process_check=True)
        assert result["verified"], result
        assert result["catalog_rows_inserted"] == 1, result
        assert result["projects_created"] == 1, result
        assert recovery_plan(root)["projects"]["unclassified_active_threads"] == 0
    print("SELF_TEST_OK")


def main() -> int:
    parser = argparse.ArgumentParser(description="Recover Codex Desktop local projects and chats")
    parser.add_argument("--home", help="Override CODEX_HOME")
    parser.add_argument("--apply", action="store_true", help="Apply the recovery; apps must be closed")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return 0
    root = codex_home(args.home)
    result = apply_recovery(root) if args.apply else recovery_plan(root)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        raise SystemExit(main())
    except Exception as error:
        print(
            json.dumps({"error": str(error), "tool_version": VERSION}, ensure_ascii=False, indent=2),
            file=sys.stderr,
        )
        raise SystemExit(1)
