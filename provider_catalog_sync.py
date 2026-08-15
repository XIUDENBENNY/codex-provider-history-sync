#!/usr/bin/env python3
"""Audit and safely recover local Codex history on Windows.

This file keeps its legacy name so an old startup shortcut cannot launch the
former provider-rewrite watcher. With no arguments it performs a read-only
audit and exits. Provider and project migration are explicit opt-in actions.
"""

from __future__ import annotations

import argparse
import base64
import csv
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import io
import json
import msvcrt
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
from typing import Any
import uuid


VERSION = "2.2.0"
PROVIDER_HEADER_RESERVE_BYTES = 128
STATE_DB = Path("state_5.sqlite")
AUX_DB = Path("sqlite") / "codex-dev.db"
GLOBAL_STATE = Path(".codex-global-state.json")
SESSION_INDEX = Path("session_index.jsonl")
SESSION_ROOTS = ("sessions", "archived_sessions")
REQUIRED_THREAD_COLUMNS = {
    "id",
    "rollout_path",
    "created_at",
    "updated_at",
    "source",
    "model_provider",
    "cwd",
    "title",
    "sandbox_policy",
    "approval_mode",
    "archived",
}


@dataclass(frozen=True)
class Rollout:
    thread_id: str
    path: Path
    archived: bool
    payload: dict[str, Any]


