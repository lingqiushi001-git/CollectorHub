"""运行时基础设施：时区统一、抗 OneDrive 占用的原子写入、跨平台节点互斥锁。"""

from __future__ import annotations

import errno
import json
import os
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def resolve_tz(tz_name: str) -> tzinfo:
    """解析 IANA 时区名；Windows 缺少 tzdata 时对 Asia/Shanghai 提供 UTC+8 兜底。"""
    name = (tz_name or "Asia/Shanghai").strip()
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        if name == "Asia/Shanghai":
            return timezone(timedelta(hours=8))
        return timezone.utc


def now_local(tz_name: str) -> datetime:
    return datetime.now(resolve_tz(tz_name))


def to_local(dt: datetime, tz_name: str) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(resolve_tz(tz_name))


def iso_week_key(dt: datetime) -> str:
    return dt.strftime("%G-W%V")


_FSYNC_UNSUPPORTED_ERRNOS = {
    errno.EINVAL,
    errno.EBADF,
    errno.EROFS,
    getattr(errno, "ENOTSUP", -1),
    getattr(errno, "EOPNOTSUPP", -1),
    getattr(errno, "ENOSYS", -1),
}


def _fsync_fd(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno in _FSYNC_UNSUPPORTED_ERRNOS:
            return
        raise


def atomic_write_text(path: Path, content: str, *, retries: int = 4) -> None:
    """使用唯一临时文件名原子替换，并在 OneDrive 短暂锁定时进行指数退避重试。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            _fsync_fd(fh.fileno())
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    delays = (0.05, 0.1, 0.2, 0.4)
    attempt = 0
    while True:
        try:
            tmp.replace(path)
            return
        except (PermissionError, OSError):
            if attempt >= retries:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            wait_sec = delays[min(attempt, len(delays) - 1)]
            time.sleep(wait_sec)
            attempt += 1


def append_jsonl_durable(path: Path, record: Any) -> None:
    """追加 JSONL 并补全异常中断残留的尾部换行，刷盘保证持久化。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    with path.open("ab+") as fh:
        fh.seek(0, os.SEEK_END)
        if fh.tell() > 0:
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                fh.seek(0, os.SEEK_END)
                fh.write(b"\n")
            else:
                fh.seek(0, os.SEEK_END)
        fh.write(line)
        fh.flush()
        _fsync_fd(fh.fileno())


def atomic_write_json(path: Path, payload: Any, *, retries: int = 4) -> None:
    content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(path, content, retries=retries)


_LOCK_CONTENTION_ERRNOS = {
    errno.EAGAIN,
    errno.EWOULDBLOCK,
}
if sys.platform.startswith("win"):
    _LOCK_CONTENTION_ERRNOS |= {errno.EACCES, errno.EDEADLK}


class LockBusyError(RuntimeError):
    """节点已有正在执行的运行锁。"""


class NodeRunLock:
    """跨平台非阻塞节点级文件互斥锁。"""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fd: Optional[int] = None

    def __enter__(self) -> "NodeRunLock":
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if sys.platform.startswith("win"):
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            try:
                os.close(fd)
            except OSError:
                pass
            if exc.errno in _LOCK_CONTENTION_ERRNOS:
                raise LockBusyError(f"节点互斥锁已被占用: {self.lock_path}") from exc
            raise
        self._fd = fd
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        # 重试 3 次释放锁，避免锁泄露
        try:
            for attempt in range(3):
                try:
                    if sys.platform.startswith("win"):
                        import msvcrt

                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_UN)
                    break  # 成功则退出重试循环
                except OSError as exc:
                    if attempt == 2:  # 最后一次失败则记录警告
                        print(f"警告：释放节点锁失败: {exc}", file=sys.stderr)
                    else:
                        time.sleep(0.05)  # 重试前短暂等待
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
