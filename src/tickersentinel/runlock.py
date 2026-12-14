"""tsen run 的单实例保护：同一个数据库只允许一个常驻进程。

两个 tsen run 的冷却状态互不知道，alerts 表也没有唯一约束：每条异动会各推一遍、各归因一遍、各入库一行（决策 7 的数据集里
出现重复样本），飞书长连接上同一个提问也可能被回答两次。所以启动时在数据库旁边用 flock 锁一个文件：进程退出（含崩溃、
kill -9）时操作系统自动释放，不会留下要手工删除的“僵尸锁”。不同的数据库（例如 worktree 里 tsen sandbox 拷的那一份）各锁各的。
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows：没有 flock，不做保护
    fcntl = None  # type: ignore[assignment]

log = logging.getLogger(__name__)
# 拿不到锁时重试多久再判定“已在运行”：is_locked 探测（appinfo、migrate）会短暂持有共享锁（几十微秒），正好撞上时不能误报
RETRY_SECONDS = 1.0
RETRY_INTERVAL = 0.05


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


def is_locked(path: Path) -> bool:
    """有进程（tsen run）持着这个锁文件时返回 True。只读探测：不创建、不改写锁文件（tsen migrate 只读源目录、appinfo 只看状态）。

    和 single_instance 一样用 flock：同一个文件新开一个描述符试着加锁，拿得到就立刻放掉。不支持 flock 的系统一律当作没在运行。
    探测时会短暂持有共享锁：这一瞬间启动的 tsen run 拿不到独占锁，所以 single_instance 会重试 RETRY_SECONDS 再判定。
    """
    if fcntl is None:
        return False
    try:
        f = open(path)  # 只读打开；下面 finally 里关
    except OSError:  # 不存在（从没运行过）或读不了
        return False
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)  # 共享锁：和别的探测者不冲突，和 tsen run 的独占锁冲突
        except BlockingIOError:
            return True
        except OSError:
            return False
        fcntl.flock(f, fcntl.LOCK_UN)
        return False
    finally:
        f.close()


@contextmanager
def single_instance(path: Path) -> Iterator[None]:
    """拿到锁才进入；已有进程持有时抛 AlreadyRunning（带对方的 pid）。拿不到时先每 RETRY_INTERVAL 秒重试，
    RETRY_SECONDS 内都拿不到才算有进程在运行（is_locked 的探测只占几十微秒，不能让它把正在启动的 tsen run 挤掉）。"""
    if fcntl is None:
        log.warning("这个系统不支持 flock：不检查是否已有 tsen run 在运行")
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+")
    try:
        deadline = time.monotonic() + RETRY_SECONDS
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise AlreadyRunning(path, _read_pid(path)) from None
                time.sleep(RETRY_INTERVAL)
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