def codex_home(explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    configured = os.environ.get("CODEX_HOME")
    return (
        Path(configured).expanduser().resolve()
        if configured
        else (Path.home() / ".codex").resolve()
    )


def json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def connect_readonly(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(
        f"file:{path.as_posix()}?mode=ro", uri=True, timeout=10
    )
    connection.execute("PRAGMA query_only = ON")
    connection.execute("PRAGMA busy_timeout = 10000")
    return connection


def canonical_windows_path(value: str | Path) -> str:
    text = str(value)
    if text.startswith("\\\\?\\"):
        text = text[4:]
    return os.path.normcase(os.path.normpath(os.path.abspath(text)))


def relative_manifest_path(path: Path, root: Path) -> str:
    """Return a stable relative path, expanding Windows 8.3 aliases first."""
    canonical_path = Path(os.path.realpath(path))
    canonical_root = Path(os.path.realpath(root))
    return canonical_path.relative_to(canonical_root).as_posix()


def table_columns(connection: sqlite3.Connection, table: str) -> list[str]:
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if not exists:
        return []
    return [row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')]


def read_first_record(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8-sig") as source:
        line = source.readline()
    record = json.loads(line)
    if record.get("type") != "session_meta":
        raise ValueError("first record is not session_meta")
    payload = record.get("payload")
    if not isinstance(payload, dict):
        raise ValueError("session_meta payload is not an object")
    thread_id = payload.get("id") or payload.get("session_id")
    if not isinstance(thread_id, str) or not thread_id.strip():
        raise ValueError("session_meta has no thread id")
    return record


def scan_rollouts(root: Path) -> tuple[dict[str, Rollout], list[dict[str, str]], list[str]]:
    found: dict[str, Rollout] = {}
    errors: list[dict[str, str]] = []
    duplicates: list[str] = []
    for root_name in SESSION_ROOTS:
        session_root = root / root_name
        if not session_root.exists():
            continue
        for path in sorted(session_root.rglob("rollout-*.jsonl")):
            try:
                record = read_first_record(path)
                payload = record["payload"]
                thread_id = payload.get("id") or payload.get("session_id")
                if thread_id in found:
                    duplicates.append(thread_id)
                    continue
                found[thread_id] = Rollout(
                    thread_id=thread_id,
                    path=path.resolve(),
                    archived=root_name == "archived_sessions",
                    payload=payload,
                )
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
                errors.append({"path": str(path), "error": str(error)})
    return found, errors, sorted(set(duplicates))


def read_state_rows(root: Path) -> tuple[dict[str, dict[str, Any]], list[str]]:
    path = root / STATE_DB
    if not path.exists():
        return {}, []
    with closing(connect_readonly(path)) as connection:
        columns = table_columns(connection, "threads")
        wanted = [
            name
            for name in (
                "id",
                "rollout_path",
                "archived",
                "model_provider",
                "cwd",
                "preview",
                "has_user_event",
                "thread_source",
            )
            if name in columns
        ]
        if "id" not in wanted:
            return {}, columns
        rows = connection.execute(
            "SELECT " + ",".join(f'"{name}"' for name in wanted) + " FROM threads"
        ).fetchall()
    return {str(row[0]): dict(zip(wanted, row)) for row in rows}, columns


def read_session_index(root: Path) -> dict[str, Any]:
    path = root / SESSION_INDEX
    if not path.exists():
        return {"exists": False, "rows": 0, "unique_ids": 0, "duplicates": 0, "ids": set()}
    ids: list[str] = []
    errors = 0
    with path.open("r", encoding="utf-8-sig") as source:
        for line in source:
            try:
                item = json.loads(line)
                thread_id = item.get("id")
                if isinstance(thread_id, str):
                    ids.append(thread_id)
            except (json.JSONDecodeError, UnicodeDecodeError):
                errors += 1
    unique = set(ids)
    return {
        "exists": True,
        "rows": len(ids),
        "unique_ids": len(unique),
        "duplicates": len(ids) - len(unique),
        "errors": errors,
        "ids": unique,
    }


def read_sidebar_preferences(root: Path) -> dict[str, Any]:
    path = root / GLOBAL_STATE
    result: dict[str, Any] = {
        "exists": path.exists(),
        "mode": None,
        "chat_sort_mode": None,
        "chronological": False,
    }
    if not path.exists():
        return result
    try:
        state = json.loads(path.read_text(encoding="utf-8-sig"))
        atoms = state.get("electron-persisted-atom-state") or {}
        prefs = atoms.get("flat-project-sidebar-preferences-v1") or {}
        legacy_sort = atoms.get("codex-sidebar-sort-mode-v1")
        mode = prefs.get("mode")
        sort_mode = legacy_sort or prefs.get("chatSortMode")
        result.update(
            {
                "mode": mode,
                "chat_sort_mode": sort_mode,
                "chronological": mode == "list" and sort_mode == "updated_at",
            }
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        result["error"] = str(error)
    return result


def read_global_state(root: Path) -> dict[str, Any]:
    path = root / GLOBAL_STATE
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(".codex-global-state.json is not an object")
    return value


def local_project_roots(state: dict[str, Any]) -> dict[str, str]:
    roots: dict[str, str] = {}
    projects = state.get("local-projects")
    if not isinstance(projects, dict):
        return roots
    for project_id, project in projects.items():
        if not isinstance(project, dict):
            continue
        values = project.get("rootPaths")
        if not isinstance(values, list):
            continue
        for value in values:
            if isinstance(value, str) and value.strip():
                roots[canonical_windows_path(value)] = str(project_id)
    return roots


def find_legacy_project_source(root: Path) -> tuple[Path | None, list[str]]:
    backup_root = root / "backups_state"
    candidates: list[tuple[int, Path, list[str]]] = []
    if not backup_root.exists():
        return None, []
    for path in backup_root.rglob(GLOBAL_STATE.name):
        try:
            state = json.loads(path.read_text(encoding="utf-8-sig"))
            order = state.get("project-order")
            if not isinstance(order, list) or not order:
                continue
            paths = [value for value in order if isinstance(value, str) and Path(value).is_absolute()]
            if paths:
                candidates.append((path.stat().st_mtime_ns, path, paths))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
    if not candidates:
        return None, []
    _, path, paths = max(candidates, key=lambda item: item[0])
    return path, paths


def recoverable_project_paths(root: Path) -> dict[str, Any]:
    source, legacy_paths = find_legacy_project_source(root)
    try:
        current = read_global_state(root)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        current = {}
    existing_roots = local_project_roots(current)
    seen: set[str] = set()
    recoverable: list[str] = []
    missing: list[str] = []
    already_present: list[str] = []
    for value in legacy_paths:
        canonical = canonical_windows_path(value)
        if canonical in seen:
            continue
        seen.add(canonical)
        if canonical in existing_roots:
            already_present.append(value)
        elif Path(value).is_dir():
            recoverable.append(value)
        else:
            missing.append(value)
    projects = current.get("local-projects")
    assignments = current.get("thread-project-assignments")
    return {
        "current_local_projects": len(projects) if isinstance(projects, dict) else 0,
        "current_assignments": len(assignments) if isinstance(assignments, dict) else 0,
        "legacy_source": str(source) if source else None,
        "legacy_paths": len(legacy_paths),
        "recoverable_existing_paths": recoverable,
        "already_present_paths": already_present,
        "missing_paths": missing,
    }


def provider_counts(rows: dict[str, dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows.values():
        value = str(row.get("model_provider") or "<missing>")
        counts[value] = counts.get(value, 0) + 1
    return dict(sorted(counts.items()))


def active_provider(root: Path) -> dict[str, Any]:
    """Read the provider currently selected in config.toml.

    The official provider is implicit when the top-level model_provider key is
    absent. This matches Codex/Codex++'s current configuration behavior.
    """
    path = root / "config.toml"
    result: dict[str, Any] = {"provider": "openai", "explicit": False, "path": str(path)}
    if not path.exists():
        result["config_exists"] = False
        return result
    result["config_exists"] = True
    try:
        with path.open("rb") as source:
            config = tomllib.load(source)
        value = config.get("model_provider")
        if isinstance(value, str) and value.strip():
            result["provider"] = value.strip()
            result["explicit"] = True
    except (OSError, tomllib.TOMLDecodeError) as error:
        result["error"] = str(error)
    return result


def validate_provider(value: str) -> str:
    provider = value.strip()
    if not provider or not re.fullmatch(r"[A-Za-z0-9_.-]+", provider):
        raise ValueError(f"Invalid provider id: {value!r}")
    return provider


def auxiliary_catalog_details(root: Path) -> dict[str, Any]:
    path = root / AUX_DB
    result: dict[str, Any] = {
        "exists": path.exists(),
        "rows": None,
        "provider_counts": {},
        "authoritative": False,
    }
    if not path.exists():
        return result
    try:
        with closing(connect_readonly(path)) as connection:
            columns = table_columns(connection, "local_thread_catalog")
            if not columns:
                return result
            result["rows"] = int(
                connection.execute("SELECT COUNT(*) FROM local_thread_catalog").fetchone()[0]
            )
            if "model_provider" in columns:
                rows = connection.execute(
                    "SELECT model_provider, COUNT(*) FROM local_thread_catalog GROUP BY model_provider"
                ).fetchall()
                result["provider_counts"] = {
                    str(provider or "<missing>"): int(count) for provider, count in rows
                }
            result["columns"] = columns
    except sqlite3.Error as error:
        result["error"] = str(error)
    return result


def auxiliary_catalog_count(root: Path) -> int | None:
    return auxiliary_catalog_details(root).get("rows")


def audit(root: Path) -> dict[str, Any]:
    rollouts, rollout_errors, duplicates = scan_rollouts(root)
    state_rows, columns = read_state_rows(root)
    state_ids = set(state_rows)
    file_ids = set(rollouts)
    index = read_session_index(root)
    index_ids = index.pop("ids")
    active = sum(not item.archived for item in rollouts.values())
    archived = sum(item.archived for item in rollouts.values())
    selected_provider = active_provider(root)
    provider = selected_provider["provider"]
    rollout_provider_counts: dict[str, int] = {}
    session_provider_mismatch = 0
    for item in rollouts.values():
        value = str(item.payload.get("model_provider") or "<missing>")
        rollout_provider_counts[value] = rollout_provider_counts.get(value, 0) + 1
        if value != provider:
            session_provider_mismatch += 1
    state_provider_mismatch = sum(
        str(row.get("model_provider") or "<missing>") != provider for row in state_rows.values()
    )
    has_user_event_zero = sum(int(row.get("has_user_event") or 0) == 0 for row in state_rows.values())
    bad_paths = []
    archived_mismatch = []
    for thread_id in sorted(file_ids & state_ids):
        row = state_rows[thread_id]
        recorded = row.get("rollout_path")
        if not isinstance(recorded, str) or canonical_windows_path(recorded) != canonical_windows_path(rollouts[thread_id].path):
            bad_paths.append(thread_id)
        if "archived" in row and bool(row.get("archived")) != rollouts[thread_id].archived:
            archived_mismatch.append(thread_id)
    missing_columns = sorted(REQUIRED_THREAD_COLUMNS - set(columns)) if columns else []
    catalog_healthy = (
        not rollout_errors
        and not duplicates
        and not (file_ids - state_ids)
        and not (state_ids - file_ids)
        and not bad_paths
        and not archived_mismatch
        and not missing_columns
    )
    healthy = catalog_healthy and not session_provider_mismatch and not state_provider_mismatch
    return {
        "tool_version": VERSION,
        "mode": "read_only_audit",
        "codex_home": str(root),
        "healthy": healthy,
        "catalog_healthy": catalog_healthy,
        "active_provider": selected_provider,
        "sessions": {
            "total": len(rollouts),
            "active": active,
            "archived": archived,
            "parse_errors": len(rollout_errors),
            "duplicate_ids": len(duplicates),
            "provider_counts": dict(sorted(rollout_provider_counts.items())),
            "provider_mismatches_to_active": session_provider_mismatch,
        },
        "state_db": {
            "exists": (root / STATE_DB).exists(),
            "rows": len(state_rows),
            "missing_required_columns": missing_columns,
            "rollouts_missing_from_state": len(file_ids - state_ids),
            "state_rows_without_rollout": len(state_ids - file_ids),
            "wrong_rollout_paths": len(bad_paths),
            "wrong_archived_flags": len(archived_mismatch),
            "provider_counts": provider_counts(state_rows),
            "provider_mismatches_to_active": state_provider_mismatch,
            "has_user_event_zero": has_user_event_zero,
        },
        "name_index": {
            **index,
            "state_rows_not_indexed": len(state_ids - index_ids),
            "index_ids_not_in_state": len(index_ids - state_ids),
            "authoritative": False,
        },
        "auxiliary_catalog": auxiliary_catalog_details(root),
        "sidebar": read_sidebar_preferences(root),
        "projects": recoverable_project_paths(root),
        "repairable": {
            "missing_thread_ids": sorted(file_ids - state_ids),
            "orphan_state_ids": sorted(state_ids - file_ids),
            "wrong_path_ids": bad_paths,
            "wrong_archived_ids": archived_mismatch,
        },
        "errors": rollout_errors,
        "notes": [
            "ChatGPT cloud history and local Codex history are separate by design.",
            "session_index.jsonl and sqlite/codex-dev.db are advisory in this app version.",
            "Ordinary --repair never edits rollout JSONL transcripts or model_provider labels.",
            "Provider metadata changes require the explicit --provider-sync action.",
        ],
    }


def sqlite_backup(source_path: Path, destination_path: Path) -> None:
    with closing(connect_readonly(source_path)) as source:
        with closing(sqlite3.connect(destination_path)) as destination:
            source.backup(destination)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while True:
            block = source.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def create_backup(root: Path) -> Path:
    backup_root = root / "backups_state" / "history-recovery"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    destination = backup_root / stamp
    suffix = 1
    while destination.exists():
        destination = backup_root / f"{stamp}-{suffix}"
        suffix += 1
    destination.mkdir(parents=True)

    copied: list[dict[str, Any]] = []
    for relative in (STATE_DB, AUX_DB):
        source = root / relative
        if source.exists():
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            sqlite_backup(source, target)
            copied.append(
                {"path": relative.as_posix(), "bytes": target.stat().st_size, "sha256": sha256_file(target)}
            )
    for relative in (GLOBAL_STATE, SESSION_INDEX):
        source = root / relative
        if source.exists():
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            copied.append(
                {"path": relative.as_posix(), "bytes": target.stat().st_size, "sha256": sha256_file(target)}
            )

    rollouts, errors, duplicates = scan_rollouts(root)
    manifest = {
        "tool_version": VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "codex_home": str(root),
        "copied": copied,
        "rollouts": [
            {
                "id": item.thread_id,
                "path": relative_manifest_path(item.path, root),
                "bytes": item.path.stat().st_size,
                "mtime_ns": item.path.stat().st_mtime_ns,
                "archived": item.archived,
            }
            for item in sorted(rollouts.values(), key=lambda value: value.thread_id)
        ],
        "rollout_errors": errors,
        "duplicate_ids": duplicates,
        "transcripts_copied": False,
        "transcripts_modified_by_repair": False,
    }
    (destination / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return destination


def parse_timestamp(value: Any, fallback: float) -> tuple[int, int]:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            seconds = parsed.timestamp()
            return int(seconds), int(seconds * 1000)
        except ValueError:
            pass
    return int(fallback), int(fallback * 1000)


def extract_text_content(content: Any) -> str | None:
    if isinstance(content, str):
        return content.strip() or None
    if not isinstance(content, list):
        return None
    chunks: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        value = item.get("text") or item.get("input_text")
        if isinstance(value, str) and value.strip():
            chunks.append(value.strip())
    return "\n".join(chunks) or None


def inspect_rollout_content(path: Path) -> dict[str, Any]:
    first_user_message: str | None = None
    fallback_user_message: str | None = None
    context: dict[str, Any] = {}
    with path.open("r", encoding="utf-8-sig") as source:
        for line in source:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            payload = record.get("payload")
            if not isinstance(payload, dict):
                continue
            if record.get("type") == "event_msg" and payload.get("type") == "user_message":
                message = payload.get("message")
                if isinstance(message, str) and message.strip():
                    first_user_message = message.strip()
                    break
            if (
                record.get("type") == "response_item"
                and payload.get("type") == "message"
                and payload.get("role") == "user"
                and fallback_user_message is None
            ):
                fallback_user_message = extract_text_content(payload.get("content"))
            if record.get("type") == "turn_context" and not context:
                context = payload
    return {"first_user_message": first_user_message or fallback_user_message, "turn_context": context}


def read_index_names(root: Path) -> dict[str, str]:
    path = root / SESSION_INDEX
    names: dict[str, str] = {}
    if not path.exists():
        return names
    with path.open("r", encoding="utf-8-sig") as source:
        for line in source:
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            thread_id = item.get("id")
            name = item.get("thread_name")
            if isinstance(thread_id, str) and isinstance(name, str) and name.strip():
                names[thread_id] = name.strip()
    return names


def short_title(text: str | None) -> str:
    if not text:
        return "Recovered Codex chat"
    for line in text.splitlines():
        clean = " ".join(line.split()).strip()
        if clean and not clean.startswith("<environment_context"):
            return clean[:120]
    return "Recovered Codex chat"


def normalized_json(value: Any, default: dict[str, Any]) -> str:
    if isinstance(value, dict):
        return json_dump(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return json_dump(parsed)
        except json.JSONDecodeError:
            pass
    return json_dump(default)


def build_thread_row(rollout: Rollout, index_name: str | None) -> dict[str, Any]:
    stat = rollout.path.stat()
    details = inspect_rollout_content(rollout.path)
    first_message = details.get("first_user_message")
    context = details.get("turn_context") or {}
    created_at, created_at_ms = parse_timestamp(rollout.payload.get("timestamp"), stat.st_ctime)
    updated_at = int(stat.st_mtime)
    updated_at_ms = int(stat.st_mtime * 1000)
    source = rollout.payload.get("source") or "vscode"
    if not isinstance(source, str):
        source = json_dump(source)
    git = rollout.payload.get("git") if isinstance(rollout.payload.get("git"), dict) else {}
    title = index_name or short_title(first_message)
    sandbox = context.get("sandbox_policy") or context.get("file_system_sandbox_policy")
    return {
        "id": rollout.thread_id,
        "rollout_path": str(rollout.path),
        "created_at": created_at,
        "updated_at": updated_at,
        "source": source,
        "model_provider": str(rollout.payload.get("model_provider") or "openai"),
        "cwd": str(rollout.payload.get("cwd") or context.get("cwd") or ""),
        "title": title,
        "sandbox_policy": normalized_json(sandbox, {"type": "disabled"}),
        "approval_mode": str(context.get("approval_policy") or "never"),
        "tokens_used": 0,
        "has_user_event": 1 if first_message else 0,
        "archived": 1 if rollout.archived else 0,
        "archived_at": updated_at if rollout.archived else None,
        "git_sha": git.get("commit_hash") or git.get("sha"),
        "git_branch": git.get("branch"),
        "git_origin_url": git.get("repository_url") or git.get("origin_url"),
        "cli_version": str(rollout.payload.get("cli_version") or ""),
        "first_user_message": first_message or "",
        "agent_nickname": rollout.payload.get("agent_nickname"),
        "agent_role": rollout.payload.get("agent_role"),
        "memory_mode": str(rollout.payload.get("memory_mode") or "enabled"),
        "model": context.get("model"),
        "reasoning_effort": context.get("effort"),
        "agent_path": rollout.payload.get("agent_path"),
        "created_at_ms": created_at_ms,
        "updated_at_ms": updated_at_ms,
        "thread_source": rollout.payload.get("thread_source"),
        "preview": first_message or "",
        "recency_at": updated_at,
        "recency_at_ms": updated_at_ms,
        "history_mode": str(rollout.payload.get("history_mode") or "legacy"),
        "name": index_name,
        "is_pinned": 0,
        "thread_section_id": None,
    }


def codex_processes() -> list[str] | None:
    if os.name != "nt":
        return []
    try:
        completed = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        names = []
        for row in csv.reader(io.StringIO(completed.stdout)):
            if not row:
                continue
            name = row[0].strip().casefold()
            # Only these processes own the live Codex state/database handles.
            # Codex++ and its manager are launchers and may stay elevated; treating
            # them as data owners made the safe watcher wait forever.
            if name in {"chatgpt.exe", "codex.exe", "codex-code-mode-host.exe"}:
                names.append(row[0].strip())
        return sorted(set(names))
    except (OSError, subprocess.SubprocessError):
        return None


def require_apps_closed(skip_process_check: bool = False) -> None:
    if skip_process_check:
        return
    running = codex_processes()
    if running is None:
        raise RuntimeError("Cannot verify whether Codex is closed; no changes were made.")
    if running:
        raise RuntimeError(
            "Close ChatGPT/Codex before applying changes. "
            + "Running processes: "
            + ", ".join(running)
        )


def resolve_target_provider(root: Path, requested: str) -> str:
    if requested == "auto":
        selected = active_provider(root)
        if selected.get("error"):
            raise RuntimeError(f"Cannot read active provider: {selected['error']}")
        return validate_provider(str(selected["provider"]))
    return validate_provider(requested)


def provider_sync_plan(
    root: Path, requested: str = "auto", include_ids: bool = False
) -> dict[str, Any]:
    target = resolve_target_provider(root, requested)
    rollouts, errors, duplicates = scan_rollouts(root)
    rows, columns = read_state_rows(root)
    if errors or duplicates:
        raise RuntimeError("Rollout parse errors or duplicate IDs must be resolved first.")
    session_changes = [
        item.thread_id
        for item in rollouts.values()
        if str(item.payload.get("model_provider") or "") != target
    ]
    state_changes = [
        thread_id
        for thread_id, row in rows.items()
        if str(row.get("model_provider") or "") != target
    ]
    cwd_changes: list[str] = []
    user_flag_changes: list[str] = []
    for thread_id in sorted(set(rollouts) & set(rows)):
        rollout = rollouts[thread_id]
        row = rows[thread_id]
        wanted_cwd = rollout.payload.get("cwd")
        if isinstance(wanted_cwd, str) and wanted_cwd.strip():
            current_cwd = row.get("cwd")
            if not isinstance(current_cwd, str) or canonical_windows_path(current_cwd) != canonical_windows_path(wanted_cwd):
                cwd_changes.append(thread_id)
        if "has_user_event" in columns and int(row.get("has_user_event") or 0) == 0:
            if inspect_rollout_content(rollout.path).get("first_user_message"):
                user_flag_changes.append(thread_id)
    aux = auxiliary_catalog_details(root)
    aux_provider_changes = sum(
        int(count)
        for provider, count in aux.get("provider_counts", {}).items()
        if provider != target
    )
    result = {
        "tool_version": VERSION,
        "mode": "dry_run_provider_sync",
        "codex_home": str(root),
        "target_provider": target,
        "active_provider": active_provider(root),
        "actions": {
            "rewrite_session_meta_first_records": len(session_changes),
            "update_state_provider_rows": len(state_changes),
            "update_state_cwd_rows": len(cwd_changes),
            "set_verified_has_user_event_rows": len(user_flag_changes),
            "update_auxiliary_provider_rows": aux_provider_changes,
            "rewrite_message_records": 0,
            "delete_threads": 0,
            "modify_projects_or_sidebar": 0,
        },
        "requires_app_closed": True,
        "automatic_backup": True,
        "warning": (
            "Cross-provider visibility can be repaired, but a conversation containing encrypted_content "
            "from another provider/account may still fail when continued under the new provider."
        ),
    }
    if include_ids:
        result["ids"] = {
            "session_meta": sorted(session_changes),
            "state_provider": sorted(state_changes),
            "state_cwd": cwd_changes,
            "has_user_event": user_flag_changes,
        }
    return result


def write_session_meta_backup(backup: Path, changes: list[Rollout], root: Path) -> None:
    records: list[dict[str, Any]] = []
    for rollout in changes:
        with rollout.path.open("rb") as source:
            first_line = source.readline()
        stat = rollout.path.stat()
        records.append(
            {
                "id": rollout.thread_id,
                "path": relative_manifest_path(rollout.path, root),
                "first_line_base64": base64.b64encode(first_line).decode("ascii"),
                "sha256_first_line_before": hashlib.sha256(first_line).hexdigest(),
                "file_bytes_before": stat.st_size,
                "mtime_ns_before": stat.st_mtime_ns,
            }
        )
    (backup / "session-meta-backup.json").write_text(
        json.dumps(records, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def rewrite_session_provider(path: Path, target: str) -> str:
    with path.open("rb") as source:
        original_first = source.readline()
    bom = b"\xef\xbb\xbf" if original_first.startswith(b"\xef\xbb\xbf") else b""
    if original_first.endswith(b"\r\n"):
        newline = b"\r\n"
    elif original_first.endswith(b"\n"):
        newline = b"\n"
    else:
        newline = b"\n"
    original_content = original_first[: -len(newline)] if original_first.endswith(newline) else original_first
    decoded = original_content[len(bom):].decode("utf-8").rstrip()
    record = json.loads(decoded)
    payload = record.get("payload")
    if record.get("type") != "session_meta" or not isinstance(payload, dict):
        raise ValueError(f"Invalid session_meta record: {path}")
    payload["model_provider"] = target
    serialized = bom + json_dump(record).encode("utf-8")

    # JSON permits whitespace after the object.  Keeping the first record at
    # exactly the same byte length lets us update provider metadata without
    # shifting multi-gigabyte transcript bodies.
    if len(serialized) <= len(original_content):
        padded_first = serialized + (b" " * (len(original_content) - len(serialized))) + newline
        with path.open("r+b") as target_file:
            target_file.seek(0)
            target_file.write(padded_first)
            target_file.flush()
            os.fsync(target_file.fileno())
        return "in_place"

    new_first = serialized + (b" " * PROVIDER_HEADER_RESERVE_BYTES) + newline
    handle = tempfile.NamedTemporaryFile(
        mode="wb", prefix=path.name + ".", suffix=".tmp", dir=path.parent, delete=False
    )
    temporary = Path(handle.name)
    try:
        with path.open("rb") as source, handle:
            source.readline()
            handle.write(new_first)
            shutil.copyfileobj(source, handle, length=1024 * 1024)
            handle.flush()
            os.fsync(handle.fileno())
        shutil.copystat(path, temporary)
        os.replace(temporary, path)
        return "expanded_header"
    finally:
        if temporary.exists():
            temporary.unlink()


def apply_provider_sync(
    root: Path, requested: str = "auto", skip_process_check: bool = False
) -> dict[str, Any]:
    require_apps_closed(skip_process_check)
    plan = provider_sync_plan(root, requested, include_ids=True)
    target = plan["target_provider"]
    backup = create_backup(root)
    rollouts, _, _ = scan_rollouts(root)
    changed_rollouts = [rollouts[thread_id] for thread_id in plan["ids"]["session_meta"]]
    write_session_meta_backup(backup, changed_rollouts, root)

    database_path = root / STATE_DB
    if database_path.exists():
        with closing(sqlite3.connect(database_path, timeout=30)) as connection:
            connection.execute("PRAGMA busy_timeout = 30000")
            connection.execute("BEGIN IMMEDIATE")
            if plan["ids"]["state_provider"]:
                connection.executemany(
                    "UPDATE threads SET model_provider=? WHERE id=?",
                    [(target, thread_id) for thread_id in plan["ids"]["state_provider"]],
                )
            for thread_id in plan["ids"]["state_cwd"]:
                connection.execute(
                    "UPDATE threads SET cwd=? WHERE id=?",
                    (str(rollouts[thread_id].payload.get("cwd") or ""), thread_id),
                )
            if plan["ids"]["has_user_event"]:
                connection.executemany(
                    "UPDATE threads SET has_user_event=1 WHERE id=?",
                    [(thread_id,) for thread_id in plan["ids"]["has_user_event"]],
                )
            connection.commit()

    aux_path = root / AUX_DB
    aux_updated = 0
    if aux_path.exists() and plan["actions"]["update_auxiliary_provider_rows"]:
        with closing(sqlite3.connect(aux_path, timeout=30)) as connection:
            columns = table_columns(connection, "local_thread_catalog")
            if "model_provider" in columns:
                cursor = connection.execute(
                    "UPDATE local_thread_catalog SET model_provider=? "
                    "WHERE model_provider IS NULL OR model_provider<>?",
                    (target, target),
                )
                aux_updated = max(int(cursor.rowcount), 0)
                connection.commit()

    rewrite_modes = {"in_place": 0, "expanded_header": 0}
    for rollout in changed_rollouts:
        mode = rewrite_session_provider(rollout.path, target)
        rewrite_modes[mode] += 1

    return {
        "tool_version": VERSION,
        "mode": "provider_sync_applied",
        "target_provider": target,
        "backup": str(backup),
        "session_meta_first_records_modified": len(changed_rollouts),
        "session_meta_in_place_modified": rewrite_modes["in_place"],
        "session_meta_expanded_header_modified": rewrite_modes["expanded_header"],
        "state_provider_rows_modified": len(plan["ids"]["state_provider"]),
        "state_cwd_rows_modified": len(plan["ids"]["state_cwd"]),
        "has_user_event_rows_modified": len(plan["ids"]["has_user_event"]),
        "auxiliary_provider_rows_modified": aux_updated,
        "message_records_modified": 0,
        "projects_or_sidebar_modified": False,
        "after": provider_sync_plan(root, target),
    }


def path_is_within(path: str, root: str) -> bool:
    try:
        canonical_path = canonical_windows_path(path)
        canonical_root = canonical_windows_path(root)
        return os.path.commonpath((canonical_path, canonical_root)) == canonical_root
    except (OSError, ValueError):
        return False


def stable_project_id(path: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "codex-local-project:" + canonical_windows_path(path)))


def project_restore_plan(root: Path, include_ids: bool = False) -> dict[str, Any]:
    inventory = recoverable_project_paths(root)
    state = read_global_state(root)
    rows, _ = read_state_rows(root)
    assignments = state.get("thread-project-assignments")
    if not isinstance(assignments, dict):
        assignments = {}
    candidates = inventory["recoverable_existing_paths"]
    projects = [
        {"id": stable_project_id(path), "name": Path(path).name, "root_path": path}
        for path in candidates
    ]
    roots = sorted(projects, key=lambda item: len(canonical_windows_path(item["root_path"])), reverse=True)
    assignment_counts = {item["id"]: 0 for item in projects}
    assignment_ids: dict[str, str] = {}
    for thread_id, row in rows.items():
        if thread_id in assignments:
            continue
        cwd = row.get("cwd")
        if not isinstance(cwd, str) or not cwd.strip():
            continue
        match = next((item for item in roots if path_is_within(cwd, item["root_path"])), None)
        if match:
            assignment_counts[match["id"]] += 1
            assignment_ids[thread_id] = match["id"]
    for item in projects:
        item["unassigned_threads_to_attach"] = assignment_counts[item["id"]]
    result = {
        "tool_version": VERSION,
        "mode": "dry_run_project_restore",
        "codex_home": str(root),
        "legacy_source": inventory["legacy_source"],
        "actions": {
            "create_local_projects": len(projects),
            "attach_currently_unassigned_threads": len(assignment_ids),
            "preserve_existing_projects": inventory["current_local_projects"],
            "preserve_existing_assignments": inventory["current_assignments"],
            "delete_projects_or_threads": 0,
            "modify_provider_metadata": 0,
        },
        "projects": projects,
        "missing_legacy_paths": inventory["missing_paths"],
        "already_present_paths": inventory["already_present_paths"],
        "requires_app_closed": True,
        "automatic_backup": True,
    }
    if include_ids:
        result["assignment_ids"] = assignment_ids
    return result


def atomic_write_json(path: Path, value: Any) -> None:
    handle = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", prefix=path.name + ".",
        suffix=".tmp", dir=path.parent, delete=False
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


def apply_project_restore(root: Path, skip_process_check: bool = False) -> dict[str, Any]:
    require_apps_closed(skip_process_check)
    plan = project_restore_plan(root, include_ids=True)
    backup = create_backup(root)
    state = read_global_state(root)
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
    now_ms = int(time.time() * 1000)
    project_by_id = {item["id"]: item for item in plan["projects"]}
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
        if project_id not in order:
            order.append(project_id)
    rows, _ = read_state_rows(root)
    for thread_id, project_id in plan["assignment_ids"].items():
        if thread_id in assignments:
            continue
        cwd = str(rows.get(thread_id, {}).get("cwd") or project_by_id[project_id]["root_path"])
        assignments[thread_id] = {
            "projectKind": "local",
            "projectId": project_id,
            "cwd": cwd,
            "pendingCoreUpdate": False,
        }
    projectless = state.get("projectless-thread-ids")
    if isinstance(projectless, list):
        assigned_now = set(plan["assignment_ids"])
        state["projectless-thread-ids"] = [value for value in projectless if value not in assigned_now]
    atomic_write_json(root / GLOBAL_STATE, state)
    return {
        "tool_version": VERSION,
        "mode": "project_restore_applied",
        "backup": str(backup),
        "projects_created": len(plan["projects"]),
        "threads_attached": len(plan["assignment_ids"]),
        "existing_projects_and_assignments_preserved": True,
        "provider_metadata_modified": False,
        "after": recoverable_project_paths(root),
    }


def auto_sync_log(root: Path, message: str) -> None:
    log_path = root / "log" / "provider_sync_safe.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if log_path.exists() and log_path.stat().st_size > 1024 * 1024:
            rotated = log_path.with_suffix(".log.1")
            if rotated.exists():
                rotated.unlink()
            os.replace(log_path, rotated)
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        with log_path.open("a", encoding="utf-8") as target:
            target.write(f"{stamp} {message}\n")
    except OSError:
        pass


def acquire_auto_sync_lock(root: Path) -> Any | None:
    lock_path = root / "tools" / ".provider_sync_safe.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    if lock_path.stat().st_size == 0:
        handle.write(b"0")
        handle.flush()
    handle.seek(0)
    try:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        return handle
    except OSError:
        handle.close()
        return None


def action_total(actions: dict[str, Any], names: tuple[str, ...]) -> int:
    return sum(int(actions.get(name) or 0) for name in names)


def run_automatic_reconcile(root: Path) -> dict[str, Any]:
    """Perform only necessary, already-scoped repairs after all apps are closed."""
    results: dict[str, Any] = {"provider": active_provider(root).get("provider")}
    repair = repair_plan(root)
    repair_count = action_total(
        repair["actions"],
        (
            "insert_missing_state_rows",
            "update_wrong_rollout_paths",
            "update_wrong_archived_flags",
        ),
    )
    if repair_count:
        applied = apply_repair(root)
        results["catalog_repair"] = {
            "backup": applied["backup"],
            "changes": repair_count,
        }

    provider = provider_sync_plan(root)
    provider_count = action_total(
        provider["actions"],
        (
            "rewrite_session_meta_first_records",
            "update_state_provider_rows",
            "update_state_cwd_rows",
            "set_verified_has_user_event_rows",
            "update_auxiliary_provider_rows",
        ),
    )
    if provider_count:
        applied = apply_provider_sync(root)
        results["provider_sync"] = {
            "backup": applied["backup"],
            "target_provider": applied["target_provider"],
            "changes": provider_count,
        }

    projects = project_restore_plan(root)
    project_count = action_total(
        projects["actions"],
        ("create_local_projects", "attach_currently_unassigned_threads"),
    )
    if project_count:
        applied = apply_project_restore(root)
        results["project_restore"] = {
            "backup": applied["backup"],
            "projects_created": applied["projects_created"],
            "threads_attached": applied["threads_attached"],
        }
    results["changes_required"] = repair_count + provider_count + project_count
    return results


def auto_sync_loop(root: Path, poll_seconds: float = 3.0, stable_closed_seconds: float = 3.0) -> int:
    """Watch config read-only and reconcile only after a stable all-apps-closed window."""
    lock = acquire_auto_sync_lock(root)
    if lock is None:
        auto_sync_log(root, "auto-sync not started: another watcher already owns the lock")
        return 0
    auto_sync_log(root, f"auto-sync started, tool={VERSION}")
    pending = True
    last_provider: str | None = None
    closed_since: float | None = None
    try:
        while True:
            selected = active_provider(root)
            if selected.get("error"):
                auto_sync_log(root, f"config read deferred: {selected['error']}")
                time.sleep(poll_seconds)
                continue
            current_provider = str(selected.get("provider") or "openai")
            if current_provider != last_provider:
                if last_provider is not None:
                    auto_sync_log(
                        root, f"provider change observed: {last_provider} -> {current_provider}; queued"
                    )
                last_provider = current_provider
                pending = True

            running = codex_processes()
            if running is None:
                closed_since = None
                time.sleep(poll_seconds)
                continue
            if running:
                closed_since = None
            elif pending:
                now = time.monotonic()
                if closed_since is None:
                    closed_since = now
                elif now - closed_since >= stable_closed_seconds:
                    try:
                        result = run_automatic_reconcile(root)
                        auto_sync_log(root, "automatic reconcile completed: " + json_dump(result))
                        pending = False
                    except Exception as error:
                        auto_sync_log(root, f"automatic reconcile failed and remains queued: {error}")
                    finally:
                        closed_since = None
            time.sleep(poll_seconds)
    finally:
        try:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        lock.close()


def repair_plan(root: Path) -> dict[str, Any]:
    report = audit(root)
    return {
        "tool_version": VERSION,
        "mode": "dry_run_repair_plan",
        "codex_home": str(root),
        "actions": {
            "insert_missing_state_rows": report["state_db"]["rollouts_missing_from_state"],
            "update_wrong_rollout_paths": report["state_db"]["wrong_rollout_paths"],
            "update_wrong_archived_flags": report["state_db"]["wrong_archived_flags"],
            "modify_sidebar_preferences": 0,
            "delete_orphan_state_rows": 0,
            "rewrite_transcripts": 0,
            "rewrite_provider_labels": 0,
            "rebuild_auxiliary_catalog": 0,
        },
        "requires_app_closed": True,
        "automatic_backup": True,
        "audit": report,
    }


def apply_repair(root: Path, skip_process_check: bool = False) -> dict[str, Any]:
    require_apps_closed(skip_process_check)
    before = audit(root)
    if before["state_db"]["missing_required_columns"]:
        raise RuntimeError("Unsupported state_5.sqlite schema; repair was not started.")
    if before["sessions"]["parse_errors"] or before["sessions"]["duplicate_ids"]:
        raise RuntimeError("Rollout parse errors or duplicate IDs must be resolved first.")
    backup = create_backup(root)
    rollouts, _, _ = scan_rollouts(root)
    state_rows, columns = read_state_rows(root)
    names = read_index_names(root)
    inserted = 0
    updated_paths = 0
    updated_archived = 0
    database_path = root / STATE_DB
    connection = sqlite3.connect(database_path, timeout=30)
    connection.execute("PRAGMA busy_timeout = 30000")
    try:
        connection.execute("BEGIN IMMEDIATE")
        for thread_id in sorted(set(rollouts) - set(state_rows)):
            row = build_thread_row(rollouts[thread_id], names.get(thread_id))
            usable = {key: value for key, value in row.items() if key in columns}
            keys = list(usable)
            placeholders = ",".join("?" for _ in keys)
            connection.execute(
                "INSERT INTO threads ("
                + ",".join(f'"{key}"' for key in keys)
                + ") VALUES ("
                + placeholders
                + ")",
                tuple(usable[key] for key in keys),
            )
            inserted += 1
        for thread_id in sorted(set(rollouts) & set(state_rows)):
            rollout = rollouts[thread_id]
            row = state_rows[thread_id]
            recorded = row.get("rollout_path")
            if not isinstance(recorded, str) or canonical_windows_path(recorded) != canonical_windows_path(rollout.path):
                connection.execute(
                    "UPDATE threads SET rollout_path=? WHERE id=?", (str(rollout.path), thread_id)
                )
                updated_paths += 1
            if bool(row.get("archived")) != rollout.archived:
                if "archived_at" in columns:
                    connection.execute(
                        "UPDATE threads SET archived=?, archived_at=? WHERE id=?",
                        (
                            1 if rollout.archived else 0,
                            int(rollout.path.stat().st_mtime) if rollout.archived else None,
                            thread_id,
                        ),
                    )
                else:
                    connection.execute(
                        "UPDATE threads SET archived=? WHERE id=?",
                        (1 if rollout.archived else 0, thread_id),
                    )
                updated_archived += 1
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    after = audit(root)
    return {
        "tool_version": VERSION,
        "mode": "repair_applied",
        "backup": str(backup),
        "inserted_state_rows": inserted,
        "updated_rollout_paths": updated_paths,
        "updated_archived_flags": updated_archived,
        "sidebar_preferences_modified": False,
        "transcripts_modified": 0,
        "provider_labels_modified": 0,
        "after": after,
    }


def create_test_state_database(path: Path) -> None:
    schema = """CREATE TABLE threads (
        id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL, source TEXT NOT NULL, model_provider TEXT NOT NULL,
        cwd TEXT NOT NULL, title TEXT NOT NULL, sandbox_policy TEXT NOT NULL,
        approval_mode TEXT NOT NULL, tokens_used INTEGER NOT NULL DEFAULT 0,
        has_user_event INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0,
        archived_at INTEGER, git_sha TEXT, git_branch TEXT, git_origin_url TEXT,
        cli_version TEXT NOT NULL DEFAULT '', first_user_message TEXT NOT NULL DEFAULT '',
        agent_nickname TEXT, agent_role TEXT, memory_mode TEXT NOT NULL DEFAULT 'enabled',
        model TEXT, reasoning_effort TEXT, agent_path TEXT, created_at_ms INTEGER,
        updated_at_ms INTEGER, thread_source TEXT, preview TEXT NOT NULL DEFAULT '',
        recency_at INTEGER NOT NULL DEFAULT 0, recency_at_ms INTEGER NOT NULL DEFAULT 0,
        history_mode TEXT NOT NULL DEFAULT 'legacy', name TEXT,
        is_pinned INTEGER NOT NULL DEFAULT 0, thread_section_id TEXT
    )"""
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(schema)
        connection.commit()


def self_test() -> None:
    with tempfile.TemporaryDirectory(prefix="codex-history-recovery-") as temp_dir:
        root = Path(temp_dir).resolve()
        session_dir = root / "sessions" / "2026" / "08" / "06"
        session_dir.mkdir(parents=True)
        legacy_project = root / "legacy-project"
        legacy_project.mkdir()
        thread_id = "019fd72c-744c-7af3-a260-5135583f5bb3"
        rollout = session_dir / f"rollout-2026-08-06T13-04-02-{thread_id}.jsonl"
        original = (
            json_dump(
                {
                    "type": "session_meta",
                    "payload": {
                        "id": thread_id,
                        "session_id": thread_id,
                        "timestamp": "2026-08-06T13:04:02Z",
                        "cwd": str(legacy_project),
                        "source": "vscode",
                        "thread_source": "user",
                        "model_provider": "openai",
                        "cli_version": "0.147.0-alpha.1.2",
                        "history_mode": "legacy",
                    },
                }
            )
            + "\n"
            + json_dump(
                {
                    "type": "event_msg",
                    "payload": {"type": "user_message", "message": "恢复测试聊天"},
                }
            )
            + "\n"
        ).encode("utf-8")
        rollout.write_bytes(original)
        create_test_state_database(root / STATE_DB)
        (root / GLOBAL_STATE).write_text(
            json_dump(
                {
                    "electron-persisted-atom-state": {
                        "flat-project-sidebar-preferences-v1": {
                            "mode": "project",
                            "chatSortMode": "priority",
                            "projectSortMode": "priority",
                            "initialized": True,
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        before = audit(root)
        assert before["state_db"]["rollouts_missing_from_state"] == 1, before
        result = apply_repair(root, skip_process_check=True)
        assert result["inserted_state_rows"] == 1, result
        assert result["after"]["healthy"], result
        assert result["after"]["sidebar"]["mode"] == "project", result
        assert result["after"]["sidebar"]["chat_sort_mode"] == "priority", result
        assert not result["sidebar_preferences_modified"], result
        assert rollout.read_bytes() == original, "rollout transcript changed"
        with closing(connect_readonly(root / STATE_DB)) as connection:
            row = connection.execute(
                "SELECT id, preview, model_provider FROM threads WHERE id=?", (thread_id,)
            ).fetchone()
        assert row == (thread_id, "恢复测试聊天", "openai"), row
        original_remainder = rollout.read_bytes().splitlines(keepends=True)[1:]
        original_size = rollout.stat().st_size
        (root / "config.toml").write_text('model_provider = "custom"\n', encoding="utf-8")
        provider_result = apply_provider_sync(root, "auto", skip_process_check=True)
        assert provider_result["target_provider"] == "custom", provider_result
        assert provider_result["session_meta_first_records_modified"] == 1, provider_result
        assert provider_result["session_meta_in_place_modified"] == 1, provider_result
        assert provider_result["session_meta_expanded_header_modified"] == 0, provider_result
        assert rollout.stat().st_size == original_size, "equal-length provider rewrite changed file size"
        changed_lines = rollout.read_bytes().splitlines(keepends=True)
        assert changed_lines[1:] == original_remainder, "message records changed"
        changed_meta = read_first_record(rollout)
        assert changed_meta["payload"]["model_provider"] == "custom", changed_meta
        with closing(connect_readonly(root / STATE_DB)) as connection:
            row = connection.execute(
                "SELECT model_provider, has_user_event FROM threads WHERE id=?", (thread_id,)
            ).fetchone()
        assert row == ("custom", 1), row

        expanded_result = apply_provider_sync(root, "gragonapi", skip_process_check=True)
        assert expanded_result["session_meta_in_place_modified"] == 0, expanded_result
        assert expanded_result["session_meta_expanded_header_modified"] == 1, expanded_result
        expanded_size = rollout.stat().st_size
        assert expanded_size > original_size, "longer provider did not reserve header space"
        assert rollout.read_bytes().splitlines(keepends=True)[1:] == original_remainder
        compact_result = apply_provider_sync(root, "openai", skip_process_check=True)
        assert compact_result["session_meta_in_place_modified"] == 1, compact_result
        assert compact_result["session_meta_expanded_header_modified"] == 0, compact_result
        assert rollout.stat().st_size == expanded_size, "reserved header was not reused"
        assert rollout.read_bytes().splitlines(keepends=True)[1:] == original_remainder

        legacy_backup = root / "backups_state" / "provider-sync" / "legacy"
        legacy_backup.mkdir(parents=True)
        (legacy_backup / GLOBAL_STATE.name).write_text(
            json_dump({"project-order": [str(legacy_project)]}), encoding="utf-8"
        )
        project_plan = project_restore_plan(root)
        assert project_plan["actions"]["create_local_projects"] == 1, project_plan
        assert project_plan["actions"]["attach_currently_unassigned_threads"] == 1, project_plan
        project_result = apply_project_restore(root, skip_process_check=True)
        assert project_result["projects_created"] == 1, project_result
        restored_state = read_global_state(root)
        assert len(restored_state["local-projects"]) == 1, restored_state
        assert restored_state["thread-project-assignments"][thread_id]["projectKind"] == "local"
        assert read_sidebar_preferences(root)["mode"] == "project"
    print("SELF_TEST_OK")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Audit and safely recover local Codex history for the current desktop app."
    )
    parser.add_argument("--home", help="Override CODEX_HOME for testing or recovery.")
    parser.add_argument("--audit", action="store_true", help="Read-only consistency audit (default).")
    parser.add_argument("--backup", action="store_true", help="Create a recovery backup without changing live data.")
    parser.add_argument("--repair", action="store_true", help="Show a repair plan; combine with --apply to execute.")
    parser.add_argument(
        "--provider-sync", nargs="?", const="auto", metavar="PROVIDER",
        help="Plan provider metadata sync. Omit PROVIDER to use config.toml; combine with --apply to execute."
    )
    parser.add_argument(
        "--restore-projects", action="store_true",
        help="Plan recovery of existing legacy project folders; combine with --apply to execute."
    )
    parser.add_argument("--apply", action="store_true", help="Apply selected actions. All related apps must be closed.")
    parser.add_argument("--self-test", action="store_true", help="Run an isolated temporary-data self-test.")
    parser.add_argument(
        "--auto-sync", action="store_true",
        help="Run the safe background watcher; it writes only after all related apps stay closed."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    args = parser.parse_args()
    selected = args.repair or args.provider_sync is not None or args.restore_projects
    if args.auto_sync and (selected or args.apply or args.backup or args.audit or args.self_test):
        parser.error("--auto-sync must be used by itself")
    if args.apply and not selected:
        parser.error("--apply requires --repair, --provider-sync, or --restore-projects")
    if args.backup and selected:
        parser.error("--backup cannot be combined with repair or migration actions")
    if args.self_test:
        self_test()
        return 0
    root = codex_home(args.home)
    if args.auto_sync:
        return auto_sync_loop(root)
    if args.backup:
        print(json.dumps({"backup": str(create_backup(root))}, ensure_ascii=False, indent=2))
        return 0
    if selected:
        results: dict[str, Any] = {
            "tool_version": VERSION,
            "mode": "apply_selected_actions" if args.apply else "dry_run_selected_actions",
        }
        if args.repair:
            results["catalog_repair"] = apply_repair(root) if args.apply else repair_plan(root)
        if args.provider_sync is not None:
            results["provider_sync"] = (
                apply_provider_sync(root, args.provider_sync)
                if args.apply
                else provider_sync_plan(root, args.provider_sync)
            )
        if args.restore_projects:
            results["project_restore"] = (
                apply_project_restore(root) if args.apply else project_restore_plan(root)
            )
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0
    print(json.dumps(audit(root), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        raise SystemExit(main())
    except Exception as error:
        print(json.dumps({"error": str(error), "tool_version": VERSION}, ensure_ascii=False, indent=2), file=sys.stderr)
        raise SystemExit(1)
