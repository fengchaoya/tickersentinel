"""tsen run 的单实例保护（runlock.py）：同一个数据库第二个进程拿不到锁，退出后锁自动释放。"""

import os
import subprocess
import sys
import textwrap

import pytest

from tickersentinel.runlock import AlreadyRunning, is_locked, lock_path, single_instance

pytest.importorskip("fcntl")


def test_lock_path_is_next_to_database(tmp_path):
    assert lock_path(tmp_path / "x.sqlite3") == tmp_path / "x.sqlite3.run.lock"


def test_second_holder_is_refused_with_pid(tmp_path):
    path = lock_path(tmp_path / "data" / "db.sqlite3")
    with single_instance(path):
        assert path.read_text().strip() == str(os.getpid())
        # 另一个进程（flock 在同一进程里换个文件描述符也会冲突，但用子进程更接近真实情形）
        code = textwrap.dedent(f"""
            import sys
            from tickersentinel.runlock import AlreadyRunning, single_instance
            from pathlib import Path
            try:
                with single_instance(Path({str(path)!r})):
                    sys.exit(0)
            except AlreadyRunning as e:
                print(e.pid); sys.exit(3)
        """)
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env)
        assert r.returncode == 3 and r.stdout.strip() == str(os.getpid())
    with single_instance(path):  # 释放后可以再拿
        pass


def test_lock_released_when_holder_dies(tmp_path):
    """持有锁的进程被 kill -9 时不留下要手工删的锁。"""
    path = lock_path(tmp_path / "db.sqlite3")
    code = textwrap.dedent(f"""
        import os, time
        from pathlib import Path
        from tickersentinel.runlock import single_instance
        with single_instance(Path({str(path)!r})):
            print("locked", flush=True)
            time.sleep(60)
    """)
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, env=env)
    try:
        assert p.stdout.readline().strip() == "locked"
        with pytest.raises(AlreadyRunning):
            with single_instance(path):
                pass
    finally:
        p.kill()
        p.wait()
    with single_instance(path):
        pass


def test_is_locked_probe(tmp_path):
    """只读探测（tsen migrate、appinfo 用）：不存在 → False 且不创建；被持着 → True；放掉后 → False。"""
    path = lock_path(tmp_path / "db.sqlite3")
    assert not is_locked(path)
    assert not path.exists()
    with single_instance(path):
        assert is_locked(path)
        assert is_locked(path)  # 探测本身不占锁：连着探两次都对
    assert not is_locked(path)
    with single_instance(path):  # 探测之后照样拿得到
        pass


def test_is_locked_does_not_modify_file(tmp_path):
    path = lock_path(tmp_path / "db.sqlite3")
    path.write_text("4242\n")
    before = path.stat().st_mtime_ns
    assert not is_locked(path)
    assert path.read_text() == "4242\n" and path.stat().st_mtime_ns == before


def test_start_survives_concurrent_probe(tmp_path):
    """is_locked 探测时短暂持有共享锁：正好撞上的 tsen run 要重试，不能误报“已经在运行”（审查修复 2026-12-12）。"""
    import fcntl
    import threading

    path = lock_path(tmp_path / "db.sqlite3")
    path.write_text("999999\n")  # 上次运行留下的旧 pid
    probe = open(path)  # 模拟一个探测者：拿着共享锁，0.2 秒后才放
    fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
    timer = threading.Timer(0.2, lambda: fcntl.flock(probe, fcntl.LOCK_UN))
    timer.start()
    try:
        with single_instance(path):
            assert path.read_text().strip() == str(os.getpid())
    finally:
        timer.cancel()
        probe.close()


def test_real_holder_still_refused_after_retry(tmp_path, monkeypatch):
    """真的有进程一直持着独占锁：重试期满后照样拒绝，pid 是持有者写的那个。"""
    import fcntl
    import time

    from tickersentinel import runlock

    monkeypatch.setattr(runlock, "RETRY_SECONDS", 0.3)
    path = lock_path(tmp_path / "db.sqlite3")
    holder = open(path, "a+")
    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
    holder.write("4242\n")
    holder.flush()
    try:
        t0 = time.monotonic()
        with pytest.raises(AlreadyRunning) as e:
            with single_instance(path):
                pass
        assert e.value.pid == 4242 and time.monotonic() - t0 >= 0.3
    finally:
        holder.close()
