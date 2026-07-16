#!/usr/bin/env python3
"""Keep Codex history visible after switching model providers on Windows."""

from __future__ import annotations

import argparse
import base64
from contextlib import closing
from dataclasses import dataclass
import json
import logging
from logging.handlers import RotatingFileHandler
import msvcrt
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import tomllib
import uuid


POLL_SECONDS = 1.0
VERIFY_SECONDS = 15.0
BACKUP_KEEP_COUNT = 10
SESSION_META_PADDING = 64
VERSION = "0.1.1-beta.1"
TARGETS = (
    (Path("state_5.sqlite"), "threads"),
    (Path("sqlite") / "codex-dev.db", "local_thread_catalog"),
)
SESSION_ROOTS = ("sessions", "archived_sessions")
PROVIDER_FIELD_PATTERN = re.compile(
    rb'("model_provider"\s*:\s*)("(?:\\.|[^"\\])*")([ \t]*)'
)


@dataclass(frozen=True)
class SessionChange:
    path: Path
    original_line: bytes
    next_line: bytes
    file_size: int
    mtime_ns: int


@dataclass(frozen=True)
class SessionScan:
    total: int
    matched: int
    skipped: int
    changes: list[SessionChange]


@dataclass(frozen=True)
class SessionCacheEntry:
    file_size: int
    mtime_ns: int
    original_line: bytes
    model_provider: str | None
    is_session_meta: bool


