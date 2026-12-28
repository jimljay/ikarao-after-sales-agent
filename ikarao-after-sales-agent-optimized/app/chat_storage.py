"""Independent storage guard for the standalone Online Chat database.

Deliberately does not import ``app.storage_budget`` (which owns the mail
attachment cache) so cleanup or quota logic can never cross-contaminate the
two data stores.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import time
from typing import Mapping

from app.chat_config import ChatConfig, ChatConfigError, parse_bool

MIB = 1024 ** 2
GIB = 1024 ** 3


@dataclass(frozen=True)
class StorageSnapshot:
    state: str  # normal | warning | high | critical | full
    level: str  # normal | warning | high | critical
    code: str
    http_status: int | None
    write_allowed: bool
    read_allowed: bool
    used_bytes: int
    db_bytes: int
    wal_bytes: int
    shm_bytes: int
    incoming_bytes: int
    quota_bytes: int
    free_bytes: int
    total_bytes: int
    used_percent: float
    wal_growth: bool
    quota_exceeded: bool
    disk_critical: bool
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "state": self.state,
            "level": self.level,
            "code": self.code,
            "http_status": self.http_status,
            "write_allowed": self.write_allowed,
            "read_allowed": self.read_allowed,
            "used_bytes": self.used_bytes,
            "db_bytes": self.db_bytes,
            "wal_bytes": self.wal_bytes,
            "shm_bytes": self.shm_bytes,
            "incoming_bytes": self.incoming_bytes,
            "quota_bytes": self.quota_bytes,
            "free_bytes": self.free_bytes,
            "total_bytes": self.total_bytes,
            "used_percent": self.used_percent,
            "wal_growth": self.wal_growth,
            "quota_exceeded": self.quota_exceeded,
            "disk_critical": self.disk_critical,
            "reason": self.reason,
        }


def _file_size(path: Path) -> int:
    try:
        if path.is_symlink():
            return 0
        return path.stat().st_size if path.is_file() else 0
    except OSError:
        return 0


def _setting_from_env(env: Mapping[str, str] | None, name: str, default: int) -> int:
    values = os.environ if env is None else env
    raw = values.get(name)
    if raw in (None, ""):
        return default
    try:
        return max(0, int(str(raw).strip()))
    except (TypeError, ValueError):
        return default


def db_size_bytes(db_path: str | os.PathLike, incoming: int = 0) -> dict:
    path = Path(db_path)
    db = _file_size(path)
    wal = _file_size(Path(str(path) + "-wal"))
    shm = _file_size(Path(str(path) + "-shm"))
    return {
        "db_bytes": db,
        "wal_bytes": wal,
        "shm_bytes": shm,
        "incoming_bytes": max(0, int(incoming)),
        "total_bytes": db + wal + shm + max(0, int(incoming)),
    }


def storage_snapshot(
    db_path: str | os.PathLike,
    *,
    incoming: int = 0,
    config: ChatConfig | None = None,
    env: Mapping[str, str] | None = None,
    disk_usage=None,
) -> StorageSnapshot:
    """Evaluate disk and DB quota state for a prospective write.

    ``disk_usage`` is injectable for deterministic threshold tests.
    """
    path = Path(db_path)
    if config is not None:
        quota = config.db_quota_bytes
        min_free = config.disk_min_free_bytes
        critical_free = config.disk_critical_free_bytes
        wal_max = config.wal_max_bytes
        warning_pct = config.disk_warning_percent
        high_pct = config.disk_high_percent
        critical_pct = config.disk_critical_percent
    else:
        values = os.environ if env is None else env
        quota = _setting_from_env(values, "CHAT_DB_QUOTA_BYTES", 2 * GIB)
        min_free = _setting_from_env(values, "CHAT_DISK_MIN_FREE_BYTES", 3 * GIB)
        critical_free = _setting_from_env(values, "CHAT_DISK_CRITICAL_FREE_BYTES", int(2.5 * GIB))
        wal_max = _setting_from_env(values, "CHAT_WAL_MAX_BYTES", 64 * MIB)

        def _pct(name: str, default: float) -> float:
            raw = values.get(name)
            if raw in (None, ""):
                return default
            try:
                return float(str(raw).strip())
            except ValueError:
                return default

        warning_pct = _pct("CHAT_DISK_WARNING_PERCENT", 70.0)
        high_pct = _pct("CHAT_DISK_HIGH_PERCENT", 80.0)
        critical_pct = _pct("CHAT_DISK_CRITICAL_PERCENT", 90.0)

    sizes = db_size_bytes(path, incoming)
    total = sizes["total_bytes"]
    query_path = path if path.exists() else (path.parent if path.parent.exists() else Path("."))
    usage = disk_usage(query_path) if callable(disk_usage) else shutil.disk_usage(query_path)
    try:
        total_bytes = int(usage.total)
        free_bytes_raw = int(usage.free)
    except AttributeError:
        # Allow tuples (total, used, free) like shutil.disk_usage.
        total_bytes = int(usage[0])
        free_bytes_raw = int(usage[2])
    incoming_int = sizes["incoming_bytes"]
    projected_free = max(0, free_bytes_raw - incoming_int)
    denom = max(1, total_bytes)
    used_pct = (total_bytes - free_bytes_raw + incoming_int) * 100.0 / denom

    disk_critical = bool(
        used_pct >= critical_pct or projected_free <= critical_free
    )
    if disk_critical:
        level = "critical"
    elif used_pct >= high_pct or projected_free <= min_free:
        level = "high"
    elif used_pct >= warning_pct:
        level = "warning"
    else:
        level = "normal"

    quota_exceeded = total > quota
    wal_growth = sizes["wal_bytes"] > wal_max

    if disk_critical:
        reason = "disk_critical"
        return StorageSnapshot(
            state="critical",
            level="critical",
            code="CHAT_STORAGE_CRITICAL",
            http_status=503,
            write_allowed=False,
            read_allowed=True,
            used_bytes=total,
            quota_bytes=quota,
            free_bytes=projected_free,
            total_bytes=total_bytes,
            used_percent=round(used_pct, 2),
            wal_growth=wal_growth,
            quota_exceeded=quota_exceeded,
            disk_critical=True,
            reason=reason,
            db_bytes=sizes["db_bytes"],
            wal_bytes=sizes["wal_bytes"],
            shm_bytes=sizes["shm_bytes"],
            incoming_bytes=sizes["incoming_bytes"],
        )
    if quota_exceeded:
        reason = "db_quota_exceeded"
        return StorageSnapshot(
            state="full",
            level="full",
            code="CHAT_STORAGE_FULL",
            http_status=507,
            write_allowed=False,
            read_allowed=True,
            used_bytes=total,
            quota_bytes=quota,
            free_bytes=projected_free,
            total_bytes=total_bytes,
            used_percent=round(used_pct, 2),
            wal_growth=wal_growth,
            quota_exceeded=True,
            disk_critical=False,
            reason=reason,
            db_bytes=sizes["db_bytes"],
            wal_bytes=sizes["wal_bytes"],
            shm_bytes=sizes["shm_bytes"],
            incoming_bytes=sizes["incoming_bytes"],
        )
    code = "CHAT_WAL_GROWTH" if wal_growth else ""
    return StorageSnapshot(
        state=level,
        level=level,
        code=code,
        http_status=None,
        write_allowed=True,
        read_allowed=True,
        used_bytes=total,
        quota_bytes=quota,
        free_bytes=projected_free,
        total_bytes=total_bytes,
        used_percent=round(used_pct, 2),
        wal_growth=wal_growth,
        quota_exceeded=False,
        disk_critical=False,
        reason="wal_growth" if wal_growth else "",
        db_bytes=sizes["db_bytes"],
        wal_bytes=sizes["wal_bytes"],
        shm_bytes=sizes["shm_bytes"],
        incoming_bytes=sizes["incoming_bytes"],
    )


def check_storage(
    db_path: str | os.PathLike,
    *,
    incoming: int = 0,
    config: ChatConfig | None = None,
    env: Mapping[str, str] | None = None,
    disk_usage=None,
) -> StorageSnapshot:
    return storage_snapshot(
        db_path,
        incoming=incoming,
        config=config,
        env=env,
        disk_usage=disk_usage,
    )


def current_storage_state(
    db_path: str | os.PathLike,
    *,
    config: ChatConfig | None = None,
    env: Mapping[str, str] | None = None,
    disk_usage=None,
) -> StorageSnapshot:
    return storage_snapshot(db_path, incoming=0, config=config, env=env, disk_usage=disk_usage)
