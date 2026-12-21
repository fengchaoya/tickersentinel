#!/usr/bin/env python3
"""打包 TickerSentinel.app（docs/macos-app.md §5）。只用标准库，系统自带的 python3（3.9）就能跑。

    python3 packaging/macos/build.py                  # 编译外壳、组装 dist/app.noindex/TickerSentinel.app、临时签名
    python3 packaging/macos/build.py --dmg --smoke    # 另做 DMG、跑冒烟检查（发布用这个）
    python3 packaging/macos/build.py --skip-swift     # 不编译外壳：用已有的二进制，没有就放一个占位可执行文件
    python3 packaging/macos/build.py --update-lock    # 只重新生成 requirements.lock（升级依赖），然后退出
    python3 packaging/macos/build.py --clean          # 先删掉中间文件和旧的产物再构建（--clean-only：删完就退出）
    python3 packaging/macos/build.py --install        # 构建、冒烟，再换进 /Applications：正式盯盘在跑就先停、换完再启动（失败换回旧版本）

步骤：读版本（src/tickersentinel/__init__.py 的 __version__，唯一来源）→ swift build → 组装 .app（二进制、Info.plist、图标）
→ 放进 uv 管理的 CPython 3.12（python-build-standalone）、按 requirements.lock 装依赖、装内核 wheel → 精简、预编译 → 签名 → 冒烟
→ 换进 dist/ → DMG。组装、签名、冒烟都在 .build-app/stage/ 里做，全部通过才换进 dist/（中途失败不留半成品）。
需要：uv、Xcode 命令行工具（swift、codesign、sips、iconutil、hdiutil、plutil）。只做 Apple Silicon（arm64）。
中间文件在 packaging/macos/.build-app/，产物在 dist/（都不进 git）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Dict, Iterable, List, Optional

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
INIT_PY = ROOT / "src" / "tickersentinel" / "__init__.py"
LOCK = HERE / "requirements.lock"
WORK = HERE / ".build-app"
DIST = ROOT / "dist"
APP_NAME = "TickerSentinel"
# app 放在 .noindex 结尾的文件夹里：Spotlight 不收录，搜索时只出现装在 /Applications 的那个
# （放在 dist/ 下时搜得到两个，误开构建产物点“启动盯盘”会让正式服务指向这里，下次构建一换就起不来）
APP = DIST / "app.noindex" / f"{APP_NAME}.app"
LEGACY_APP = DIST / f"{APP_NAME}.app"  # 2026-12-18 以前的位置：构建、清理时顺手删掉
# 在这里组装、签名、冒烟，全部通过后才换进 dist/：中途失败不在 dist/ 留下半成品（旁边还是上一次成功构建的 app 和 DMG）
STAGE_APP = WORK / "stage" / f"{APP_NAME}.app"
BUNDLE_ID = "io.github.fengchaoya.tickersentinel"
PYTHON_VERSION = "3.12"
ARCH = "arm64"
DEV_PYTHON_ENV = "TSEN_DEV_PYTHON"  # --update-lock 的约束来源（开发环境的 python）；不设时见 dev_python()

# 内核 wheel 的源文件（拷到干净目录里构建，不在工作区留下 build/、*.egg-info）
WHEEL_SOURCES = ["pyproject.toml", "setup.py", "MANIFEST.in", "README.md", "LICENSE", ".env.example", "src", "config"]
EXAMPLE_FILES = ["settings.yaml", "assets.yaml", "env.example"]

# 精简：相对 Resources/python 的路径（存在才删）
PRUNE_PATHS = [
    "include", "share", "lib/pkgconfig",
    "lib/libpython3.12.dylib",  # python3.12 可执行文件是静态链接的，这个 dylib 只给嵌入用
    "lib/tcl9", "lib/tcl9.0", "lib/tk9.0", "lib/itcl4.3.5", "lib/thread3.0.4", "lib/libtcl9.0.dylib", "lib/libtcl9tk9.0.dylib",
    "lib/python3.12/test", "lib/python3.12/idlelib", "lib/python3.12/tkinter", "lib/python3.12/turtledemo",
    "lib/python3.12/ensurepip", "lib/python3.12/lib2to3", "lib/python3.12/turtle.py", "lib/python3.12/config-3.12-darwin",
    "lib/python3.12/site-packages/pip",
    "bin/idle3", "bin/idle3.12", "bin/pydoc3", "bin/pydoc3.12", "bin/2to3", "bin/2to3-3.12",
    "bin/pip", "bin/pip3", "bin/pip3.12", "bin/python3-config", "bin/python3.12-config",
]
PRUNE_GLOBS = [
    "lib/tcl*", "lib/tk*", "lib/itcl*", "lib/thread*", "lib/libtcl*", "lib/libtk*",  # 版本号变了也删得掉
    "lib/python3.12/lib-dynload/_tkinter*.so", "lib/python3.12/lib-dynload/_test*.so", "lib/python3.12/lib-dynload/_xxtestfuzz*.so",
    "lib/python3.12/site-packages/pip-*.dist-info",
]
PRUNE_DIR_NAMES = {"tests", "test", "__pycache__"}  # site-packages 里的测试目录（pandas/tests 一项约 12 MB）；__pycache__ 之后重新编译

MACHO_MAGICS = {b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe"}
FAT_MAGICS = {b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"}

SMOKE_IMPORTS = ["fastapi", "uvicorn", "lark_oapi", "yfinance", "pandas", "numpy", "exchange_calendars", "lxml.etree",
                 "tickersentinel.web.factory", "tickersentinel.app", "tickersentinel.cli"]


# ───────── 小工具 ─────────

class BuildError(RuntimeError):
    pass


def log(msg: str) -> None:
    print(msg, flush=True)


def run(cmd: List[str], *, cwd: Optional[Path] = None, env: Optional[Dict[str, str]] = None, capture: bool = False,
        check: bool = True) -> subprocess.CompletedProcess:
    shown = " ".join(str(c) for c in cmd)
    log(f"  $ {shown}")
    proc = subprocess.run([str(c) for c in cmd], cwd=str(cwd) if cwd else None, env=env, text=True,
                          stdout=subprocess.PIPE if capture else None, stderr=subprocess.PIPE if capture else None)
    if check and proc.returncode != 0:
        detail = ""
        if capture:
            detail = "\n" + ((proc.stdout or "") + (proc.stderr or "")).strip()[-4000:]
        raise BuildError(f"命令失败（退出码 {proc.returncode}）：{shown}{detail}")
    return proc


def need(tool: str) -> str:
    path = shutil.which(tool)
    if not path:
        hint = "brew install uv 或 https://docs.astral.sh/uv/" if tool == "uv" else "xcode-select --install"
        raise BuildError(f"找不到 {tool}（{hint}）")
    return path


def dir_size(path: Path) -> int:
    """按实际文件大小累计（不跟随符号链接）。"""
    if path.is_symlink() or path.is_file():
        return path.lstat().st_size
    total = 0
    for root, dirs, files in os.walk(path):
        for name in files + [d for d in dirs if os.path.islink(os.path.join(root, d))]:
            total += os.lstat(os.path.join(root, name)).st_size
    return total


def mb(n: int) -> str:
    return f"{n / 1024 / 1024:.1f} MB"


def clean_env(**extra: str) -> Dict[str, str]:
    """跑 uv、构建用的 python 时用：去掉会把别处的代码、配置带进来的环境变量。"""
    env = {k: v for k, v in os.environ.items()
           if not (k.startswith("PYTHON") or k.startswith("TICKERSENTINEL_") or k in ("VIRTUAL_ENV", "CONDA_PREFIX", "UV_PYTHON"))}
    env.update(PYTHONNOUSERSITE="1", PYTHONIOENCODING="utf-8")
    env.update(extra)
    return env


# 外壳调内核、LaunchAgent plist、~/.local/bin/tsen 都带的环境（Swift 的 KernelEnvironment.fixed，tests/test_build_script.py 核对两边一致）。
# 冒烟用它而不是 clean_env：app 自己的环境漏了哪一项（例如 PYTHONNOUSERSITE），冒烟要能测出来。
KERNEL_FIXED_ENV = {"PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
                    "PYTHONSAFEPATH": "1"}


def app_env(**extra: str) -> Dict[str, str]:
    """像外壳那样跑 app 里的 python：外壳去掉的变量（KernelEnvironment.forProcess）去掉，再加上固定的那几个——不另外清理别的。"""
    env = {k: v for k, v in os.environ.items()
           if not (k.startswith("TICKERSENTINEL_") or k in ("PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP", "VIRTUAL_ENV",
                                                            "PYTHONEXECUTABLE", "PYTHONUSERBASE"))}
    env.update(KERNEL_FIXED_ENV)
    env.update(extra)
    return env


class Timer:
    def __init__(self) -> None:
        self.steps: List[tuple] = []

    def step(self, name: str):
        timer = self

        class _Step:
            def __enter__(self_inner):
                log(f"\n▶ {name}")
                self_inner.t0 = time.monotonic()
                return self_inner

            def __exit__(self_inner, exc_type, exc, tb):
                dt = time.monotonic() - self_inner.t0
                timer.steps.append((name, dt, exc_type is None))
                log(f"  {'✓' if exc_type is None else '✗'} {name}：{dt:.1f} 秒")
                return False

        return _Step()

    def summary(self) -> None:
        log("\n各步耗时：")
        for name, dt, ok in self.steps:
            log(f"  {'✓' if ok else '✗'} {dt:7.1f} 秒  {name}")
        log(f"  合计 {sum(dt for _, dt, _ in self.steps):.1f} 秒")


# ───────── 版本 ─────────

def read_version(path: Path = INIT_PY) -> str:
    """src/tickersentinel/__init__.py 的 __version__（和 setuptools 的 attr: 一样只认字面量赋值）。"""
    text = path.read_text(encoding="utf-8")
    found = re.findall(r"""^__version__\s*=\s*["']([^"']+)["']\s*$""", text, flags=re.M)
    if len(found) != 1:
        raise BuildError(f"{path} 里要有且只有一行 __version__ = \"…\"")
    return found[0]


def bundle_version(version: str) -> str:
    """CFBundleShortVersionString / CFBundleVersion 只能是点分数字：0.3.0rc1 → 0.3.0（完整版本另存 TSKernelVersion）。"""
    m = re.match(r"\d+(?:\.\d+){0,2}", version)
    if not m:
        raise BuildError(f"版本号 {version!r} 开头不是数字")
    return m.group(0)


# ───────── 1. 外壳 ─────────

def swift_binary(skip_swift: bool) -> Path:
    package = HERE
    if not skip_swift:
        need("swift")
        if not (package / "Package.swift").is_file():
            raise BuildError(f"没有 {package / 'Package.swift'}（外壳还没写？可以先加 --skip-swift）")
        args = ["swift", "build", "-c", "release", "--arch", ARCH, "--package-path", str(package)]
        run(args)
        bin_dir = Path(run(args + ["--show-bin-path"], capture=True).stdout.strip().splitlines()[-1])
        binary = bin_dir / APP_NAME
        if not binary.is_file():
            raise BuildError(f"swift build 之后找不到 {binary}")
        return binary
    for candidate in (package / ".build" / f"{ARCH}-apple-macosx" / "release" / APP_NAME, package / ".build" / "release" / APP_NAME):
        if candidate.is_file():
            log(f"  --skip-swift：用已有的 {candidate}")
            return candidate
    return placeholder_binary()


def placeholder_binary() -> Path:
    """没有 Swift 外壳时放一个真正的 Mach-O 占位程序（签名、验证的路径和正式的一样）；没有 cc 就退回 shell 脚本。"""
    out_dir = WORK / "placeholder"
    out_dir.mkdir(parents=True, exist_ok=True)
    binary = out_dir / APP_NAME
    if shutil.which("cc"):
        src = out_dir / "main.c"
        src.write_text('#include <stdio.h>\nint main(void) {\n'
                       '  fputs("TickerSentinel：这是 build.py --skip-swift 放的占位程序，不是 Swift 外壳\\n", stderr);\n'
                       '  return 1;\n}\n', encoding="utf-8")
        run(["cc", "-arch", ARCH, "-mmacosx-version-min=14.0", "-O2", "-o", str(binary), str(src)])
    else:
        binary.write_text("#!/bin/sh\necho 'TickerSentinel 占位程序（build.py --skip-swift）' >&2\nexit 1\n", encoding="utf-8")
        binary.chmod(0o755)
    log(f"  --skip-swift：没有编译好的外壳，放占位程序 {binary}")
    return binary


# ───────── 2. 组装 ─────────

def write_info_plist(contents: Path, version: str) -> None:
    template = HERE / "Resources" / "Info.plist"
    with template.open("rb") as fh:
        info = plistlib.load(fh)
    short = bundle_version(version)
    info["CFBundleShortVersionString"] = short
    info["CFBundleVersion"] = short
    info["TSKernelVersion"] = version
    expected = {"CFBundleExecutable": APP_NAME, "CFBundleIdentifier": BUNDLE_ID, "CFBundleIconFile": "AppIcon",
                "LSMinimumSystemVersion": "14.0"}
    wrong = {k: info.get(k) for k, v in expected.items() if info.get(k) != v}
    if wrong or info.get("NSAppTransportSecurity", {}).get("NSAllowsLocalNetworking") is not True:
        raise BuildError(f"Info.plist 模板不对：{wrong or 'NSAppTransportSecurity.NSAllowsLocalNetworking 要是 true'}")
    out = contents / "Info.plist"
    with out.open("wb") as fh:
        plistlib.dump(info, fh, fmt=plistlib.FMT_XML)
    run(["plutil", "-lint", str(out)])
    (contents / "PkgInfo").write_text("APPL????", encoding="ascii")


def make_icns() -> Path:
    """make_icon.swift 画 1024 图 → sips 缩放出 iconset → iconutil。按脚本内容的哈希缓存。"""
    script = HERE / "make_icon.swift"
    digest = hashlib.sha256(script.read_bytes()).hexdigest()[:16]
    cache = WORK / "icon" / digest
    icns = cache / "AppIcon.icns"
    if icns.is_file():
        log(f"  图标没变，用缓存 {icns}")
        return icns
    for tool in ("swift", "sips", "iconutil"):
        need(tool)
    if cache.parent.exists():
        shutil.rmtree(cache.parent)
    iconset = cache / "AppIcon.iconset"
    iconset.mkdir(parents=True)
    master = cache / "icon-1024.png"
    run(["swift", str(script), str(master)])
    for base in (16, 32, 128, 256, 512):
        for scale in (1, 2):
            px = base * scale
            name = f"icon_{base}x{base}{'@2x' if scale == 2 else ''}.png"
            run(["sips", "-z", str(px), str(px), str(master), "--out", str(iconset / name)], capture=True)
    run(["iconutil", "-c", "icns", str(iconset), "-o", str(icns)])
    return icns


def assemble(binary: Path, version: str, app: Path = STAGE_APP) -> Path:
    if app.exists():
        shutil.rmtree(app)
    contents = app / "Contents"
    (contents / "MacOS").mkdir(parents=True)
    (contents / "Resources").mkdir(parents=True)
    shutil.copy2(binary, contents / "MacOS" / APP_NAME)
    os.chmod(contents / "MacOS" / APP_NAME, 0o755)
    write_info_plist(contents, version)
    shutil.copy2(make_icns(), contents / "Resources" / "AppIcon.icns")
    return contents


# ───────── 3. Python 运行时 ─────────

def managed_python_root() -> Path:
    """uv 管理的 CPython 3.12 的安装根目录（uv python find 给的是 bin/python3.12，可能经过 cpython-3.12-… 这个符号链接）。"""
    uv = need("uv")
    env = clean_env()
    run([uv, "python", "install", PYTHON_VERSION], env=env)  # 已装就什么都不做
    found = run([uv, "python", "find", "--managed-python", "--no-project", PYTHON_VERSION], env=env, capture=True,
                cwd=Path(tempfile.gettempdir())).stdout.strip().splitlines()[-1]
    exe = Path(os.path.realpath(found))
    root = exe.parent.parent
    if not (root / "bin").is_dir() or not (root / "lib" / f"python{PYTHON_VERSION}").is_dir():
        raise BuildError(f"{exe} 不像 uv 管理的 python-build-standalone（{root} 下没有 bin/ 和 lib/python{PYTHON_VERSION}/）")
    log(f"  uv 管理的 Python：{root}")
    return root


def copy_runtime(src: Path, dst: Path) -> None:
    shutil.copytree(src, dst, symlinks=True)
    for root, dirs, files in os.walk(dst):  # 有的文件是只读的：签名要改写它们
        for name in dirs + files:
            p = os.path.join(root, name)
            if not os.path.islink(p):
                mode = os.lstat(p).st_mode
                os.chmod(p, mode | 0o200)
    marker = dst / "lib" / f"python{PYTHON_VERSION}" / "EXTERNALLY-MANAGED"
    if marker.exists():
        marker.unlink()


def runtime_python(py_root: Path) -> Path:
    return py_root / "bin" / "python3"


def build_wheel(version: str) -> Path:
    """在干净的副本里 uv build --wheel（不在工作区留下 build/、*.egg-info，也不会把 build/lib 里的旧文件打进去）。"""
    uv = need("uv")
    src_copy = WORK / "wheel-src"
    out = WORK / "wheel"
    for d in (src_copy, out):
        if d.exists():
            shutil.rmtree(d)
    src_copy.mkdir(parents=True)
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.egg-info", ".DS_Store")
    for name in WHEEL_SOURCES:
        s = ROOT / name
        if s.is_dir():
            shutil.copytree(s, src_copy / name, ignore=ignore)
        elif s.is_file():
            shutil.copy2(s, src_copy / name)
        else:
            raise BuildError(f"打 wheel 要用的 {s} 不存在")
    run([uv, "build", "--wheel", "--out-dir", str(out), str(src_copy)], env=clean_env(), capture=True)
    wheels = sorted(out.glob("tickersentinel-*.whl"))
    if len(wheels) != 1:
        raise BuildError(f"uv build 之后 {out} 里应有一个 wheel：{[w.name for w in wheels]}")
    wheel = wheels[0]
    if not wheel.name.startswith(f"tickersentinel-{version}-"):
        raise BuildError(f"wheel 的版本和 __init__.py 不一致：{wheel.name} vs {version}")
    with zipfile.ZipFile(wheel) as zf:
        names = set(zf.namelist())
    missing = [f for f in EXAMPLE_FILES if f"tickersentinel/example_config/{f}" not in names]
    if missing or not any(n.startswith("tickersentinel/example_config/themes/") for n in names):
        raise BuildError(f"wheel 里缺示例配置：{missing or 'themes/'}（setup.py 的 build_py）")
    if not any(n.startswith("tickersentinel/web/templates/") for n in names):
        raise BuildError("wheel 里缺网页模板（pyproject 的 package-data）")
    log(f"  {wheel.name}：{len(names)} 个文件，含 example_config/ 与网页模板")
    return wheel


def install_packages(py: Path, wheel: Path) -> None:
    uv = need("uv")
    if not LOCK.is_file():
        raise BuildError(f"没有 {LOCK}：先运行 build.py --update-lock")
    env = clean_env()
    # --link-mode copy：签名会就地改写 .so，不能和 uv 缓存共用文件
    common = ["--python", str(py), "--link-mode", "copy", "--no-config"]  # 字节码之后统一编译（compile_bytecode）
    run([uv, "pip", "install", *common, "-r", str(LOCK)], env=env)
    run([uv, "pip", "install", *common, "--no-deps", "--reinstall-package", "tickersentinel", str(wheel)], env=env)
    run([uv, "pip", "check", "--python", str(py)], env=env)


RELOCATABLE_SHEBANG = '#!/bin/sh\n\'\'\'exec\' "$(dirname -- "$(realpath -- "$0")")"/python3 "$0" "$@"\n\' \'\'\'\n'


def fix_script_shebangs(py_root: Path) -> List[str]:
    """uv 往非虚拟环境的 bin/ 里装入口脚本（tsen、uvicorn……）时写的是构建机上的绝对路径（`#!<路径>/python3`，或
    `#!/bin/sh` + `'''exec' '<路径>/python3' "$0" "$@"` 这种跳板）：换成按脚本自身位置找 python3 的跳板，app 挪了也能用。
    外壳调内核一律用 `python3 -m tickersentinel`，这些脚本只是给手工排查用。"""
    fixed = []
    prefix = str(py_root)
    for script in sorted((py_root / "bin").iterdir()):
        if script.is_symlink() or not script.is_file():
            continue
        with script.open("rb") as fh:
            if fh.read(2) != b"#!":
                continue
        text = script.read_text(encoding="utf-8", errors="surrogateescape")
        lines = text.split("\n")
        if lines[0] == "#!/bin/sh" and len(lines) >= 3 and lines[1].startswith("'''exec'") and lines[2] == "' '''":
            header = 3  # 已经是跳板（uv / pip 在路径太长或带空格时这么写）
        elif "python" in lines[0]:
            header = 1
        else:
            continue
        if prefix in "\n".join(lines[:header]):
            script.write_text(RELOCATABLE_SHEBANG + "\n".join(lines[header:]), encoding="utf-8", errors="surrogateescape")
            fixed.append(script.name)
    left = [p.name for p in (py_root / "bin").iterdir()
            if p.is_file() and not p.is_symlink() and not is_macho(p) and prefix.encode() in p.read_bytes()]
    if left:
        raise BuildError(f"bin/ 里还有写死构建路径的脚本：{left}")
    return fixed


def prune(py_root: Path) -> List[tuple]:
    """删用不到的部分，返回 [(相对路径, 字节数)]。"""
    removed = []

    def drop(p: Path) -> None:
        if not (p.exists() or p.is_symlink()):
            return
        size = dir_size(p)
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p)
        else:
            p.unlink()
        removed.append((str(p.relative_to(py_root)), size))

    for rel in PRUNE_PATHS:
        drop(py_root / rel)
    for pattern in PRUNE_GLOBS:
        for p in sorted(py_root.glob(pattern)):
            drop(p)
    stdlib = py_root / "lib" / f"python{PYTHON_VERSION}"
    for root, dirs, _files in os.walk(stdlib):
        for d in list(dirs):
            if d in PRUNE_DIR_NAMES:
                p = Path(root) / d
                dirs.remove(d)
                drop(p)
    # 删掉的二进制留下的悬空链接（bin/idle3 → idle3.12 之类）
    for root, dirs, files in os.walk(py_root):
        for name in dirs + files:
            p = Path(root) / name
            if p.is_symlink() and not p.exists():
                drop(p)
    return removed


def compile_bytecode(py: Path, py_root: Path) -> None:
    """unchecked-hash：运行时不再按源文件 mtime 校验、不会往 app 里写新的 .pyc（否则签名封条被破坏）。"""
    lib = py_root / "lib" / f"python{PYTHON_VERSION}"
    proc = run([py, "-m", "compileall", "-q", "-f", "-j", "0", "--invalidation-mode", "unchecked-hash", str(lib)],
               env=clean_env(), capture=True, check=False)
    if proc.returncode != 0:
        # 少数第三方包带着故意写错的 .py（模板、测试样例）：列出来，不当成失败；冒烟检查会兜住真正的问题
        lines = [ln for ln in (proc.stdout + proc.stderr).splitlines() if ln.strip()]
        log(f"  compileall 有 {len(lines)} 行告警（不影响运行）：")
        for ln in lines[:20]:
            log(f"    {ln}")


def check_symlinks(root: Path) -> None:
    """codesign --strict 不接受指向包外的符号链接。"""
    bad = []
    for dirpath, dirs, files in os.walk(root):
        for name in dirs + files:
            p = Path(dirpath) / name
            if p.is_symlink():
                target = os.readlink(p)
                resolved = Path(os.path.realpath(p))
                if os.path.isabs(target) or not str(resolved).startswith(str(root.resolve())):
                    bad.append(f"{p} -> {target}")
    if bad:
        raise BuildError("app 里有指向包外的符号链接：\n" + "\n".join(bad[:20]))


def python_runtime(contents: Path) -> Path:
    src = managed_python_root()
    py_root = contents / "Resources" / "python"
    copy_runtime(src, py_root)
    before = dir_size(py_root)
    log(f"  拷进来的运行时：{mb(before)}")
    return py_root


# ───────── 4. 签名 ─────────

def is_macho(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            head = fh.read(8)
    except OSError:
        return False
    if head[:4] in MACHO_MAGICS:
        return True
    if head[:4] in FAT_MAGICS:
        # 0xcafebabe 也是 Java class 文件的魔数：fat 头的第二个字是架构数（很小），class 文件那里是版本号（≥ 45）
        return int.from_bytes(head[4:8], "big") < 20
    return False


def sign(app: Path) -> int:
    need("codesign")
    machos = []
    for dirpath, _dirs, files in os.walk(app):
        for name in files:
            p = Path(dirpath) / name
            if p.is_symlink():
                continue
            if p == app / "Contents" / "MacOS" / APP_NAME:
                continue  # 主程序随整个 .app 一起签
            if is_macho(p):
                machos.append(p)
    base = ["codesign", "--force", "--sign", "-", "--timestamp=none"]
    for i in range(0, len(machos), 200):
        chunk = machos[i:i + 200]
        proc = subprocess.run(base + [str(p) for p in chunk], text=True, capture_output=True)
        if proc.returncode != 0:
            raise BuildError(f"签名失败：{proc.stderr.strip()[-2000:]}")
    log(f"  签了 {len(machos)} 个内层 Mach-O")
    run(base + [str(app)])
    run(["codesign", "--verify", "--deep", "--strict", "--verbose=2", str(app)])
    return len(machos)


# ───────── 5. DMG ─────────

HDIUTIL_ATTEMPTS = 5
HDIUTIL_RETRY_DELAY = 8  # 秒


def dmg_path(version: str) -> Path:
    return DIST / f"{APP_NAME}-{version}-{ARCH}.dmg"


def hdiutil_create(cmd: List[str], out: Path, *, attempts: int = HDIUTIL_ATTEMPTS, delay: float = HDIUTIL_RETRY_DELAY) -> None:
    """hdiutil create 在 GitHub 的 macOS runner 上偶发 “Resource busy”（一般认为和后台安全扫描有关）：非 0 退出时删掉半截的镜像、
    等几秒重试，最多 attempts 次。"""
    for i in range(1, attempts + 1):
        proc = run(cmd, capture=True, check=False)
        if proc.returncode == 0:
            return
        detail = ((proc.stdout or "") + (proc.stderr or "")).strip()[-1000:]
        if out.exists():
            out.unlink()
        if i == attempts:
            raise BuildError(f"hdiutil create 失败 {attempts} 次（退出码 {proc.returncode}）：{detail}")
        log(f"  hdiutil create 失败（第 {i} 次，退出码 {proc.returncode}），{delay:g} 秒后重试：{detail.splitlines()[-1] if detail else ''}")
        time.sleep(delay)


def make_dmg(version: str, app: Path = APP) -> Path:
    """DMG 先写到 .build-app/ 里，校验通过才换到 dist/ 下的正式文件名：失败时 dist/ 里不留坏的或和 app 对不上的 DMG。"""
    need("hdiutil")
    dmg = dmg_path(version)
    partial = WORK / f"{dmg.stem}.partial.dmg"
    stage = WORK / "dmg"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    try:
        run(["ditto", str(app), str(stage / f"{APP_NAME}.app")])  # ditto 保留符号链接、扩展属性和签名
        os.symlink("/Applications", stage / "Applications")
        if partial.exists():
            partial.unlink()
        hdiutil_create(["hdiutil", "create", "-volname", f"{APP_NAME} {version}", "-srcfolder", str(stage), "-fs", "HFS+",
                        "-format", "UDZO", "-imagekey", "zlib-level=9", "-ov", str(partial)], partial)
        run(["hdiutil", "verify", str(partial)], capture=True)
        os.replace(partial, dmg)
    except BuildError:
        # dist/ 里的 app 已经是新的：同名的旧 DMG 和它对不上，删掉免得被当成这次的产物
        for p in (partial, dmg):
            if p.exists():
                p.unlink()
                log(f"  删掉 {p}")
        raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    return dmg


def publish_app(staged: Path = STAGE_APP, final: Path = APP) -> None:
    """组装、签名、冒烟都过了：换进 dist/（先删旧的再 rename，同一个卷上是原子的一步）。"""
    final.parent.mkdir(parents=True, exist_ok=True)
    if final.exists():
        shutil.rmtree(final)
    os.replace(staged, final)


def remove_legacy_app(legacy: Path = LEGACY_APP) -> None:
    """删掉旧位置（dist/ 下直接放）的构建产物：它会被 Spotlight 收录，和 /Applications 里的 app 一起出现在搜索里。"""
    if legacy.exists():
        shutil.rmtree(legacy)
        log(f"  删掉旧位置的构建产物 {legacy}")


# ───────── 6. 冒烟 ─────────

def smoke(app: Path, version: str) -> None:
    py = app / "Contents" / "Resources" / "python" / "bin" / "python3"
    if not py.is_file():
        raise BuildError(f"{py} 不存在：先构建")
    with tempfile.TemporaryDirectory(prefix="tsen-smoke-") as tmp:
        fake_home = Path(tmp) / "user"
        fake_home.mkdir()
        data_home = fake_home / "Library" / "Application Support" / "TickerSentinel"  # 不设 TICKERSENTINEL_HOME：走平台默认
        env = app_env(HOME=str(fake_home), TMPDIR=tmp + "/")
        env.pop("XDG_DATA_HOME", None)
        # 用户 site-packages（pip install --user 装的）和当前目录里同名的模块都不许遮住 app 自己的依赖：放两个一导入就抛错的假包
        poison = "raise ImportError('tsen-smoke: 加载了不该加载的模块')\n"
        user_site = fake_home / ".local" / "lib" / f"python{PYTHON_VERSION}" / "site-packages" / "yaml"
        user_site.mkdir(parents=True)
        (user_site / "__init__.py").write_text(poison, encoding="utf-8")
        mac_user_site = fake_home / "Library" / "Python" / PYTHON_VERSION / "lib" / "python" / "site-packages" / "yaml"
        mac_user_site.mkdir(parents=True)
        (mac_user_site / "__init__.py").write_text(poison, encoding="utf-8")
        (fake_home / "calendar.py").write_text(poison, encoding="utf-8")  # 工作目录（plist 的 WorkingDirectory = HOME）

        def tsen(*args: str, capture: bool = True) -> subprocess.CompletedProcess:
            return run([py, *args], cwd=fake_home, env=env, capture=capture)

        info = json.loads(tsen("-m", "tickersentinel.appinfo").stdout.strip().splitlines()[-1])
        log(f"    appinfo：{info}")
        if info.get("version") != version or info.get("initialized") is not False:
            raise BuildError(f"appinfo（初始化前）不对：version={info.get('version')} initialized={info.get('initialized')}")
        if Path(info["home"]).resolve() != data_home.resolve():
            raise BuildError(f"appinfo 的 home 应是 {data_home}：{info['home']}")
        log(tsen("-m", "tickersentinel", "init").stdout.rstrip())
        info = json.loads(tsen("-m", "tickersentinel.appinfo").stdout.strip().splitlines()[-1])
        if info.get("initialized") is not True or info.get("config_error"):
            raise BuildError(f"init 之后 appinfo 不对：{info}")
        env_file = data_home / ".env"
        if not env_file.is_file() or (env_file.stat().st_mode & 0o077):
            raise BuildError(f"{env_file} 不存在或权限不是 600")
        out = tsen("-m", "tickersentinel", "scope").stdout
        if "LITE" not in out:
            raise BuildError("tsen scope 的输出里没有示例持仓 LITE：\n" + out[-2000:])
        log(f"    tsen scope：读通示例配置（{len(out.splitlines())} 行）")
        code = ("import importlib, importlib.metadata as m, tickersentinel, tickersentinel.paths as p\n"
                f"mods = {SMOKE_IMPORTS!r}\n"
                "for name in mods: importlib.import_module(name)\n"
                "assert m.version('tickersentinel') == tickersentinel.__version__, (m.version('tickersentinel'), tickersentinel.__version__)\n"
                "assert not p.is_source_checkout()\n"
                "assert (p.example_config_dir() / 'settings.yaml').is_file()\n"
                "print('imports ok', tickersentinel.__version__, len(mods))\n")
        log("    " + tsen("-c", code).stdout.strip())
        # 挪个位置（路径里带空格）照样能用：python 可整体搬动、入口脚本不写死构建路径
        moved = Path(tmp) / "Moved Copy" / f"{APP_NAME}.app"
        run(["ditto", str(app), str(moved)])
        moved_py = moved / "Contents" / "Resources" / "python" / "bin"
        run([moved_py / "python3", "-c", "import sys, tickersentinel.app; print(sys.prefix)"], cwd=fake_home, env=env, capture=True)
        out = run([moved_py / "tsen", "scope"], cwd=fake_home, env=env, capture=True).stdout
        if "LITE" not in out:
            raise BuildError("挪了位置之后 bin/tsen scope 不对：\n" + out[-2000:])
        log("    挪到别处（路径带空格）后 python3 与 bin/tsen 照常运行")
    # 运行时不应往 app 里写任何东西（.pyc 之类）：签名封条还完好
    run(["codesign", "--verify", "--deep", "--strict", str(app)])
    log("    冒烟后签名仍完好（运行时没往 app 里写东西）")


# ───────── 7. 装进 /Applications（--install）─────────

INSTALL_DIR = Path("/Applications")
PRODUCTION_LABEL = f"{BUNDLE_ID}.monitor"
# 外壳认的调试用环境变量：--install 只动正式服务，终端里带着这些也一律去掉（不会装到测试 label 上、也不会用别的 python）
SHELL_OVERRIDE_ENV = ("TSEN_LAUNCHD_LABEL", "TSEN_PYTHON", "TSEN_CLI_DIR")
START_TIMEOUT = 120.0  # 启动后等 --cli status 报“运行中”（网页能连上、属于这个数据文件夹）的最长时间


class Installer:
    """把 src（刚打好、冒烟过的 app）换进 dest，并按原来的状态停 / 启盯盘服务。

    顺序：ditto 到 dest 旁边的临时名并校验签名 → 关掉开着的 app 窗口 → 服务在跑就用旧 app 的外壳 `--cli stop`（等卸载完）
    → 旧 app 改名成备份、临时名改成 dest（同一个卷上的 rename）→ 原来在跑就用新 app 的外壳 `--cli start`，等 `--cli status` 报运行中
    → 删备份。新版本起不来时停掉它、换回旧 app、再把旧服务启动起来。任何一步失败都不留下半个 app：dest 要么是旧的、要么是完整的新的。
    原来没在跑的服务只换 app、不启动。label / home 只给测试用：正式安装（build.py --install）一律正式 label、不带 --home。
    """

    def __init__(self, src: Path, dest: Path = INSTALL_DIR / f"{APP_NAME}.app", *, label: str = PRODUCTION_LABEL,
                 home: Optional[str] = None, runner=None, sleep=time.sleep, clock=time.monotonic,
                 start_timeout: float = START_TIMEOUT) -> None:
        self.src, self.dest, self.label, self.home = Path(src), Path(dest), label, home
        self.runner = runner or self._run
        self.sleep, self.clock, self.start_timeout = sleep, clock, start_timeout
        tag = f"{os.getpid()}"
        self.tmp = self.dest.parent / f".{self.dest.name}.installing-{tag}"
        self.backup = self.dest.parent / f".{self.dest.name}.previous-{tag}"

    # —— 外部命令（测试里换成假的）——
    @staticmethod
    def _run(cmd: List[str], env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
        return subprocess.run([str(c) for c in cmd], env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def shell_env(self) -> Dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in SHELL_OVERRIDE_ENV}
        if self.label != PRODUCTION_LABEL:
            env["TSEN_LAUNCHD_LABEL"] = self.label
        return env

    def cli(self, app: Path, command: str) -> subprocess.CompletedProcess:
        cmd = [app / "Contents" / "MacOS" / APP_NAME, "--cli", command]
        if self.home:
            cmd += ["--home", self.home]
        return self.runner(cmd, env=self.shell_env())

    def loaded(self) -> bool:
        return self.runner(["launchctl", "print", f"gui/{os.getuid()}/{self.label}"]).returncode == 0

    def gui_pids(self) -> List[int]:
        """开着的 app 窗口（dest 里的外壳、不带 --cli 的进程）。"""
        exe = str(self.dest / "Contents" / "MacOS" / APP_NAME)
        out = self.runner(["ps", "-axo", "pid=,args="]).stdout or ""
        pids = []
        for line in out.splitlines():
            pid, _, args = line.strip().partition(" ")
            if args.strip().startswith(exe) and "--cli" not in args and pid.isdigit():
                pids.append(int(pid))
        return pids

    def verify(self, app: Path) -> None:
        r = self.runner(["codesign", "--verify", "--deep", "--strict", app])
        if r.returncode != 0:
            raise BuildError(f"{app} 的签名校验不过：{(r.stderr or r.stdout or '').strip()[-500:]}")

    # —— 步骤 ——
    def stop(self, app: Path) -> None:
        r = self.cli(app, "stop")
        if r.returncode != 0 or self.loaded():
            raise BuildError(f"停止盯盘失败（{app.name} --cli stop 退出码 {r.returncode}）：{(r.stderr or r.stdout or '').strip()[-500:]}")
        log("  已停止盯盘")

    def start(self, app: Path) -> None:
        r = self.cli(app, "start")
        if r.returncode != 0:
            raise BuildError(f"启动盯盘失败（--cli start 退出码 {r.returncode}）：{(r.stderr or r.stdout or '').strip()[-500:]}")
        deadline = self.clock() + self.start_timeout
        while True:
            st = self.cli(app, "status")
            if st.returncode == 0:
                log("  盯盘已在运行")
                return
            if self.clock() >= deadline:
                raise BuildError(f"启动后 {self.start_timeout:.0f} 秒还没进入运行中：{(st.stdout or '').strip()[-500:]}")
            self.sleep(2)

    def quit_gui(self, pids: List[int]) -> None:
        for pid in pids:
            try:
                os.kill(pid, 15)
            except ProcessLookupError:
                pass
        deadline = self.clock() + 10
        while self.gui_pids() and self.clock() < deadline:
            self.sleep(0.5)

    def install(self) -> str:
        if not (self.src / "Contents" / "MacOS" / APP_NAME).is_file():
            raise BuildError(f"{self.src} 不是打好的 app：先构建")
        parent = self.dest.parent
        if not parent.is_dir() or not os.access(parent, os.W_OK):
            raise BuildError(f"{parent} 不存在或不可写")
        if not self.dest.exists() and any(parent.glob(f".{self.dest.name}.previous-*")):
            raise BuildError(f"{self.dest} 不在、旁边却有上次安装留下的备份（{parent}/.{self.dest.name}.previous-*）："
                             f"先手工把备份改回 {self.dest.name} 再装")
        for stale in list(parent.glob(f".{self.dest.name}.installing-*")) + (
                list(parent.glob(f".{self.dest.name}.previous-*")) if self.dest.exists() else []):
            shutil.rmtree(stale, ignore_errors=True)  # 上次中途被打断留下的临时副本 / 已经换好之后没删掉的备份
        self.verify(self.src)
        had_app = self.dest.exists()
        was_loaded = self.loaded()
        gui = self.gui_pids() if had_app else []
        stopped = swapped = False
        try:
            log(f"  拷到 {self.tmp}")
            r = self.runner(["ditto", self.src, self.tmp])
            if r.returncode != 0:
                raise BuildError(f"ditto 失败：{(r.stderr or '').strip()[-500:]}")
            self.verify(self.tmp)
            if gui:
                log(f"  关掉开着的 app 窗口（pid {', '.join(map(str, gui))}）")
                self.quit_gui(gui)
            if was_loaded:
                self.stop(self.dest if had_app else self.tmp)
                stopped = True
            if had_app:
                os.rename(self.dest, self.backup)
            try:
                os.rename(self.tmp, self.dest)
            except OSError:
                if had_app:
                    os.rename(self.backup, self.dest)
                raise
            swapped = True
            log(f"  已换进 {self.dest}")
            if was_loaded:
                try:
                    self.start(self.dest)
                except BuildError as exc:
                    self._rollback(had_app, exc)
            if had_app:
                shutil.rmtree(self.backup, ignore_errors=True)
        except BaseException:
            if stopped and not swapped and had_app:  # 停了服务、还没换成：旧 app 原样在 dest，把服务按原样起回来
                try:
                    self.start(self.dest)
                except BuildError as exc:
                    log(f"  ⚠️ 旧版本的盯盘也没起来：{exc}")
            raise
        finally:
            if self.tmp.exists():
                shutil.rmtree(self.tmp, ignore_errors=True)
            if gui:
                self.runner(["open", self.dest])
        if was_loaded:
            return f"已装好 {self.dest}，盯盘已用新版本重新启动"
        return f"已装好 {self.dest}。盯盘原来没在运行，没有启动（在 app 里点“启动盯盘”）"

    def _rollback(self, had_app: bool, cause: BuildError) -> None:
        log(f"  ✗ 新版本没起来：{cause}；换回旧版本")
        self.cli(self.dest, "stop")
        if not had_app:
            shutil.rmtree(self.dest, ignore_errors=True)
            raise BuildError(f"新版本没起来，已删掉（原来没有装过）：{cause}")
        os.rename(self.dest, self.tmp)  # finally 里删掉
        os.rename(self.backup, self.dest)
        try:
            self.start(self.dest)
        except BuildError as exc:
            raise BuildError(f"新版本没起来（{cause}），已换回旧版本，但旧版本的盯盘也没起来：{exc}") from exc
        raise BuildError(f"新版本没起来，已换回旧版本并重新启动盯盘：{cause}")


def git_state(root: Path = ROOT) -> Optional[str]:
    """--install 前的提醒：不在 dev 分支、或有没提交的改动时返回一句话（不拦）。"""
    try:
        branch = subprocess.run(["git", "-C", str(root), "rev-parse", "--abbrev-ref", "HEAD"], text=True,
                                capture_output=True).stdout.strip()
        dirty = subprocess.run(["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"], text=True,
                               capture_output=True).stdout.strip()
    except OSError:
        return None
    notes = []
    if branch and branch != "dev":
        notes.append(f"当前分支是 {branch}，不是 dev")
    if dirty:
        notes.append("有没提交的改动")
    return "；".join(notes) or None


# ───────── requirements.lock ─────────

def dev_python(root: Path = ROOT, env: Optional[Dict[str, str]] = None) -> Path:
    """开发环境的 python（--update-lock 按它装的版本生成锁）：环境变量 TSEN_DEV_PYTHON > 仓库根目录的 .venv/bin/python
    > 在 git worktree 里时，主检出的 .venv/bin/python（worktree 里没有 .venv，借用主检出的）。都没有时返回第一个候选（调用方报错）。"""
    env = os.environ if env is None else env
    if env.get(DEV_PYTHON_ENV):
        return Path(env[DEV_PYTHON_ENV]).expanduser()
    own = root / ".venv" / "bin" / "python"
    if own.exists():
        return own
    try:
        common = subprocess.run(["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                text=True, capture_output=True).stdout.strip()
    except OSError:
        common = ""
    if common and Path(common).name == ".git":
        main = Path(common).parent / ".venv" / "bin" / "python"
        if main.exists():
            return main
    return own


def update_lock() -> None:
    uv = need("uv")
    WORK.mkdir(parents=True, exist_ok=True)
    constraints = WORK / "dev-constraints.txt"
    dev_py = dev_python()
    if not dev_py.is_file():
        raise BuildError(f"没有开发环境 {dev_py}：约束取不到（日常运行、测试用的那一组版本）。"
                         f"先 uv venv && uv pip install -e \".[dev,web,feishu]\"，或用环境变量 {DEV_PYTHON_ENV} 指定 python")
    frozen = run([uv, "pip", "freeze", "--python", str(dev_py)], capture=True, env=clean_env()).stdout
    keep = [ln for ln in frozen.splitlines()
            if ln.strip() and not ln.startswith(("-e", "#")) and not re.match(r"(?i)tickersentinel\b", ln) and " @ file:" not in ln]
    constraints.write_text("\n".join(keep) + "\n", encoding="utf-8")
    out = WORK / "requirements.lock.new"
    cmd = [uv, "pip", "compile", "pyproject.toml", "--extra", "web", "--extra", "feishu", "--python-version", PYTHON_VERSION,
           "--python-platform", "aarch64-apple-darwin", "--constraint", str(constraints), "--no-header", "--no-annotate",
           "--no-config", "-o", str(out)]
    run(cmd, cwd=ROOT, env=clean_env(), capture=True)
    body = out.read_text(encoding="utf-8")
    header = (
        "# TickerSentinel.app 里那份 Python 环境的精确版本（docs/macos-app.md §5）。不要手改：\n"
        "#   python3 packaging/macos/build.py --update-lock\n"
        "# 它运行的是（在仓库根目录）：\n"
        "#   uv pip freeze --python <开发环境 .venv/bin/python>  （去掉 tickersentinel 自己和 editable 行）> constraints.txt\n"
        "#   uv pip compile pyproject.toml --extra web --extra feishu --python-version 3.12 \\\n"
        "#     --python-platform aarch64-apple-darwin --constraint constraints.txt --no-header --no-annotate\n"
        "# 用开发环境作约束：版本和作者日常运行、跑测试的组合一致。升级依赖 = 先升级开发环境并跑 pytest，\n"
        "# 再重新生成这个文件、跑 build.py --smoke。\n"
    )
    LOCK.write_text(header + body, encoding="utf-8")
    out.unlink()
    pins = [ln for ln in body.splitlines() if "==" in ln]
    log(f"  写好 {LOCK}（{len(pins)} 个包）")

    def norm(line: str) -> tuple:
        name, _, ver = line.strip().partition("==")
        return re.sub(r"[-_.]+", "-", name).lower(), ver.split(";")[0].strip()

    dev = dict(norm(ln) for ln in keep if "==" in ln)
    differ = [f"{n}=={v}（开发环境 {dev.get(n) or '没有'}）" for n, v in map(norm, pins) if dev.get(n) != v]
    if differ:
        log("  ⚠️ 这些包和开发环境的版本不一致（开发环境里没装，或约束不住）：\n    " + "\n    ".join(differ))
    else:
        log("  每个包都和开发环境的版本一致")
    for name in ("yfinance", "pandas", "numpy", "fastapi", "lark-oapi", "uvicorn", "pydantic", "exchange-calendars"):
        hit = [ln for ln in pins if ln.lower().startswith(name + "==")]
        log(f"    {hit[0] if hit else name + '：没有！'}")


# ───────── 清理 ─────────

def clean() -> None:
    for p in (WORK, APP, LEGACY_APP):
        if p.exists():
            shutil.rmtree(p)
            log(f"  删掉 {p}")
    for dmg in DIST.glob(f"{APP_NAME}-*.dmg") if DIST.exists() else []:
        dmg.unlink()
        log(f"  删掉 {dmg}")


# ───────── 主流程 ─────────

def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="打包 TickerSentinel.app（docs/macos-app.md §5）")
    parser.add_argument("--dmg", action="store_true", help=f"另做 dist/{APP_NAME}-<版本>-{ARCH}.dmg")
    parser.add_argument("--smoke", action="store_true", help="构建后用临时 HOME 跑 app 里的 python 做冒烟检查")
    parser.add_argument("--skip-swift", action="store_true", help="不编译外壳：用已有的二进制，没有就放占位程序")
    parser.add_argument("--update-lock", action="store_true", help="只重新生成 requirements.lock，然后退出")
    parser.add_argument("--clean", action="store_true", help="先删掉 .build-app/ 和旧的 .app / DMG 再构建")
    parser.add_argument("--clean-only", action="store_true", help="只清理，不构建")
    parser.add_argument("--smoke-only", action="store_true", help="不构建，只对已有的 dist/app.noindex/TickerSentinel.app 跑冒烟检查")
    parser.add_argument("--install", action="store_true",
                        help=f"冒烟通过后换进 {INSTALL_DIR}/{APP_NAME}.app：正式盯盘服务在跑就先停、换完再启动（新版本起不来时换回旧版本）；"
                             "隐含 --smoke；只在项目文件夹（不是 worktree）里用")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.install:
        args.smoke = True

    if sys.platform != "darwin":
        log("只能在 macOS 上打包")
        return 2
    if args.install and (ROOT / ".git").is_file():
        log(f"{ROOT} 是 git worktree：--install 换的是正式运行的 app，只在项目文件夹（dev 分支，改动已合回）里用")
        return 2
    if args.install and (note := git_state()):
        log(f"⚠️ {note}：装上去的就是这份工作区的代码")
    timer = Timer()
    try:
        version = read_version()
        log(f"TickerSentinel {version}（{ARCH}）")
        if args.clean or args.clean_only:
            with timer.step("清理"):
                clean()
            if args.clean_only:
                return 0
        if args.update_lock:
            with timer.step("生成 requirements.lock"):
                update_lock()
            timer.summary()
            return 0
        if args.smoke_only:
            with timer.step("冒烟检查"):
                smoke(APP, version)
            if args.install:
                with timer.step(f"安装到 {INSTALL_DIR}"):
                    log("  " + Installer(APP).install())
            timer.summary()
            return 0
        WORK.mkdir(parents=True, exist_ok=True)
        DIST.mkdir(parents=True, exist_ok=True)
        with timer.step("外壳（swift build）" if not args.skip_swift else "外壳（--skip-swift）"):
            binary = swift_binary(args.skip_swift)
        with timer.step("组装 .app（Info.plist、图标）"):
            contents = assemble(binary, version, STAGE_APP)
        with timer.step("内核 wheel（uv build）"):
            wheel = build_wheel(version)
        with timer.step("Python 运行时（拷贝 uv 管理的 CPython）"):
            py_root = python_runtime(contents)
            py = runtime_python(py_root)
        with timer.step("安装依赖（requirements.lock）与内核 wheel"):
            install_packages(py, wheel)
            fixed = fix_script_shebangs(py_root)
            if fixed:
                log(f"  入口脚本改成相对路径：{', '.join(fixed)}")
            full = dir_size(py_root)
            log(f"  装好依赖后：{mb(full)}")
        with timer.step("精简"):
            removed = prune(py_root)
            removed.sort(key=lambda x: -x[1])
            total = sum(s for _, s in removed)
            log(f"  删掉 {len(removed)} 项，共 {mb(total)}；最大的几项：")
            for rel, size in removed[:15]:
                log(f"    {mb(size):>9}  {rel}")
        with timer.step("预编译 .pyc（compileall）"):
            compile_bytecode(py, py_root)
            log(f"  运行时最终：{mb(dir_size(py_root))}（装好依赖后 {mb(full)}，精简掉 {mb(total)}）")
        with timer.step("临时签名（ad-hoc）"):
            check_symlinks(STAGE_APP)
            sign(STAGE_APP)
        # 先冒烟再出 DMG（冒烟不改 app，DMG 用同一个 app 做）：冒烟失败就不换掉 dist/ 里的 app、也不出 DMG
        if args.smoke:
            with timer.step("冒烟检查"):
                smoke(STAGE_APP, version)
        publish_app(STAGE_APP, APP)
        remove_legacy_app()
        dmg = None
        if args.dmg:
            with timer.step("DMG"):
                dmg = make_dmg(version, APP)
        if args.install:
            with timer.step(f"安装到 {INSTALL_DIR}"):
                log("  " + Installer(APP).install())
    except BuildError as exc:
        timer.summary()
        log(f"\n构建失败：{exc}")
        return 1
    timer.summary()
    log(f"\n{APP}：{mb(dir_size(APP))}")
    if dmg:
        log(f"{dmg}：{mb(dmg.stat().st_size)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
