"""配置修复页（/setup/repair）的数据：配置读不通时也能用（不依赖 Settings）。

- diagnose：整套加载一次（和 tsen run 一样的 settings.yaml + assets.yaml + themes/），读不通时给 appinfo 同款的一行说明、
  完整的逐条报错，并猜出是哪个文件（YAML 语法错 / pydantic 的 loc / 报错里带的路径）。
- read_file / validate / save：直接编辑 settings.yaml、assets.yaml、themes/<名>.yaml 的原文。保存前把整套配置拷进临时目录、
  换上新文本整套加载验证，通过才原子写（同目录临时文件 + os.replace，保留权限；几个文件同时坏了时，这份自己的错没了、
  剩下的错都归到别的文件上、而且这些文件改之前就有错（配置本来就读不通）也算通过，一份一份地修）；写之前核对文件指纹（打开编辑框时的 version），
  被别处改过就 409；原文备份进 data/settings_history/<时间>-repair/（和设置页同一个历史目录、同一把锁，manifest 同格式，kind = "repair"）；
  改 assets.yaml / themes/ 时另外拿 scope_history 的锁（ScopeEditor 也写它们；先 scope 后 settings）。符号链接改它指向的文件。
- 撤销：settings_history 的最近一次（设置页的保存或这里的直接编辑）、scope_history 的最近一次（持仓页 / tsen scope / 灵敏度页）——
  都按原始文件还原，不需要配置读得通；那之后文件又被改过就拒绝。还原后配置是否读得通照实报告。
- 路径只认这一套配置的三处：key 是 settings / assets / theme:<名>，不接受任意路径。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import shutil
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tickersentinel import paths
from tickersentinel.web.context import WebContext

MAX_TEXT = 1_000_000  # 字节：配置文件不会这么大，防止误传
THEME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]*$")
SETTINGS_HISTORY = "settings_history"
SCOPE_HISTORY = "scope_history"
LOCK_FILE = ".lock"


class RepairError(Exception):
    """请求不对（key 不认识、文本太长）或撤销不了：detail 是给人看的说明（中文原文，路由层过 t）。"""

    def __init__(self, detail: str, status: int = 400, **kw: Any):
        super().__init__(detail)
        self.detail = detail
        self.status = status
        self.kw = kw


@dataclass(frozen=True)
class ConfigSet:
    settings: Path
    assets: Path
    themes: Path
    data_dir: Path  # settings_history / scope_history 所在（主库所在目录）

    def theme_files(self) -> list[Path]:
        return sorted(self.themes.glob("*.yaml")) if self.themes.is_dir() else []

    def path_of(self, key: str) -> Path:
        """key → 文件路径；不认识的 key 抛 RepairError。主题文件必须已经存在（这里只修，不新建主题）。"""
        if key == "settings":
            return self.settings
        if key == "assets":
            return self.assets
        if key.startswith("theme:"):
            name = key[len("theme:"):]
            p = self.themes / f"{name}.yaml"
            if THEME_RE.match(name) and p.is_file():
                return p
        raise RepairError("不认识的配置文件")

    def keys(self) -> list[tuple[str, Path]]:
        return [("settings", self.settings), ("assets", self.assets), *((f"theme:{p.stem}", p) for p in self.theme_files())]

    def owns(self, path: Path | str) -> bool:
        p = Path(path)
        if paths.same_path(p, self.settings) or paths.same_path(p, self.assets):
            return True
        try:
            return p.suffix == ".yaml" and paths.same_path(p.parent, self.themes)
        except OSError:
            return False


def config_set(ctx: WebContext) -> ConfigSet:
    """这个网页用的那套配置：读得通时按 settings.paths，读不通时按 config_paths()（.env 的 TICKERSENTINEL_SETTINGS……）；
    历史目录取主库所在目录（读不通时尽量照 settings.yaml 里的 storage.sqlite_path，再不行用 HOME/data）。"""
    from tickersentinel.config import config_paths

    home = ctx.data_home
    if ctx.settings is not None:
        cfg, assets, themes = (Path(p) for p in ctx.settings.paths)
        data_dir = ctx.settings.resolve_path(ctx.settings.storage.sqlite_path).parent
        return ConfigSet(cfg, assets, themes, data_dir)
    cfg, assets, themes = config_paths(ctx.config_path)
    data_dir = home / "data"
    try:
        from tickersentinel.appinfo import _raw_settings_fallback

        _, db = _raw_settings_fallback(cfg, home)
        if db is not None:
            data_dir = db.parent
    except Exception:
        pass
    return ConfigSet(Path(cfg), Path(assets), Path(themes), data_dir)


def _real(path: Path) -> Path:
    """写入用的路径：符号链接换成它指向的文件（os.replace 会把链接本身换成普通文件、真实文件原样不动；
    和 SettingsEditor、EnvFile 一样改链接指向的文件）。manifest 里照记配置里的路径，撤销时核对归属不受影响。"""
    p = Path(path)
    return p.resolve() if p.is_symlink() else p


def _digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


def display(path: Path) -> str:
    try:
        if paths.is_within(path, paths.HOME):
            return str(Path(path).resolve().relative_to(Path(paths.HOME).resolve()))
    except (OSError, ValueError):
        pass
    return str(path)


# ───────── 诊断 ─────────


def _error_lines(exc: BaseException) -> list[str]:
    from pydantic import ValidationError

    if isinstance(exc, ValidationError):
        out = []
        for e in exc.errors():
            loc = ".".join(str(x) for x in e.get("loc", ()) if x != "__root__")
            msg = str(e.get("msg", "")).removeprefix("Value error, ")
            out.append(f"{loc}: {msg}" if loc else msg)
        return out
    return [str(exc) or type(exc).__name__]


def _yaml_errors(cs: ConfigSet) -> dict[str, list[str]]:
    """YAML 语法错（读不成 YAML 的文件）：{key: [报错（含行列）]}。"""
    import yaml

    out: dict[str, list[str]] = {}
    for key, p in cs.keys():
        if not p.is_file():
            continue
        try:
            yaml.safe_load(p.read_text(encoding="utf-8"))
        except (yaml.YAMLError, UnicodeDecodeError, OSError) as e:
            out.setdefault(key, []).append(" ".join(str(e).split()))
    return out


def _suspects(cs: ConfigSet, exc: BaseException) -> dict[str, list[str]]:
    """哪个文件出的错：{key: [这个文件的报错…]}。有 YAML 语法错时只报它们（后面的结构检查还没跑到）。"""
    from pydantic import ValidationError

    out = _yaml_errors(cs)  # YAML 语法错：直接定位到文件（含行列）
    if out:
        return out
    if isinstance(exc, ValidationError):
        themes = {p.stem for p in cs.theme_files()}
        for e, line in zip(exc.errors(), _error_lines(exc)):
            loc = [str(x) for x in e.get("loc", ())]
            if loc[:2] == ["universe", "themes"] and len(loc) > 2 and loc[2] in themes:
                key = f"theme:{loc[2]}"
            elif loc[:1] == ["universe"] and len(loc) > 1 and loc[1] in ("watchlist", "classes"):
                key = "assets"
            else:
                key = "settings"
            out.setdefault(key, []).append(line)
        return out
    text = str(exc)
    for key, p in cs.keys():  # merge_assets / merge_themes 的 ValueError 说明里带路径
        if str(p) in text or (key.startswith("theme:") and f"主题 {p.stem} " in text):
            out.setdefault(key, []).append(" ".join(text.split()))
    if not out and isinstance(exc, FileNotFoundError):
        out["settings"] = [" ".join(text.split())]
    return out


def try_load(cs: ConfigSet) -> BaseException | None:
    from tickersentinel.config import load_from

    try:
        load_from(cs.settings, cs.assets, cs.themes)
    except Exception as exc:  # pydantic、YAML、文件不在、ZoneInfo……
        return exc
    return None


def diagnose(cs: ConfigSet) -> dict[str, Any]:
    from tickersentinel.appinfo import _one_line

    exc = try_load(cs)
    suspects = _suspects(cs, exc) if exc is not None else {}
    files = []
    for key, p in cs.keys():
        files.append({"key": key, "name": p.name,
                      "path": display(p), "exists": p.is_file(), "suspect": key in suspects, "errors": suspects.get(key, [])})
    return {"ok": exc is None, "error": _one_line(exc) if exc is not None else None,
            "detail": _error_lines(exc) if exc is not None else [], "files": files,
            "folder": display(cs.settings.parent), "folder_abs": str(cs.settings.parent)}


# ───────── 读 / 验证 / 保存 ─────────


def read_file(cs: ConfigSet, key: str) -> dict[str, Any]:
    p = cs.path_of(key)
    try:
        text = p.read_text(encoding="utf-8") if p.is_file() else ""
    except UnicodeDecodeError:
        raw = p.read_bytes()
        text = raw.decode("utf-8", errors="replace")
    return {"key": key, "name": p.name, "path": display(p), "exists": p.is_file(), "text": text, "version": _digest(p)}


def _check_text(text: Any) -> str:
    if not isinstance(text, str):
        raise RepairError("text 应该是文字")
    if len(text.encode("utf-8")) > MAX_TEXT:
        raise RepairError("文本太长")
    return text


def validate(cs: ConfigSet, key: str, text: str) -> dict[str, Any]:
    """把整套配置拷进临时目录、换上 key 的新文本，整套加载一次。返回 {ok, error, detail}（不写任何东西）。"""
    from tickersentinel.appinfo import _one_line
    from tickersentinel.config import load_from

    target = cs.path_of(key)
    text = _check_text(text)
    tmp = Path(tempfile.mkdtemp(prefix="tsen-repair-"))
    try:
        cfg, assets, themes = tmp / "settings.yaml", tmp / "assets.yaml", tmp / "themes"
        themes.mkdir()
        for src, dst in [(cs.settings, cfg), (cs.assets, assets), *((p, themes / p.name) for p in cs.theme_files())]:
            if paths.same_path(src, target) if src.exists() else src == target:
                dst.write_text(text, encoding="utf-8")
            elif src.is_file():
                shutil.copyfile(src, dst)
        try:
            load_from(cfg, assets, themes)
        except Exception as exc:
            # 几个文件同时坏了时，整套永远读不通、哪个都存不进去：这个文件自己的错没了、剩下的错能归到别的文件上，
            # 就算这一份改好了（others = 还有问题的文件，可以先存这份、再改下一份）
            sus = _suspects(ConfigSet(cfg, assets, themes, tmp), exc)
            others = sorted(k for k in sus if k != key)
            own_ok = bool(sus) and key not in sus
            if own_ok:
                # 只在“本来就读不通、改完后剩下的错都是别的文件原来就有的”时才算这一份改好了：否则改这一份可能把读得通的配置
                # 改坏（例如 settings.yaml 里多写一个和 themes/ 同名的主题，报错归到主题文件上；2026-12-13 复查）
                # 原来有 YAML 语法错时，后面的结构错被它挡着、原来的报错里看不出来：这时只要求原来就读不通
                current = try_load(cs)
                if current is None:
                    own_ok = False
                elif not _yaml_errors(cs):
                    own_ok = set(others) <= set(_suspects(cs, current))
            return {"ok": False, "error": _one_line(exc), "detail": _error_lines(exc), "own_ok": own_ok, "others": others if own_ok else []}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return {"ok": True, "error": None, "detail": [], "own_ok": True, "others": []}


@contextlib.contextmanager
def _lock(directory: Path) -> Iterator[None]:
    """和 SettingsEditor / ScopeEditor 同一把锁（历史目录下的 .lock）。"""
    directory.mkdir(parents=True, exist_ok=True)
    try:
        import fcntl
    except ImportError:  # pragma: no cover - 没有 fcntl 的平台：只靠指纹核对
        yield
        return
    with open(directory / LOCK_FILE, "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def save(cs: ConfigSet, key: str, text: str, expect: str | None) -> dict[str, Any]:
    """验证通过才写（原子写、先备份）。返回 {ok, error, detail, version, history_id}；验证不过 ok = False、不写。
    文件在打开编辑框之后被别处改过（指纹不是 expect）抛 RepairError(status=409)。"""
    from tickersentinel.settings_store import _atomic_write
    from tickersentinel.timeutil import utcnow

    target = cs.path_of(key)
    text = _check_text(text)
    hist = cs.data_dir / SETTINGS_HISTORY
    with contextlib.ExitStack() as stack:
        if key != "settings":
            # assets.yaml / themes/ 也归 ScopeEditor 写（持仓页、tsen scope、灵敏度页）：另外拿它的锁，跨进程不交错
            # （否则那边刚写进的新持仓会被这里按旧文本整份覆盖）。固定先 scope、后 settings，不会死锁
            stack.enter_context(_lock(cs.data_dir / SCOPE_HISTORY))
        stack.enter_context(_lock(hist))
        before = _digest(target)
        if before != (expect or None):
            raise RepairError("这个文件在别处被改过，请重新载入", status=409, reload=True)
        got = validate(cs, key, text)
        if not got["ok"] and not got["own_ok"]:
            return {**got, "version": before, "history_id": None}
        got = {**got, "ok": True}  # 这一份改好了（别的文件还坏着时 others 非空，路由照实报告 config_ok）
        data = text.encode("utf-8")
        after = hashlib.sha256(data).hexdigest()
        if after == before:
            return {**got, "version": before, "history_id": None, "unchanged": True}
        stamp = utcnow().strftime("%Y%m%d-%H%M%S-%f")
        entry = hist / f"{stamp}-repair"
        entry.mkdir(parents=True, exist_ok=False)
        backup = None
        if target.exists():
            backup = target.name
            shutil.copy2(target, entry / backup)
        manifest = {"id": entry.name, "kind": "repair", "path": str(target), "at": utcnow().isoformat(),
                    "items": [[f"file:{target.name}", None, None]], "before": before, "after": after, "backup": backup}
        (entry / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
        try:
            _atomic_write(_real(target), data)
        except Exception:
            shutil.rmtree(entry, ignore_errors=True)
            raise
        _prune(hist)
    return {**got, "version": after, "history_id": entry.name}


def _prune(hist: Path, keep: int = 30) -> None:
    entries = _history(hist)
    for h in entries[:-keep]:
        shutil.rmtree(h["dir"], ignore_errors=True)


# ───────── 撤销 ─────────


def _history(directory: Path) -> list[dict[str, Any]]:
    if not directory.is_dir():
        return []
    out = []
    for d in directory.iterdir():
        m = d / "manifest.json"
        if d.is_dir() and m.is_file():
            try:
                out.append({**json.loads(m.read_text(encoding="utf-8")), "id": d.name, "dir": str(d)})
            except (OSError, ValueError):
                continue
    out.sort(key=lambda h: (str(h.get("at") or ""), h["id"]))
    return out


def settings_last(cs: ConfigSet) -> dict[str, Any] | None:
    """settings_history 的最近一次 + 能不能在这里撤销（blocked = 不能的原因，中文原文）。"""
    hist = _history(cs.data_dir / SETTINGS_HISTORY)
    if not hist:
        return None
    last = hist[-1]
    path = Path(str(last.get("path") or ""))
    blocked = None
    if not last.get("path") or not cs.owns(path):
        blocked = "这次改动改的不是现在这份配置，不能在这里撤销"
    elif _digest(path) != last.get("after"):
        blocked = "这次改动之后文件又被改过，撤销会把之后的改动一起丢掉"
    elif last.get("backup") and not (Path(last["dir"]) / str(last["backup"])).is_file():
        blocked = "找不到这次改动的备份，没法撤销"
    items = [str(i[0]) for i in last.get("items") or [] if isinstance(i, (list, tuple)) and i]
    return {"id": last["id"], "at": last.get("at"), "kind": last.get("kind") or "settings", "file": path.name,
            "items": items, "can_undo": blocked is None, "blocked": blocked}


def scope_last(cs: ConfigSet) -> dict[str, Any] | None:
    """scope_history 的最近一次（持仓页 / tsen scope / 灵敏度页）+ 能不能撤销。"""
    hist = _history(cs.data_dir / SCOPE_HISTORY)
    if not hist:
        return None
    last = hist[-1]
    backups = last.get("backups") or {}
    foreign = [p for p in backups if not cs.owns(p)]
    written = last.get("written")
    blocked = None
    if foreign:
        blocked = "改的不是现在这份配置的文件"
    elif written is None:
        blocked = "这次改动是旧版本记下的，没有文件指纹"
    elif any(_digest(Path(p)) != d for p, d in written.items()):
        blocked = "之后这些文件又被改过"
    return {"id": last["id"], "at": last.get("at"), "summary": last.get("summary", ""), "action": last.get("action"),
            "files": [Path(p).name for p in backups], "can_undo": blocked is None, "blocked": blocked}


def undo_settings(cs: ConfigSet, expect_id: str) -> dict[str, Any]:
    """还原 settings_history 最近一次改的那个文件（不要求还原后配置读得通：修复页就是在配置读不通时用的）。"""
    from tickersentinel.settings_store import _atomic_write

    hist_dir = cs.data_dir / SETTINGS_HISTORY
    with _lock(hist_dir):
        info = settings_last(cs)
        if info is None or info["id"] != expect_id:
            raise RepairError("要撤销的那一次已经不是最近一次改动了，请重新载入", status=409, reload=True)
        if info["blocked"]:
            raise RepairError(info["blocked"], status=409)
        last = _history(hist_dir)[-1]
        target, entry = Path(last["path"]), Path(last["dir"])
        if last.get("backup"):
            _atomic_write(_real(target), (entry / str(last["backup"])).read_bytes())
        else:  # 那次是新建的文件
            target.unlink(missing_ok=True)
        shutil.rmtree(entry, ignore_errors=True)
    return {"undone": expect_id, "file": target.name}


def undo_scope(cs: ConfigSet, expect_id: str) -> dict[str, Any]:
    """还原 scope_history 最近一次（同 ScopeEditor.undo，但不需要配置读得通）。"""
    hist_dir = cs.data_dir / SCOPE_HISTORY
    with _lock(hist_dir):
        info = scope_last(cs)
        if info is None or info["id"] != expect_id:
            raise RepairError("要撤销的那一次已经不是最近一次改动了，请重新载入", status=409, reload=True)
        if info["blocked"]:
            raise RepairError(info["blocked"], status=409)
        last = _history(hist_dir)[-1]
        entry = Path(last["dir"])
        for path, backup in (last.get("backups") or {}).items():
            if backup is None:
                Path(path).unlink(missing_ok=True)
            else:
                shutil.copy2(entry / backup, _real(Path(path)))
        shutil.rmtree(entry, ignore_errors=True)
    return {"undone": expect_id, "summary": info["summary"]}
