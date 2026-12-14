"""packaging/macos/requirements.lock 要满足 pyproject 声明的依赖（主依赖 + app 要的 web、feishu 两个 extra）。

build.py 用 --no-deps 装内核 wheel，再跑 `uv pip check`；但 pip check 只按不带 extra 的环境求值，带 `extra == "web"` 标记的
要求会被跳过：web / feishu 里新增或提高下限的依赖忘了 `build.py --update-lock` 时，构建照样通过，打出的 app 到那条路径才
ImportError。这里逐条核对（只读文本文件，CI 的 Linux 上也能跑；packaging 是 pytest 的依赖，一定装着）。
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from packaging.markers import Marker
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "packaging" / "macos" / "requirements.lock"
APP_EXTRAS = ("web", "feishu")  # build.py update_lock 的 --extra
# app 里的 Python：uv 管理的 CPython 3.12、Apple Silicon（build.py 的 PYTHON_VERSION / ARCH）
APP_MARKER_ENV = {
    "python_version": "3.12", "python_full_version": "3.12.0", "implementation_name": "cpython",
    "platform_python_implementation": "CPython", "sys_platform": "darwin", "platform_system": "Darwin",
    "platform_machine": "arm64", "os_name": "posix", "platform_release": "", "platform_version": "", "implementation_version": "3.12.0",
}


def _lock_pins(text: str) -> dict[str, tuple[Version, Marker | None]]:
    pins: dict[str, tuple[Version, Marker | None]] = {}
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        req = Requirement(line)
        specs = list(req.specifier)
        assert len(specs) == 1 and specs[0].operator == "==", f"lock 里每行都应是精确版本：{raw}"
        pins[canonicalize_name(req.name)] = (Version(specs[0].version), req.marker)
    return pins


def _applies(marker: Marker | None, extra: str = "") -> bool:
    return marker is None or marker.evaluate({**APP_MARKER_ENV, "extra": extra})


def _project_requirements() -> list[tuple[str, Requirement]]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    reqs = [("", Requirement(r)) for r in project["dependencies"]]
    for extra in APP_EXTRAS:
        reqs += [(extra, Requirement(r)) for r in project["optional-dependencies"][extra]]
    return reqs


def _unsatisfied(pins: dict[str, tuple[Version, Marker | None]], reqs: list[tuple[str, Requirement]]) -> list[str]:
    problems = []
    for extra, req in reqs:
        if not _applies(req.marker, extra):
            continue
        name = canonicalize_name(req.name)
        where = f"[{extra}] " if extra else ""
        if name not in pins or not _applies(pins[name][1]):
            problems.append(f"{where}{req}：lock 里没有 {name}")
        elif not req.specifier.contains(pins[name][0], prereleases=True):
            problems.append(f"{where}{req}：lock 里是 {pins[name][0]}")
    return problems


def test_lock_satisfies_pyproject_and_app_extras():
    pins = _lock_pins(LOCK.read_text(encoding="utf-8"))
    assert len(pins) > 30  # 解析到了东西
    problems = _unsatisfied(pins, _project_requirements())
    assert not problems, "requirements.lock 和 pyproject 对不上，运行 python3 packaging/macos/build.py --update-lock：\n" + "\n".join(problems)


def test_checker_catches_missing_and_too_old_pins():
    """核对本身管用：漏进锁的新依赖、低于下限的版本都报出来；标记不适用于 app 平台的跳过。"""
    pins = _lock_pins("jinja2==3.1.6\nfastapi==0.162.0\n")
    reqs = [("web", Requirement("jinja2>=3.2")), ("web", Requirement("sse-starlette>=2")), ("web", Requirement("fastapi>=0.115")),
            ("", Requirement("pywin32>=300; sys_platform == 'win32'"))]
    problems = _unsatisfied(pins, reqs)
    assert len(problems) == 2
    assert any("jinja2" in p and "3.1.6" in p for p in problems)
    assert any("sse-starlette" in p for p in problems)


def test_lock_lists_every_app_extra():
    """build.py 生成锁时带的 extra 和这里核对的一致。"""
    text = (ROOT / "packaging" / "macos" / "build.py").read_text(encoding="utf-8")
    extras = re.findall(r'"--extra", "([a-z]+)"', text)
    assert sorted(extras) == sorted(APP_EXTRAS)
