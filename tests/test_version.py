"""版本号只有一个来源：src/tickersentinel/__init__.py 的 __version__（docs/macos-app.md §1）。

pyproject.toml 用 [tool.setuptools.dynamic] 取它；build.py 也从这个文件读，写进 Info.plist 和 DMG 的文件名。
安装出来的元数据（importlib.metadata）是否一致：editable 安装的元数据只在安装时写一次（改了 __version__ 不重装就是旧的；
在 worktree 里借用主仓库的 .venv 时还是主目录那份），所以这里只在非 editable 安装时比较；wheel 里的元数据由
packaging/macos/build.py 装进 app 后核对。
"""

from __future__ import annotations

import ast
import json
import re
import tomllib
from importlib import metadata
from pathlib import Path

import tickersentinel

ROOT = Path(__file__).resolve().parents[1]
INIT = ROOT / "src" / "tickersentinel" / "__init__.py"


def _static_version(path: Path) -> str:
    """和 setuptools 的 attr: 一样静态解析：找模块顶层的 `__version__ = "<字面量>"`，不 import。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = [node.value.value for node in tree.body
             if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
             and any(isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets)]
    assert len(found) == 1, f"{path} 里要有且只有一行 __version__ = \"…\""
    return found[0]


def test_pyproject_takes_version_from_package():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "version" not in project["project"], "pyproject.toml 不要再写死 version"
    assert "version" in project["project"]["dynamic"]
    assert project["tool"]["setuptools"]["dynamic"]["version"] == {"attr": "tickersentinel.__version__"}


def test_version_is_a_static_literal():
    version = _static_version(INIT)
    assert version == tickersentinel.__version__
    assert re.fullmatch(r"\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?(?:\.post\d+)?(?:\.dev\d+)?", version), version


def test_build_script_reads_the_same_version():
    """build.py 用正则读同一个文件（它只用标准库、可能跑在系统自带的 python3 3.9 上）。"""
    import importlib.util

    spec = importlib.util.spec_from_file_location("tsen_build", ROOT / "packaging" / "macos" / "build.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.read_version(INIT) == tickersentinel.__version__


def test_installed_metadata_matches_when_not_editable():
    try:
        dist = metadata.distribution("tickersentinel")
    except metadata.PackageNotFoundError:
        return  # 只靠 pythonpath = ["src"] 跑测试、没有安装：没有元数据可比
    raw = dist.read_text("direct_url.json")
    editable = bool(raw and json.loads(raw).get("dir_info", {}).get("editable"))
    if not editable:
        assert dist.version == tickersentinel.__version__
    else:
        assert dist.version  # editable 的元数据可能是旧的（见模块说明）：只确认读得出来
