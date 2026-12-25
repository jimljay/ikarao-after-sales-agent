#!/usr/bin/env python3
"""Consistent backup and epoch-rotating restore for online_chat.db.

Uses sqlite3.Connection.backup() (online backup API), validates Chat schema
and integrity, and on restore atomically rotates db_epoch, revokes every
unrevoked visitor session and consumes every unconsumed identity challenge
before atomically replacing the target database.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import errno
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import uuid

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.chat_db import (
    ChatDatabaseError,
    ChatDatabaseLocked,
    acquire_instance_lock,
    connect_db,
    validate_database,
)


class ChatBackupError(RuntimeError):
    pass


def _sidecars(path: Path) -> tuple[Path, Path]:
    return path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")


def _cleanup_sqlite_files(path: Path) -> None:
    for candidate in (path, *_sidecars(path), path.with_name(path.name + "-journal")):
        try:
            candidate.unlink()
        except FileNotFoundError:
            pass


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in (errno.EINVAL, errno.EBADF):
                raise
    finally:
        os.close(fd)


def _validate_chat_schema(conn: sqlite3.Connection) -> None:
    try:
        validate_database(conn)
    except ChatDatabaseError as exc:
        raise ChatBackupError(str(exc)) from exc


def _integrity_ok(conn: sqlite3.Connection) -> bool:
    rows = conn.execute("PRAGMA integrity_check").fetchall()
    return len(rows) == 1 and str(rows[0][0]).lower() == "ok"


def _copy_database(source: Path, destination: Path) -> None:
    source_path = Path(source)
    if not source_path.is_file():
        raise ChatBackupError(f"源数据库不存在：{source_path}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    uri = source_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as src_conn:
        with closing(sqlite3.connect(str(destination), timeout=10)) as dst_conn:
            src_conn.backup(dst_conn)
            dst_conn.commit()


def _harden_temp_file(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    handle = os.open(path, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def _reject_unsafe_paths(source: Path, target: Path, *, label: str) -> None:
    """Reject symlinks, the same file, and hard-link aliases."""
    for path, side in ((source, "源"), (target, "目标")):
        if path.is_symlink():
            raise ChatBackupError(f"拒绝 symlink {side}路径：{path}")
    try:
        source_resolved = source.resolve()
        target_resolved = target.resolve()
    except OSError as exc:
        raise ChatBackupError(f"无法解析{label}路径：{exc}") from exc
    if source_resolved == target_resolved:
        raise ChatBackupError(f"{label}源与目标不能为同一文件：{source_resolved}")
    if source.exists() and target.exists():
        try:
            if os.path.samefile(source, target):
                raise ChatBackupError(
                    f"{label}源与目标不能为同一文件或硬链接别名：{source_resolved}"
                )
        except OSError as exc:
            raise ChatBackupError(f"无法校验{label}源/目标文件身份：{exc}") from exc


def _restore_marker_for(target: Path) -> Path:
    return Path(str(target) + ".restore_in_progress")


def _write_restore_marker(marker: Path, target: Path) -> None:
    fd = os.open(str(marker), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(
            fd,
            (
                f"pid={os.getpid()} target={target} started_at={time.time():.6f}\n"
            ).encode("utf-8"),
        )
        os.fsync(fd)
    finally:
        os.close(fd)
    _fsync_dir(marker.parent)


def _remove_restore_marker(marker: Path) -> None:
    marker.unlink(missing_ok=True)
    _fsync_dir(marker.parent)


def backup_database(db_path: str | Path, out_path: str | Path) -> dict:
    source = Path(db_path)
    target = Path(out_path)
    _reject_unsafe_paths(source, target, label="备份")
    if not source.is_file():
        raise ChatBackupError(f"源数据库不存在：{source}")
    if target.exists() and target.is_dir():
        raise ChatBackupError(f"备份目标不能是目录：{target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=target.name + ".tmp.", dir=str(target.parent)
    )
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        _copy_database(source, temp_path)
        with closing(sqlite3.connect(str(temp_path), timeout=10)) as conn:
            _validate_chat_schema(conn)
            if not _integrity_ok(conn):
                raise ChatBackupError("备份完整性校验失败")
            epoch_row = conn.execute(
                "SELECT db_epoch FROM chat_runtime_state WHERE id=1"
            ).fetchone()
            db_epoch = str(epoch_row[0]) if epoch_row else ""
            # Make the standalone backup self-contained (no WAL dependency).
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.commit()
            _validate_chat_schema(conn)
        for suffix in ("-journal", "-wal", "-shm"):
            if Path(str(temp_path) + suffix).exists():
                raise ChatBackupError(f"临时备份库残留 {suffix}")
        _harden_temp_file(temp_path)
        os.replace(temp_path, target)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
        _fsync_dir(target.parent)
        with closing(sqlite3.connect(str(target), timeout=10)) as verify:
            _validate_chat_schema(verify)
            if not _integrity_ok(verify):
                raise ChatBackupError("落盘后备份完整性校验失败")
        return {
            "source": str(source),
            "output": str(target),
            "db_epoch": db_epoch,
            "integrity": "ok",
        }
    except BaseException:
        _cleanup_sqlite_files(temp_path)
        raise


def restore_database(backup_path: str | Path, target_path: str | Path) -> dict:
    backup = Path(backup_path)
    target = Path(target_path)
    if not backup.is_file():
        raise ChatBackupError(f"备份文件不存在：{backup}")
    _reject_unsafe_paths(backup, target, label="恢复")
    target.parent.mkdir(parents=True, exist_ok=True)
    marker = _restore_marker_for(target)
    if marker.exists() or marker.is_symlink():
        raise ChatBackupError(
            f"检测到未完成的恢复标记 {marker}，请人工介入恢复后再重试"
        )
    try:
        process_lock = acquire_instance_lock(target)
    except ChatDatabaseLocked as exc:
        raise ChatBackupError("Chat 服务正在运行，拒绝在线恢复") from exc
    except ChatDatabaseError as exc:
        raise ChatBackupError(str(exc)) from exc
    try:
        if target.is_symlink():
            raise ChatBackupError("拒绝 symlink 目标数据库路径")
        if target.exists():
            if not target.is_file():
                raise ChatBackupError("目标路径不是普通文件")
            try:
                existing_conn = connect_db(target, wal=False)
                try:
                    validate_database(existing_conn)
                finally:
                    existing_conn.close()
            except (sqlite3.DatabaseError, ChatDatabaseError, OSError) as exc:
                raise ChatBackupError("目标文件不是合法 Chat 数据库，拒绝覆盖") from exc
        fd, temp_name = tempfile.mkstemp(
            prefix=target.name + ".restore.", dir=str(target.parent)
        )
        os.close(fd)
        temp_path = Path(temp_name)
        moved_old: list[tuple[Path, Path]] = []
        replaced = False
        try:
            _copy_database(backup, temp_path)
            with closing(sqlite3.connect(str(temp_path), timeout=10)) as conn:
                conn.isolation_level = None
                _validate_chat_schema(conn)
                if not _integrity_ok(conn):
                    raise ChatBackupError("备份完整性校验失败")
                new_epoch = uuid.uuid4().hex
                now = int(time.time())
                conn.execute("BEGIN IMMEDIATE")
                try:
                    revoked_cursor = conn.execute(
                        "UPDATE chat_sessions SET revoked_at = ? WHERE revoked_at IS NULL",
                        (now,),
                    )
                    revoked_count = revoked_cursor.rowcount
                    consumed_cursor = conn.execute(
                        "UPDATE chat_identity_challenges "
                        "SET consumed_at = COALESCE(consumed_at, ?)",
                        (now,),
                    )
                    consumed_count = consumed_cursor.rowcount
                    epoch_cursor = conn.execute(
                        "UPDATE chat_runtime_state SET db_epoch = ?, updated_at = ? WHERE id = 1",
                        (new_epoch, now),
                    )
                    if epoch_cursor.rowcount != 1:
                        raise ChatBackupError("Chat 数据库缺少 runtime_state 记录")
                    conn.execute("COMMIT")
                except BaseException:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
                if not _integrity_ok(conn):
                    raise ChatBackupError("恢复事务提交后完整性校验失败")
                epoch_row = conn.execute(
                    "SELECT db_epoch FROM chat_runtime_state WHERE id=1"
                ).fetchone()
                if not epoch_row or epoch_row[0] != new_epoch:
                    raise ChatBackupError("恢复后 db_epoch 轮换校验失败")
                conn.execute("PRAGMA journal_mode=DELETE")
                conn.commit()
                _validate_chat_schema(conn)
            for suffix in ("-journal", "-wal", "-shm"):
                if Path(str(temp_path) + suffix).exists():
                    raise ChatBackupError(f"临时恢复库残留 {suffix}")
            _harden_temp_file(temp_path)
            # Durable crash marker MUST be on disk before the first rename.
            _write_restore_marker(marker, target)
            try:
                # Preserve the complete old target triple before replacing it.
                # The entire move/replace/fsync/final-validate sequence is one
                # protected unit so any failure restores every moved old file.
                backup_suffix = f".bak.{os.getpid()}.{uuid.uuid4().hex[:8]}"
                try:
                    for suffix in ("-journal", "-wal", "-shm", ""):
                        old_path = Path(str(target) + suffix)
                        if old_path.exists() or old_path.is_symlink():
                            saved = Path(str(old_path) + backup_suffix)
                            os.rename(old_path, saved)
                            moved_old.append((old_path, saved))
                    _fsync_dir(target.parent)
                    os.replace(temp_path, target)
                    replaced = True
                    _fsync_dir(target.parent)
                    with closing(sqlite3.connect(str(target), timeout=10)) as verify:
                        _validate_chat_schema(verify)
                        if not _integrity_ok(verify):
                            raise ChatBackupError("恢复落盘后完整性校验失败")
                        verify_epoch = verify.execute(
                            "SELECT db_epoch FROM chat_runtime_state WHERE id=1"
                        ).fetchone()
                        if not verify_epoch or verify_epoch[0] != new_epoch:
                            raise ChatBackupError("恢复落盘后 db_epoch 校验失败")
                except BaseException as exc:
                    rollback_error: Exception | None = None
                    try:
                        if replaced:
                            for suffix in ("", "-journal", "-wal", "-shm"):
                                Path(str(target) + suffix).unlink(missing_ok=True)
                        for old_path, saved in reversed(moved_old):
                            if saved.exists() or saved.is_symlink():
                                os.rename(saved, old_path)
                        _fsync_dir(target.parent)
                    except Exception as rb_exc:
                        rollback_error = rb_exc
                    if rollback_error is not None:
                        backup_paths = sorted(
                            set(
                                [str(saved) for _old, saved in moved_old]
                                + [
                                    str(path)
                                    for path in target.parent.glob(
                                        target.name + ".bak.*"
                                    )
                                ]
                            )
                        )
                        # Keep the crash marker in place for manual recovery.
                        raise ChatBackupError(
                            "恢复失败且回滚失败，已保留恢复标记等待人工介入；"
                            f"目标={target}；恢复标记={marker}；"
                            f"残留备份路径={backup_paths}；回滚错误={rollback_error}"
                        ) from exc
                    try:
                        _remove_restore_marker(marker)
                    except Exception as marker_exc:
                        backup_paths = sorted(
                            set(
                                [str(saved) for _old, saved in moved_old]
                                + [
                                    str(path)
                                    for path in target.parent.glob(
                                        target.name + ".bak.*"
                                    )
                                ]
                            )
                        )
                        raise ChatBackupError(
                            "恢复失败且原库已回滚，但恢复标记移除失败；"
                            f"目标={target}；恢复标记={marker}；"
                            f"备份路径={backup_paths}；错误={marker_exc}"
                        ) from marker_exc
                    raise
            except ChatBackupError:
                raise
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
            for _old_path, saved in moved_old:
                try:
                    saved.unlink(missing_ok=True)
                except OSError:
                    pass
            _remove_restore_marker(marker)
            _fsync_dir(target.parent)
            return {
                "backup": str(backup),
                "target": str(target),
                "db_epoch": new_epoch,
                "revoked_sessions": int(revoked_count if revoked_count > 0 else 0),
                "consumed_challenges": int(consumed_count if consumed_count > 0 else 0),
                "integrity": "ok",
            }
        except BaseException:
            _cleanup_sqlite_files(temp_path)
            raise
    finally:
        process_lock.release()


backup = backup_database
restore = restore_database


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Backup/restore online_chat.db")
    sub = parser.add_subparsers(dest="command", required=True)
    backup_parser = sub.add_parser("backup")
    backup_parser.add_argument("--db", required=True)
    backup_parser.add_argument("--out", required=True)
    restore_parser = sub.add_parser("restore")
    restore_parser.add_argument("--backup", required=True)
    restore_parser.add_argument("--target", required=True)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.command == "backup":
        result = backup_database(args.db, args.out)
    else:
        result = restore_database(args.backup, args.target)
    import json

    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