def codex_home() -> Path:
    configured = os.environ.get("CODEX_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".codex"


def setup_logging(home: Path, foreground: bool) -> logging.Logger:
    log_dir = home / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("provider_catalog_sync")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_handler = RotatingFileHandler(
        log_dir / "provider-catalog-sync.log",
        maxBytes=1_000_000,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    if foreground:
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        logger.addHandler(stream_handler)
    return logger


def read_provider(home: Path) -> str:
    config_path = home / "config.toml"
    with config_path.open("rb") as config_file:
        config = tomllib.load(config_file)
    provider = config.get("model_provider", "openai")
    if not isinstance(provider, str):
        raise ValueError("config.toml 中的 model_provider 不是字符串")
    provider = provider.strip()
    if not provider or len(provider) > 200 or any(ord(char) < 32 for char in provider):
        raise ValueError(f"无效的 model_provider: {provider!r}")
    return provider


def quote_identifier(identifier: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", identifier):
        raise ValueError(f"无效的 SQLite 标识符: {identifier!r}")
    return f'"{identifier}"'


def connect(path: Path, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=10)
    else:
        connection = sqlite3.connect(path, timeout=10)
    connection.execute("PRAGMA busy_timeout = 10000")
    return connection


def table_has_provider(connection: sqlite3.Connection, table: str) -> bool:
    table_exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
        (table,),
    ).fetchone()
    if not table_exists:
        return False
    columns = {row[1] for row in connection.execute(f"PRAGMA table_info({quote_identifier(table)})")}
    return "model_provider" in columns


def inspect_target(path: Path, table: str, provider: str) -> tuple[int, int] | None:
    if not path.exists():
        return None
    with closing(connect(path, readonly=True)) as connection:
        if not table_has_provider(connection, table):
            return None
        quoted_table = quote_identifier(table)
        total = connection.execute(f"SELECT COUNT(*) FROM {quoted_table}").fetchone()[0]
        mismatched = connection.execute(
            f"SELECT COUNT(*) FROM {quoted_table} "
            "WHERE model_provider IS NULL OR model_provider <> ?",
            (provider,),
        ).fetchone()[0]
    return int(total), int(mismatched)


def rewrite_session_meta_line(line: bytes, provider: str) -> bytes | None:
    try:
        record = json.loads(line.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if record.get("type") != "session_meta" or not isinstance(record.get("payload"), dict):
        return None
    current_provider = record["payload"].get("model_provider")
    if not isinstance(current_provider, str) or current_provider == provider:
        return None

    matches = list(PROVIDER_FIELD_PATTERN.finditer(line))
    selected = None
    for match in matches:
        try:
            if json.loads(match.group(2)) == current_provider:
                selected = match
                break
        except json.JSONDecodeError:
            continue
    if selected is None:
        raise ValueError("session_meta 中找不到可安全替换的 model_provider 字段")

    encoded_provider = json.dumps(provider, ensure_ascii=False).encode("utf-8")
    slot_length = len(selected.group(2)) + len(selected.group(3))
    if len(encoded_provider) <= slot_length:
        padding = b" " * (slot_length - len(encoded_provider))
    else:
        padding = b" " * SESSION_META_PADDING
    next_line = (
        line[: selected.start(2)]
        + encoded_provider
        + padding
        + line[selected.end(3) :]
    )
    parsed_next = json.loads(next_line.decode("utf-8-sig"))
    if parsed_next["payload"].get("model_provider") != provider:
        raise ValueError("session_meta provider 替换校验失败")
    return next_line


def parse_session_meta_provider(line: bytes) -> tuple[str | None, bool]:
    record = json.loads(line.decode("utf-8-sig"))
    if record.get("type") != "session_meta" or not isinstance(record.get("payload"), dict):
        return None, False
    model_provider = record["payload"].get("model_provider")
    return (model_provider if isinstance(model_provider, str) else None), True


def collect_session_changes(
    home: Path,
    provider: str,
    cache: dict[Path, SessionCacheEntry] | None = None,
) -> SessionScan:
    total = 0
    matched = 0
    skipped = 0
    changes: list[SessionChange] = []
    seen: set[Path] = set()
    for root_name in SESSION_ROOTS:
        root = home / root_name
        if not root.exists():
            continue
        for path in sorted(root.rglob("rollout-*.jsonl")):
            total += 1
            seen.add(path)
            try:
                stat = path.stat()
                entry = cache.get(path) if cache is not None else None
                if (
                    entry is not None
                    and entry.file_size == stat.st_size
                    and entry.mtime_ns == stat.st_mtime_ns
                ):
                    if entry.is_session_meta and entry.model_provider == provider:
                        matched += 1
                    elif entry.is_session_meta and entry.model_provider is not None:
                        next_line = rewrite_session_meta_line(entry.original_line, provider)
                        if next_line is None:
                            skipped += 1
                            continue
                        changes.append(
                            SessionChange(
                                path=path,
                                original_line=entry.original_line,
                                next_line=next_line,
                                file_size=stat.st_size,
                                mtime_ns=stat.st_mtime_ns,
                            )
                        )
                    else:
                        skipped += 1
                    continue

                with path.open("rb") as session_file:
                    original_line = session_file.readline()
                model_provider, is_session_meta = parse_session_meta_provider(original_line)
                if cache is not None:
                    cache[path] = SessionCacheEntry(
                        file_size=stat.st_size,
                        mtime_ns=stat.st_mtime_ns,
                        original_line=original_line,
                        model_provider=model_provider,
                        is_session_meta=is_session_meta,
                    )
                next_line = rewrite_session_meta_line(original_line, provider)
                if next_line is None:
                    if is_session_meta and model_provider == provider:
                        matched += 1
                    else:
                        skipped += 1
                    continue
                changes.append(
                    SessionChange(
                        path=path,
                        original_line=original_line,
                        next_line=next_line,
                        file_size=stat.st_size,
                        mtime_ns=stat.st_mtime_ns,
                    )
                )
            except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
                if cache is not None:
                    cache.pop(path, None)
                skipped += 1
    if cache is not None:
        for cached_path in list(cache):
            if cached_path not in seen:
                cache.pop(cached_path, None)
    return SessionScan(total=total, matched=matched, skipped=skipped, changes=changes)


def backup_state(
    home: Path,
    targets: list[tuple[Path, str]],
    session_changes: list[SessionChange],
) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup_dir = home / "backups_state" / "provider-catalog-sync" / stamp
    suffix = 1
    while backup_dir.exists():
        backup_dir = backup_dir.with_name(f"{stamp}-{suffix}")
        suffix += 1
    backup_dir.mkdir(parents=True)

    for path, _ in targets:
        destination = backup_dir / path.name
        with closing(connect(path, readonly=True)) as source:
            with closing(sqlite3.connect(destination)) as target:
                source.backup(target)

    if session_changes:
        manifest_path = backup_dir / "session-meta.jsonl"
        with manifest_path.open("w", encoding="utf-8", newline="\n") as manifest:
            for change in session_changes:
                manifest.write(
                    json.dumps(
                        {
                            "path": change.path.relative_to(home).as_posix(),
                            "original_line_base64": base64.b64encode(change.original_line).decode("ascii"),
                            "file_size": change.file_size,
                            "mtime_ns": change.mtime_ns,
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    + "\n"
                )
    return backup_dir


def prune_backups(home: Path) -> None:
    root = home / "backups_state" / "provider-catalog-sync"
    if not root.exists():
        return
    directories = sorted((path for path in root.iterdir() if path.is_dir()), reverse=True)
    for old_dir in directories[BACKUP_KEEP_COUNT:]:
        shutil.rmtree(old_dir)


def update_target(path: Path, table: str, provider: str) -> int:
    quoted_table = quote_identifier(table)
    connection = connect(path)
    try:
        if not table_has_provider(connection, table):
            return 0
        connection.execute("BEGIN IMMEDIATE")
        cursor = connection.execute(
            f"UPDATE {quoted_table} SET model_provider = ? "
            "WHERE model_provider IS NULL OR model_provider <> ?",
            (provider, provider),
        )
        connection.commit()
        return cursor.rowcount
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def update_session(change: SessionChange) -> None:
    current_stat = change.path.stat()
    with change.path.open("rb") as source:
        current_line = source.readline()
    if current_line != change.original_line:
        raise RuntimeError(f"会话文件在同步期间发生变化: {change.path}")

    if len(change.next_line) == len(change.original_line):
        with change.path.open("r+b") as target:
            target.seek(0)
            try:
                msvcrt.locking(target.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as error:
                raise PermissionError(f"会话文件正在使用: {change.path}") from error
            try:
                target.seek(0)
                target.write(change.next_line)
                target.flush()
                os.fsync(target.fileno())
            finally:
                target.seek(0)
                msvcrt.locking(target.fileno(), msvcrt.LK_UNLCK, 1)
        os.utime(change.path, ns=(current_stat.st_atime_ns, change.mtime_ns))
        return

    temporary = change.path.with_name(
        f".{change.path.name}.provider-sync-{uuid.uuid4().hex}.tmp"
    )
    try:
        with change.path.open("rb") as source:
            if source.readline() != change.original_line:
                raise RuntimeError(f"会话文件在同步期间发生变化: {change.path}")
            with temporary.open("xb") as target:
                target.write(change.next_line)
                shutil.copyfileobj(source, target, length=1024 * 1024)
                target.flush()
                os.fsync(target.fileno())
        shutil.copystat(change.path, temporary)
        os.replace(temporary, change.path)
        os.utime(change.path, ns=(current_stat.st_atime_ns, change.mtime_ns))
    finally:
        if temporary.exists():
            temporary.unlink()


def synchronize(
    home: Path,
    provider: str,
    logger: logging.Logger,
    reason: str,
    session_cache: dict[Path, SessionCacheEntry] | None = None,
) -> dict[str, object]:
    changed_targets: list[tuple[Path, str]] = []
    before: dict[str, dict[str, int]] = {}
    for relative_path, table in TARGETS:
        path = home / relative_path
        state = inspect_target(path, table, provider)
        if state is None:
            continue
        total, mismatched = state
        before[table] = {"total": total, "mismatched": mismatched}
        if mismatched:
            changed_targets.append((path, table))

    session_scan = collect_session_changes(home, provider, session_cache)

    if not changed_targets and not session_scan.changes:
        return {
            "provider": provider,
            "updated": 0,
            "updated_sessions": 0,
            "backup": None,
            "tables": before,
            "sessions": {
                "total": session_scan.total,
                "matched": session_scan.matched,
                "skipped": session_scan.skipped,
                "mismatched": 0,
            },
        }

    backup_dir = backup_state(home, changed_targets, session_scan.changes)
    updated = 0
    updated_sessions = 0
    failed_sessions: list[str] = []
    for change in session_scan.changes:
        try:
            update_session(change)
            if session_cache is not None:
                next_size = change.file_size + len(change.next_line) - len(change.original_line)
                session_cache[change.path] = SessionCacheEntry(
                    file_size=next_size,
                    mtime_ns=change.mtime_ns,
                    original_line=change.next_line,
                    model_provider=provider,
                    is_session_meta=True,
                )
            updated_sessions += 1
        except (OSError, RuntimeError) as error:
            if session_cache is not None:
                session_cache.pop(change.path, None)
            failed_sessions.append(str(change.path))
            logger.warning("会话元数据同步跳过: %s", error)
    updated_by_table: dict[str, int] = {}
    for path, table in changed_targets:
        count = update_target(path, table, provider)
        updated += count
        updated_by_table[table] = count
    prune_backups(home)
    logger.info(
        "同步完成 provider=%s reason=%s db_rows=%s sessions=%s failed_sessions=%s tables=%s backup=%s",
        provider,
        reason,
        updated,
        updated_sessions,
        len(failed_sessions),
        json.dumps(updated_by_table, ensure_ascii=False, sort_keys=True),
        backup_dir,
    )
    return {
        "provider": provider,
        "updated": updated,
        "updated_sessions": updated_sessions,
        "failed_sessions": failed_sessions,
        "backup": str(backup_dir),
        "tables": before,
        "sessions": {
            "total": session_scan.total,
            "matched": session_scan.matched,
            "skipped": session_scan.skipped,
            "mismatched": len(session_scan.changes),
        },
    }


def acquire_single_instance(home: Path):
    lock_path = home / "tmp" / "provider-catalog-sync.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    if lock_path.stat().st_size == 0:
        handle.write(b"0")
        handle.flush()
    handle.seek(0)
    try:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        handle.close()
        return None
    return handle


def watch(home: Path, logger: logging.Logger) -> int:
    lock_handle = acquire_single_instance(home)
    if lock_handle is None:
        logger.info("已有同步器实例在运行，本次退出")
        return 0

    logger.info("同步器启动 home=%s", home)
    last_provider: str | None = None
    session_cache: dict[Path, SessionCacheEntry] = {}
    next_verify = 0.0
    try:
        while True:
            now = time.monotonic()
            try:
                provider = read_provider(home)
                provider_changed = provider != last_provider
                if provider_changed or now >= next_verify:
                    synchronize(
                        home,
                        provider,
                        logger,
                        "provider_changed" if provider_changed else "periodic_verify",
                        session_cache=session_cache,
                    )
                    last_provider = provider
                    next_verify = now + VERIFY_SECONDS
            except (OSError, sqlite3.Error, tomllib.TOMLDecodeError, ValueError) as error:
                logger.warning("同步暂时失败，稍后重试: %s", error)
                next_verify = now + POLL_SECONDS
            time.sleep(POLL_SECONDS)
    except KeyboardInterrupt:
        logger.info("同步器停止")
        return 0
    finally:
        lock_handle.close()


def self_test() -> None:
    with tempfile.TemporaryDirectory(prefix="provider-catalog-sync-") as temp_dir:
        home = Path(temp_dir)
        (home / "sqlite").mkdir(parents=True)
        (home / "config.toml").write_text('model_provider = "gragonapi"\n', encoding="utf-8")
        (home / "sessions").mkdir()
        protected = home / "sessions" / "rollout-test.jsonl"
        protected_body = b'{"type":"response_item","payload":{"content":"BODY_STAYS_EXACT"}}\r\n'
        protected.write_bytes(
            b'{"type":"session_meta","payload":{"id":"one","model_provider":"openai"}}\r\n'
            + protected_body
        )

        with closing(sqlite3.connect(home / "state_5.sqlite")) as database:
            database.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, model_provider TEXT)")
            database.executemany(
                "INSERT INTO threads VALUES (?, ?)",
                (("one", "openai"), ("two", "custom"), ("three", "gragonapi")),
            )
            database.commit()
        with closing(sqlite3.connect(home / "sqlite" / "codex-dev.db")) as database:
            database.execute(
                "CREATE TABLE local_thread_catalog ("
                "host_id TEXT, thread_id TEXT, model_provider TEXT, PRIMARY KEY(host_id, thread_id))"
            )
            database.executemany(
                "INSERT INTO local_thread_catalog VALUES (?, ?, ?)",
                (("local", "one", "openai"), ("local", "two", "custom")),
            )
            database.commit()

        logger = logging.getLogger("provider_catalog_sync_self_test")
        logger.handlers.clear()
        logger.addHandler(logging.NullHandler())
        result = synchronize(home, read_provider(home), logger, "self_test")
        assert result["updated"] == 4, result
        assert result["updated_sessions"] == 1, result
        with protected.open("rb") as session_file:
            first_line = json.loads(session_file.readline())
            assert first_line["payload"]["model_provider"] == "gragonapi"
            assert session_file.read() == protected_body
        for relative_path, table in TARGETS:
            state = inspect_target(home / relative_path, table, "gragonapi")
            assert state is not None and state[1] == 0, (table, state)

        (home / "config.toml").write_text('model_provider = "openai"\n', encoding="utf-8")
        result = synchronize(home, read_provider(home), logger, "self_test_switch_to_official")
        assert result["updated"] == 5, result
        assert result["updated_sessions"] == 1, result
        with protected.open("rb") as session_file:
            first_line = json.loads(session_file.readline())
            assert first_line["payload"]["model_provider"] == "openai"
            assert session_file.read() == protected_body

        (home / "config.toml").write_text('model_provider = "gragonapi"\n', encoding="utf-8")
        result = synchronize(home, read_provider(home), logger, "self_test_switch_back")
        assert result["updated"] == 5, result
        assert result["updated_sessions"] == 1, result
        with protected.open("rb") as session_file:
            first_line = json.loads(session_file.readline())
            assert first_line["payload"]["model_provider"] == "gragonapi"
            assert session_file.read() == protected_body
        print("SELF_TEST_OK")


def main() -> int:
    parser = argparse.ArgumentParser(description="同步 Codex 历史目录的 provider 标签")
    parser.add_argument("--once", action="store_true", help="同步一次后退出")
    parser.add_argument("--status", action="store_true", help="只显示当前状态")
    parser.add_argument("--self-test", action="store_true", help="使用临时数据库执行自检")
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    args = parser.parse_args()

    if args.self_test:
        self_test()
        return 0

    home = codex_home()
    logger = setup_logging(home, foreground=bool(args.once or args.status))
    provider = read_provider(home)
    if args.status:
        states = {}
        for relative_path, table in TARGETS:
            states[table] = inspect_target(home / relative_path, table, provider)
        session_scan = collect_session_changes(home, provider)
        print(
            json.dumps(
                {
                    "provider": provider,
                    "tables": states,
                    "sessions": {
                        "total": session_scan.total,
                        "matched": session_scan.matched,
                        "skipped": session_scan.skipped,
                        "mismatched": len(session_scan.changes),
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if args.once:
        result = synchronize(home, provider, logger, "manual_once")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    return watch(home, logger)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        try:
            setup_logging(codex_home(), foreground=True).exception("同步器异常退出: %s", error)
        finally:
            raise
