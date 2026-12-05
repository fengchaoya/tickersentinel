"""tsen run 的单实例保护：同一个数据库只允许一个常驻进程。

两个 tsen run 的冷却状态互不知道，alerts 表也没有唯一约束：每条异动会各推一遍、各归因一遍、各入库一行（决策 7 的数据集里
出现重复样本），飞书长连接上同一个提问也可能被回答两次。所以启动时在数据库旁边用 flock 锁一个文件：进程退出（含崩溃、
kill -9）时操作系统自动释放，不会留下要手工删除的“僵尸锁”。不同的数据库（例如 worktree 里 tsen sandbox 拷的那一份）各锁各的。
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows：没有 flock，不做保护
    fcntl = None  # type: ignore[assignment]

log = logging.getLogger(__name__)


class AlreadyRunning(RuntimeError):
    def __init__(self, path: Path, pid: int | None):
        self.path, self.pid = path, pid
        who = f"（pid {pid}）" if pid else ""
        super().__init__(f"tsen run 已经在运行{who}，用的是同一个数据库：先停掉那个进程再启动（锁文件 {path}）")


def lock_path(db_path: Path) -> Path:
    """锁文件放在数据库旁边：data/tickersentinel.sqlite3 → data/tickersentinel.sqlite3.run.lock。"""
    return db_path.with_name(db_path.name + ".run.lock")


def _read_pid(path: Path) -> int | None:
    try:
        return int(path.read_text().strip().split()[0])
    except (OSError, ValueError, IndexError):
        return None


@contextmanager
def single_instance(path: Path) -> Iterator[None]:
    """拿到锁才进入；已有进程持有时抛 AlreadyRunning（带对方的 pid）。"""
    if fcntl is None:
        log.warning("这个系统不支持 flock：不检查是否已有 tsen run 在运行")
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+")
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AlreadyRunning(path, _read_pid(path)) from None
        f.seek(0)
        f.truncate()
        f.write(f"{os.getpid()}\n")
        f.flush()
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)
    finally:
        f.close()
