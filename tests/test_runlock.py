"""tsen run 的单实例保护（runlock.py）：同一个数据库第二个进程拿不到锁，退出后锁自动释放。"""

import os
import subprocess
import sys
import textwrap

import pytest

from tickersentinel.runlock import AlreadyRunning, lock_path, single_instance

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
