"""settings.yaml 的写入（设置页 / 首次向导；和 scope/edit.py 的 ScopeEditor 同构，但只写 settings.yaml）。

- 目标文件是 `settings.paths[0]`（尊重 TICKERSENTINEL_SETTINGS / --config，不假设 config/settings.yaml）。
- 一律按**磁盘上**的文件改：内存里的 Settings 可能带运行时覆盖（worktree 沙盒把 notify.provider 换成 console，`_overrides`），
  绝不能写回去。
- plan(patch) → SettingsChange：patch 的键是点路径（settings_schema.FIELDS 里的，或整块替换的 llm.providers / llm.tasks），
  值是新值，UNSET = 删掉这个键（回到默认）。ruamel 往返：已有的键原地改（保留注释），没有的按层级补进去。
  写进临时目录、和正式一样的 assets / themes 整套加载验证，读不通抛 SettingsError（指出哪个键）。
- commit(change, expect_base=…)：预览模式拒绝 → flock → 核对文件指纹 → 备份到 data/settings_history/<时间>-settings/
  → 原子写（同目录临时文件 + os.replace，保留原权限）→ 整套加载验证（失败还原）→ 只留最近 30 次。
- undo(expect_id)：只撤最近一次；那之后文件又被改过就拒绝。撤销也原子写、也验证。
- 两套历史分开：ScopeEditor 的 scope_history 只认 assets / themes（foreign_paths），这里只认 settings.yaml。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import tempfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml
from pydantic import ValidationError

from tickersentinel import paths
from tickersentinel.config import LLMProviderCfg, LMStudioCfg, Settings, load_from
from tickersentinel.secrets_store import ENV_KEYS, api_key_env_for
from tickersentinel.settings_schema import LLM_BLOCK_KEYS
from tickersentinel.settings_schema import field as schema_field
from tickersentinel.timeutil import utcnow

HISTORY_DIR = "settings_history"
MAX_HISTORY = 30
LOCK_FILE = ".lock"
READONLY_MESSAGE = "预览模式不写配置"
CONFLICT_MESSAGE = "配置文件在别处被改过，请重新载入"
LMSTUDIO_PORT = 1234
LOOPBACK = ("127.0.0.1", "localhost", "::1", "0.0.0.0")
OPENAI_HOST = "api.openai.com"
_REASONING_MODEL = re.compile(r"^(gpt-5|o\d)", re.I)


class _Unset:
    """patch 里的特殊值：删掉这个键（回到 pydantic 默认）。"""

    _instance: _Unset | None = None

    def __new__(cls) -> _Unset:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "UNSET"


UNSET: Any = _Unset()


class SettingsError(Exception):
    """改法不合法（键不认识、值不对、写进去配置读不通），或预览模式。没有写入。"""


class SettingsConflict(SettingsError):
    """出方案之后 settings.yaml 在别处被改过（手改、另一个进程），或要撤销的已经不是最近一次。没有写入。"""


@dataclass
class SettingsChange:
    items: list[tuple[str, Any, Any]]  # (点路径, 改前的生效值, 改后的生效值)；llm 档案 / 任务按 llm.providers.<名> / llm.tasks.<任务> 列
    text: str  # 写入后的完整文本（items 为空时 = 原文）
    base: str | None  # 出方案时文件的 sha256（文件不存在为 None）
    patch: dict[str, Any] = field(default_factory=dict)  # 实际生效的那几项（值没变的已去掉）
    settings: Settings | None = None  # 改后的配置（临时目录里整套加载出来的；_paths 指回正式文件；不带运行时覆盖）


@dataclass
class CommitResult:
    items: list[tuple[str, Any, Any]]
    sha: str | None  # 写入后文件的 sha256
    history_id: str | None  # 这次写入（或撤销掉的那一次）的历史记录 id；没写入为 None
    settings: Settings  # 写入后按磁盘重新加载的配置（secrets 沿用原来的；不带运行时覆盖，App 自己套 apply_overrides）


# ───────────────────────── 读 ─────────────────────────


def _yaml():
    """和 ScopeEditor 同一套 ruamel 往返设置（scope/edit.py 的 _yaml）。用到时才 import：scope 包会带进 pandas、交易日历，
    设置模式的网页、命令行只 import 这个模块时不必付这笔启动时间。"""
    from tickersentinel.scope.edit import _yaml as scope_yaml

    return scope_yaml()


_KEY_LINE = re.compile(r"^( *)([^\s#-][^#]*?|-\s.*?):(\s|$)")


def _guess_indent(text: str) -> tuple[int, int, int]:
    """原文的缩进（ruamel 的 mapping / sequence / offset）：手写的 4 空格缩进的文件按 2 空格重排后，_splice 对不上原文、
    每次都整份退回 ruamel 的输出（所有节重新缩进、注释对不齐）。按原文的缩进写，baseline 和原文逐行对得上（2026-12-13 复查）。
    mapping = 嵌套的键相对上一层键的缩进（取最常见的）；offset = 块状列表的 “-” 相对它的键缩进多少；sequence = offset + 2。
    看不出来的用默认 (2, 4, 2)。"""
    from collections import Counter

    maps: Counter[int] = Counter()
    offsets: Counter[int] = Counter()
    prev: tuple[int, bool] | None = None  # 上一行有内容的行：(缩进, 是不是以冒号结尾的键)
    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.lstrip(" ")
        if not stripped or stripped.startswith("#") or "\t" in raw[: len(raw) - len(raw.lstrip())]:
            continue
        ind = len(line) - len(stripped)
        if prev is not None and prev[1] and ind > prev[0]:
            if stripped.startswith("- ") or stripped == "-":
                offsets[ind - prev[0]] += 1
            else:
                maps[ind - prev[0]] += 1
        elif prev is not None and prev[1] and ind == prev[0] and (stripped.startswith("- ") or stripped == "-"):
            offsets[0] += 1
        body = stripped.split(" #", 1)[0].rstrip()
        prev = (ind, bool(_KEY_LINE.match(line)) and body.endswith(":"))
    mapping = maps.most_common(1)[0][0] if maps else 2
    offset = offsets.most_common(1)[0][0] if offsets else 2
    if not 1 <= mapping <= 8 or not 0 <= offset <= 8:
        return 2, 4, 2
    return mapping, offset + 2, offset


def read_versioned(path: Path) -> tuple[str | None, str | None]:
    """(文本, sha256)：同一次读取（scope/edit.py 的 read_versioned）。"""
    from tickersentinel.scope.edit import read_versioned as scope_read_versioned

    return scope_read_versioned(path)


def _get_path(obj: Any, key: str) -> Any:
    for name in key.split("."):
        obj = obj.get(name) if isinstance(obj, dict) else getattr(obj, name)
    return obj


def _jsonable(v: Any) -> Any:
    if hasattr(v, "model_dump"):
        return v.model_dump(mode="json")
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    return v


def effective(settings: Settings) -> dict[str, Any]:
    """按字段表取每个字段的生效值（pydantic 默认 + 文件），再加 llm.providers / llm.tasks 两块。JSON 可序列化。
    注意传进来的 settings 如果带运行时覆盖（worktree 沙盒），这里看到的是覆盖后的值；界面要磁盘值用 SettingsEditor.effective()。"""
    from tickersentinel.settings_schema import FIELDS

    out = {f.key: _jsonable(_get_path(settings, f.key)) for f in FIELDS}
    out["llm.providers"] = {name: p.model_dump(mode="json") for name, p in settings.llm.providers.items()}
    out["llm.tasks"] = settings.llm.tasks.model_dump(mode="json")
    return out


def _items(old: Settings | None, new: Settings, key: str) -> list[tuple[str, Any, Any]]:
    """patch 的一个键在改前 / 改后的生效值；llm 两块拆成每个档案 / 任务一项。值相同的不列。"""
    if key in LLM_BLOCK_KEYS:
        sub = key.rsplit(".", 1)[1]
        a = (effective(old)[key] if old is not None else {}) or {}
        b = effective(new)[key] or {}
        out = []
        for name in list(a) + [n for n in b if n not in a]:
            if a.get(name) != b.get(name):
                out.append((f"llm.{sub}.{name}", a.get(name), b.get(name)))
        return out
    a = _jsonable(_get_path(old, key)) if old is not None else None
    b = _jsonable(_get_path(new, key))
    return [] if a == b else [(key, a, b)]


# ───────────────────────── 值的整理与 YAML 节点 ─────────────────────────


def _coerce(key: str, value: Any) -> Any:
    """按字段类型整理界面传来的值（"60" → 60、"QQQ, SPY" → [QQQ, SPY]）；None 在可空字段上等于 UNSET。"""
    if value is UNSET:
        return UNSET
    f = schema_field(key)
    if f is None:  # llm 两块：原样（结构由 pydantic 校验）
        if not isinstance(value, dict):
            raise SettingsError(f"{key} 应该是一个字典")
        return _jsonable(value)
    where = f"{f.label}（{key}）"
    if value is None:
        if f.nullable:
            return UNSET
        raise SettingsError(f"{where} 不能留空")
    try:
        if f.kind == "bool":
            if isinstance(value, bool):
                return value
            if isinstance(value, str) and value.strip().lower() in ("true", "false", "1", "0", "yes", "no", "on", "off"):
                return value.strip().lower() in ("true", "1", "yes", "on")
            raise ValueError(f"应该是开 / 关，收到 {value!r}")
        if f.kind == "int":
            if isinstance(value, bool):
                raise ValueError(f"应该是整数，收到 {value!r}")
            if isinstance(value, str) and not value.strip():
                if f.nullable:
                    return UNSET
                raise ValueError("不能留空")
            num = float(value)
            if not math.isfinite(num) or num != int(num):
                raise ValueError(f"应该是整数，收到 {value!r}")
            v: Any = int(num)
        elif f.kind == "float":
            if isinstance(value, bool):
                raise ValueError(f"应该是数字，收到 {value!r}")
            v = float(value)
            if not math.isfinite(v):
                raise ValueError(f"应该是有限的数字，收到 {value!r}")
        elif f.kind == "list_str":
            items = re.split(r"[,，\s]+", value) if isinstance(value, str) else list(value)
            return [str(x).strip() for x in items if str(x).strip()]
        else:
            if not isinstance(value, str):
                raise ValueError(f"应该是文字，收到 {value!r}")
            v = value.strip() if f.kind != "text" else value.strip("\n")
            if f.kind in ("choice", "weekday") and f.choices and v not in [c for c, _ in f.choices]:
                raise ValueError(f"只能是 {' / '.join(c for c, _ in f.choices)}，收到 {v!r}")
            if f.kind == "timezone":
                _check_timezone(v)
            return v
    except (TypeError, ValueError, OverflowError) as exc:
        raise SettingsError(f"{where}：{exc}") from None
    if f.min is not None and v < f.min:
        raise SettingsError(f"{where} 不能小于 {f.min:g}")
    if f.max is not None and v > f.max:
        raise SettingsError(f"{where} 不能大于 {f.max:g}")
    return v


def _check_timezone(name: str) -> None:
    """IANA 时区名。ZoneInfo 对目录名（'America'、'Asia'，打了一半）抛 OSError、对 '../x' 抛 ValueError，
    config 的校验只转换 ZoneInfoNotFoundError：这里先查一遍，给可读的说明。"""
    from zoneinfo import ZoneInfo

    try:
        ZoneInfo(name)
    except Exception:
        raise ValueError(f"不是有效的 IANA 时区名：{name!r}（例如 America/Chicago）") from None


def _scalar(value: str, old: Any = None) -> Any:
    """字符串节点：PyYAML（YAML 1.1）读回来不是原样的（07:30 是六十进制整数、on / no 是布尔……）一律加双引号；
    原来是带引号的，沿用原来的引号。多行文字用 | 块。"""
    from ruamel.yaml.scalarstring import DoubleQuotedScalarString, LiteralScalarString, SingleQuotedScalarString

    if "\n" in value:
        lines = value.split("\n")
        if all(ln == ln.rstrip() and ln.isprintable() for ln in lines) and not value.startswith(" "):
            return LiteralScalarString(value)
        return DoubleQuotedScalarString(value)
    if isinstance(old, (DoubleQuotedScalarString, SingleQuotedScalarString)):
        return type(old)(value)
    try:
        plain_ok = yaml.safe_load(value) == value and value == value.strip() and value.isprintable()
    except yaml.YAMLError:
        plain_ok = False
    return value if plain_ok else DoubleQuotedScalarString(value)


def _node(value: Any, old: Any = None) -> Any:
    """Python 值 → ruamel 节点：字典块格式，标量列表行内格式（[a, b]），字典列表块格式。"""
    from ruamel.yaml.comments import CommentedMap, CommentedSeq

    if isinstance(value, str):
        return _scalar(value, old)
    if isinstance(value, dict):
        if not value:
            # 空映射一律新建：原来那个映射删光键后，挂在它里面的注释会让 ruamel 把 `{}` 写到下一行行首，整份读不通
            return CommentedMap()
        m = old if isinstance(old, CommentedMap) else CommentedMap()
        _sync_map(m, value)
        return m
    if isinstance(value, (list, tuple)):
        seq = CommentedSeq([_node(x) for x in value])
        if all(not isinstance(x, (dict, list, tuple)) for x in value):
            seq.fa.set_flow_style()
        return seq
    return value


def _sync_map(node: Any, value: Mapping[str, Any]) -> None:
    """把 ruamel 的映射改成和 value 一样（整块替换的语义），但尽量原地改：已有的键保留注释，多的删、少的补。"""
    for k in [k for k in node if k not in value]:
        del node[k]
    for k, v in value.items():
        old = node.get(k) if k in node else None
        if k in node and _same_scalar(old, v):
            continue  # 一样的标量不动（保留原来的写法：300 不变成 300.0、引号不变）
        node[k] = _node(v, old)


def _same_scalar(old: Any, new: Any) -> bool:
    if isinstance(new, (dict, list, tuple)) or isinstance(old, (dict, list, tuple)):
        return False
    if isinstance(old, bool) or isinstance(new, bool):
        return type(old) is type(new) and old == new
    if isinstance(old, (int, float)) and isinstance(new, (int, float)):
        return old == new
    if isinstance(old, str) and isinstance(new, str):
        return old == new
    return old is None and new is None


def _set_path(doc: Any, parts: list[str], value: Any) -> None:
    from ruamel.yaml.comments import CommentedMap

    node = doc
    for name in parts[:-1]:
        nxt = node.get(name) if name in node else None
        if not isinstance(nxt, dict):
            nxt = CommentedMap()
            node[name] = nxt
        node = nxt
    last = parts[-1]
    if value is UNSET:
        if last in node:
            del node[last]
        return
    old = node.get(last) if last in node else None
    if isinstance(value, dict) and value and isinstance(old, dict):
        _sync_map(old, value)
    else:
        node[last] = _node(value, old)


def _prune_empty(doc: Any, parts: list[str]) -> None:
    """删掉一项后，上层变成空映射的也删掉（不留 `briefs: {}`）。"""
    for depth in range(len(parts) - 1, 0, -1):
        node = doc
        for name in parts[:depth - 1]:
            node = node.get(name) if isinstance(node, dict) else None
            if node is None:
                return
        key = parts[depth - 1]
        if isinstance(node, dict) and isinstance(node.get(key), dict) and not node.get(key):
            del node[key]
        else:
            return


def _tidy_providers(new: Mapping[str, Any], existing: Any) -> dict[str, Any]:
    """整块替换 llm.providers 时，等于默认值、文件里原来又没写的字段不写（界面常把完整的 model_dump 传回来）；
    None 一律不写（等于默认）。只是少写几行，加载结果不变。"""
    existing = existing if isinstance(existing, dict) else {}
    out: dict[str, Any] = {}
    for name, cfg in new.items():
        if not isinstance(cfg, dict):
            raise SettingsError(f"llm.providers.{name} 应该是一个字典")
        had = existing.get(name) if isinstance(existing.get(name), dict) else {}
        clean: dict[str, Any] = {}
        for k, v in cfg.items():
            if v is None:
                continue
            if k == "lmstudio" and isinstance(v, dict):
                had_lm = had.get("lmstudio") if isinstance(had.get("lmstudio"), dict) else {}
                clean[k] = {kk: vv for kk, vv in v.items()
                            if vv is not None and (kk in had_lm or not _is_default(LMStudioCfg, kk, vv))}
                continue
            if k not in had and k not in ("kind", "model", "base_url") and _is_default(LLMProviderCfg, k, v):
                continue
            clean[k] = v
        out[str(name)] = clean
    return out


def _is_default(model: Any, name: str, value: Any) -> bool:
    info = model.model_fields.get(name)
    if info is None or info.is_required():
        return False
    return info.get_default(call_default_factory=True) == value


def _splice(original: str, baseline: str, modified: str) -> str:
    """ruamel 写回时会把整份文件按它的格式重排（例如行内字典对齐用的空格被压掉）。为了只动真正改了的几行：
    baseline = 没改之前 ruamel 写出来的样子，modified = 改后的；把 baseline → modified 的差异按行搬到原文上。
    差异落在 ruamel 重排过的行上（对不上原文）时退回 modified 整份；搬完读出来和 modified 不一样也退回。"""
    import difflib

    orig, base, mod = (s.splitlines(keepends=True) for s in (original, baseline, modified))
    # baseline 第 i 行 → 原文第 j 行：完全相同的行，以及行数相同的一段重排（ruamel 把 `null` 写成空、压掉对齐空格）逐行对上
    to_orig: dict[int, int] = {}
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, base, orig, autojunk=False).get_opcodes():
        if tag == "equal" or (tag == "replace" and i2 - i1 == j2 - j1):
            for k in range(i2 - i1):
                to_orig[i1 + k] = j1 + k
    out = list(orig)
    edits: list[tuple[int, int, list[str]]] = []  # 原文 [start, end) 换成这些行
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, base, mod, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        if i1 < i2:
            rows = [to_orig.get(i) for i in range(i1, i2)]
            if any(r is None for r in rows) or rows != list(range(rows[0], rows[0] + len(rows))):
                return modified
            start, end = rows[0], rows[-1] + 1
        else:  # 纯插入：插在 baseline 第 i1 行对应的原文行之前
            if i1 in to_orig:
                start = to_orig[i1]
            elif i1 == len(base):
                start = len(orig)
            elif i1 - 1 in to_orig:
                start = to_orig[i1 - 1] + 1
            else:
                return modified
            end = start
        rows = mod[j1:j2]
        # 删掉的原文里的整行注释、空行留下来（接在新行后面）：ruamel 把下一节的标题注释挂在上一节最后一个键上，
        # 删这个键（恢复默认、整块替换删档案）时会连注释一起删掉
        left = list(rows)
        for ln in orig[start:end]:
            if ln.strip() and not ln.lstrip().startswith("#"):
                continue
            if ln in left:
                left.remove(ln)
            else:
                rows = [*rows, ln]
        edits.append((start, end, rows))
    for start, end, rows in sorted(edits, reverse=True):
        if start > 0 and not out[start - 1].endswith("\n"):
            out[start - 1] += "\n"
        out[start:end] = rows
    result = "".join(out)
    try:
        if yaml.safe_load(result) != yaml.safe_load(modified):
            return modified
    except yaml.YAMLError:
        return modified
    return result


def _validation_text(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        parts = []
        for e in exc.errors():
            loc = ".".join(str(x) for x in e.get("loc", ()) if x != "__root__")
            msg = str(e.get("msg", "")).removeprefix("Value error, ")
            parts.append(f"{loc}：{msg}" if loc else msg)
        return "；".join(parts)
    return str(exc)


def _digest_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _file_digest(path: Path) -> str | None:
    return _digest_bytes(path.read_bytes()) if path.exists() else None


def _atomic_write(path: Path, data: bytes, mode: int | None = None) -> None:
    """同目录临时文件 → fsync → os.replace；保留原文件的权限（新文件按 0o644）。"""
    if mode is None:
        mode = (path.stat().st_mode & 0o7777) if path.exists() else 0o644
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{os.urandom(4).hex()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


# ───────────────────────── 编辑器 ─────────────────────────


class SettingsEditor:
    def __init__(self, settings: Settings, *, readonly: bool = False, data_dir: Path | None = None):
        self.settings = settings
        cfg, assets, themes = settings.paths
        # 指向符号链接时改它指向的文件（os.replace 会把链接本身换成普通文件）
        self.path = Path(cfg).resolve() if Path(cfg).is_symlink() else Path(cfg)
        self.assets_path, self.themes_dir = Path(assets), Path(themes)
        # 和 scope_history 并列：主库所在的 data/ 目录（ScopeEditor 同一套解析）
        self.data_dir = Path(data_dir) if data_dir else settings.resolve_path(settings.storage.sqlite_path).parent
        self.history_dir = self.data_dir / HISTORY_DIR
        self.readonly = readonly

    # ───────── 读 ─────────

    def current(self) -> dict[str, Any]:
        """磁盘上的 settings.yaml（safe_load，丢注释）；不存在 / 空为 {}。"""
        text, _ = read_versioned(self.path)
        data = yaml.safe_load(text) if text else None
        return data if isinstance(data, dict) else {}

    def version(self) -> str | None:
        """文件现在的 sha256（界面载入时记下，commit 时作 expect_base）。"""
        return _file_digest(self.path)

    def load(self, path: Path | None = None) -> Settings:
        """按磁盘整套加载（和正式一样的 assets / themes）；secrets 沿用原来的。"""
        new = load_from(path or self.path, self.assets_path, self.themes_dir)
        new.secrets = self.settings.secrets
        if path is not None:
            new._paths = (self.path, self.assets_path, self.themes_dir)
        return new

    def effective(self) -> dict[str, Any]:
        """磁盘上的配置的生效值（不带运行时覆盖）；磁盘上读不通时退回内存里的那份。"""
        try:
            return effective(self.load())
        except Exception:
            return effective(self.settings)

    # ───────── 出方案 ─────────

    def plan(self, patch: Mapping[str, Any]) -> SettingsChange:
        """按磁盘上现在的文件算出改后的全文，并整套加载验证。值没变的项不进 items（也不改文本）。"""
        for key in patch:
            if key not in LLM_BLOCK_KEYS and schema_field(key) is None:
                raise SettingsError(f"{key} 不是可以在设置界面改的项")
        clean = {key: _coerce(key, value) for key, value in patch.items()}
        text, base = read_versioned(self.path)
        text = text or ""
        try:
            old: Settings | None = self.load() if text else None
        except Exception:
            old = None  # 磁盘上的配置现在就读不通：改前的值按“未知”列
        new_text, new_settings = self._render(text, clean)
        items: list[tuple[str, Any, Any]] = []
        kept: dict[str, Any] = {}
        for key in clean:
            got = _items(old, new_settings, key)
            if got or old is None:
                items += got
                kept[key] = clean[key]
        if not kept or not items:
            return SettingsChange([], text, base, {}, old)
        if kept.keys() != clean.keys():  # 有几项其实没变：只写真正变了的（不动那几项的原文）
            new_text, new_settings = self._render(text, kept)
        return SettingsChange(items, new_text, base, kept, new_settings)

    def _render(self, text: str, patch: Mapping[str, Any]) -> tuple[str, Settings]:
        """在原文上套 patch（ruamel 往返）→ 核对 PyYAML 读回来的值 → 临时目录里整套加载。返回 (新全文, 新配置)。"""
        import io

        from ruamel.yaml.comments import CommentedMap

        y = _yaml()
        if text.strip():
            mapping, sequence, offset = _guess_indent(text)
            y.indent(mapping=mapping, sequence=sequence, offset=offset)
        doc = y.load(text) if text.strip() else None
        if doc is None:
            doc = CommentedMap()
        if not isinstance(doc, dict):
            raise SettingsError(f"{self.path.name} 的顶层不是一个字典，没法自动修改")
        base_buf = io.StringIO()
        y.dump(doc, base_buf)  # 没改之前 ruamel 写出来的样子：和改后的比，只把真正改了的几行搬回原文
        baseline = base_buf.getvalue()
        expect: dict[str, Any] = {}
        for key, value in patch.items():
            parts = key.split(".")
            if key == "llm.providers" and value is not UNSET:
                existing = (doc.get("llm") or {}).get("providers") if isinstance(doc.get("llm"), dict) else None
                value = _tidy_providers(value, existing)
            _set_path(doc, parts, value)
            if value is UNSET:
                _prune_empty(doc, parts)
            expect[key] = value
        buf = io.StringIO()
        y.dump(doc, buf)
        new_text = _splice(text, baseline, buf.getvalue()) if text.strip() else buf.getvalue()
        try:
            parsed = yaml.safe_load(new_text) or {}
        except yaml.YAMLError as exc:
            raise SettingsError(f"生成的 settings.yaml 读不通（{exc}），没有写入") from exc
        for key, value in expect.items():
            got: Any = parsed
            for name in key.split("."):
                got = got.get(name, UNSET) if isinstance(got, dict) else UNSET
            if got != value and not (value is UNSET and got is UNSET):
                raise SettingsError(f"{key} 写进 YAML 后读回来不一样（{got!r} ≠ {value!r}），没有写入")
        tmp = Path(tempfile.mkdtemp(prefix="tsen-settings-"))
        try:
            cfg = tmp / "settings.yaml"
            cfg.write_text(new_text, encoding="utf-8")
            try:
                new = self.load(cfg)
            except Exception as exc:  # 含 pydantic 的 ValidationError；时区填了半截（'America'）时 ZoneInfo 抛 OSError
                raise SettingsError(f"这样改之后配置读不通，没有写入：{_validation_text(exc)}") from exc
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        return new_text, new

    # ───────── 写入 / 撤销 ─────────

    def _writable(self) -> None:
        if self.readonly:
            raise SettingsError(READONLY_MESSAGE)

    @contextlib.contextmanager
    def _lock(self) -> Iterator[None]:
        """跨进程串行化“核对 → 备份 → 写入 → 验证”（tsen run 里的网页、单独运行的 tsen web 可能同时写）。"""
        self.history_dir.mkdir(parents=True, exist_ok=True)
        try:
            import fcntl
        except ImportError:  # 没有 fcntl 的平台：只靠指纹核对
            yield
            return
        with open(self.history_dir / LOCK_FILE, "a+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def commit(self, change: SettingsChange, *, expect_base: str | None) -> CommitResult:
        """写入。expect_base：界面载入配置时文件的指纹（version()）。和现在的文件对不上 → SettingsConflict，不写。"""
        self._writable()
        with self._lock():
            raw = self.path.read_bytes() if self.path.exists() else None
            now = _digest_bytes(raw) if raw is not None else None
            if now != expect_base or now != change.base:
                raise SettingsConflict(CONFLICT_MESSAGE)
            if not change.items:
                return CommitResult([], now, None, change.settings or self.load())
            stamp = utcnow().strftime("%Y%m%d-%H%M%S-%f")
            entry = self.history_dir / f"{stamp}-settings"
            entry.mkdir(parents=True, exist_ok=False)
            if raw is not None:
                shutil.copy2(self.path, entry / "settings.yaml")
            data = change.text.encode("utf-8")
            after = _digest_bytes(data)
            manifest = {"id": entry.name, "path": str(self.path), "at": utcnow().isoformat(),
                        "items": [list(i) for i in change.items], "before": now, "after": after,
                        "backup": "settings.yaml" if raw is not None else None}
            (entry / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
            try:
                _atomic_write(self.path, data)
                new = self.load()
            except Exception as exc:
                if raw is not None:
                    _atomic_write(self.path, raw)
                else:
                    self.path.unlink(missing_ok=True)
                shutil.rmtree(entry, ignore_errors=True)
                raise SettingsError(f"写入后配置读不通，已还原：{_validation_text(exc)}") from exc
            self._prune()
            return CommitResult(list(change.items), after, entry.name, new)

    def history(self) -> list[dict[str, Any]]:
        if not self.history_dir.is_dir():
            return []
        out = []
        for d in self.history_dir.iterdir():
            m = d / "manifest.json"
            if d.is_dir() and m.exists():
                try:
                    out.append({**json.loads(m.read_text(encoding="utf-8")), "id": d.name, "dir": str(d)})
                except (OSError, ValueError):
                    continue
        out.sort(key=lambda h: (str(h.get("at") or ""), h["id"]))
        return out

    def last_change(self) -> dict[str, Any] | None:
        """最近一次（还没撤销的）写入：{"id", "at", "items", "path", ...}；没有为 None。"""
        hist = self.history()
        return hist[-1] if hist else None

    def undo(self, expect_id: str) -> CommitResult:
        """撤销最近一次写入（expect_id = 界面上显示的那一次）。不是最近一次、或那之后文件又被改过 → SettingsConflict。"""
        self._writable()
        with self._lock():
            last = self.last_change()
            if last is None or last["id"] != expect_id:
                raise SettingsConflict("要撤销的那一次已经不是最近一次改动了，请重新载入")
            entry = Path(last["dir"])
            if not paths.same_path(last.get("path") or "", self.path):
                raise SettingsError(f"这次改动改的不是现在这份配置（{last.get('path')}），不能在这里撤销（备份在 {entry}）")
            if _file_digest(self.path) != last.get("after"):
                raise SettingsConflict("这次改动之后配置文件又被改过，撤销会把之后的改动一起丢掉，没有撤销；请重新载入")
            backup = entry / str(last.get("backup") or "")
            if not last.get("backup") or not backup.is_file():
                raise SettingsError(f"找不到这次改动的备份（{entry}），没法撤销")
            current = self.path.read_bytes()
            _atomic_write(self.path, backup.read_bytes())
            try:
                new = self.load()
            except Exception as exc:
                _atomic_write(self.path, current)
                raise SettingsError(f"撤销后配置读不通（assets / 主题在那之后改过？），没有撤销：{_validation_text(exc)}") from exc
            shutil.rmtree(entry, ignore_errors=True)
            items = [(k, b, a) for k, a, b in (tuple(i) for i in last.get("items") or [])]
            return CommitResult(items, _file_digest(self.path), last["id"], new)

    def _prune(self) -> None:
        for h in self.history()[:-MAX_HISTORY]:
            shutil.rmtree(h["dir"], ignore_errors=True)


# ───────────────────────── 大模型档案 ─────────────────────────


def _host_port(base_url: str | None) -> tuple[str, int | None]:
    if not base_url:
        return "", None
    try:
        u = urlparse(base_url)
        return (u.hostname or "").lower(), u.port
    except ValueError:
        return "", None


def is_local_url(base_url: str | None) -> bool:
    return _host_port(base_url)[0] in LOOPBACK


# 局域网 / 本机名的后缀：这类地址上多半是自己机器上的 LM Studio / Ollama，不要 key
_PRIVATE_SUFFIXES = (".local", ".lan", ".home", ".internal", ".localdomain", ".home.arpa", ".ts.net")
_TAILSCALE_NET = "100.64.0.0/10"


def is_private_host(host: str) -> bool:
    """本机、私有网段（RFC1918、链路本地、Tailscale 的 100.64/10）、局域网名（.local、没有点的主机名、MagicDNS 的 .ts.net）。"""
    import ipaddress

    host = (host or "").strip("[]").lower()
    if not host:
        return False
    if host in LOOPBACK:
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "." not in host or host.endswith(_PRIVATE_SUFFIXES)
    return (ip.is_private or ip.is_loopback or ip.is_link_local
            or (ip.version == 4 and ip in ipaddress.ip_network(_TAILSCALE_NET)))


def is_lmstudio(cfg: Mapping[str, Any]) -> bool:
    """LM Studio 档案：带 lmstudio 段，或 openai_compat 指向本机 1234 端口。"""
    if cfg.get("lmstudio") is not None:
        return True
    host, port = _host_port(cfg.get("base_url"))
    return cfg.get("kind") == "openai_compat" and host in LOOPBACK and port == LMSTUDIO_PORT


def _free_key_env(name: str, taken: set[str]) -> str:
    """档案 name 的默认密钥变量名（api_key_env_for），撞上 taken 时换成 LLM_<名>_API_KEY、LLM_<名>_2_API_KEY……"""
    first = api_key_env_for(name)
    if first not in taken:
        return first
    stem = first.removesuffix("_API_KEY")
    stem = stem if stem.startswith("LLM_") else f"LLM_{stem}"
    candidate, n = f"{stem}_API_KEY", 2
    while candidate in taken:
        candidate, n = f"{stem}_{n}_API_KEY", n + 1
    return candidate


def llm_patch(providers: Mapping[str, Mapping[str, Any]] | None,
              tasks: Mapping[str, list[str]] | None) -> dict[str, Any]:
    """生成 plan 用的 {"llm.providers": …, "llm.tasks": …}（整块替换），并按类型自动补字段：
    - LM Studio → reasoning_effort: none（决策 12：开着思考时 json_schema 输出为空）
    - OpenAI 推理模型（gpt-5* / o*）→ max_tokens_param: max_completion_tokens（没写时）
    - api_key_env 没给（键不在或 None）时：anthropic → ANTHROPIC_API_KEY；OpenAI 官方 → OPENAI_API_KEY；其他公网上的兼容服务
      → <档案名>_API_KEY；LM Studio、本机 / 局域网 / Tailscale 上的服务（is_private_host）不补，不要 key。
      api_key_env 给了空字符串 = 明确不要 key（界面上“这个服务不需要 key”），不补；给了名字照用（局域网上要 key 的服务这样填）。
      补出来的名字撞上 .env 里已有用途的密钥（ENV_KEYS：ANTHROPIC_API_KEY、FINNHUB_API_KEY……）或别的档案写明的变量名时换一个
      （LLM_<名>_API_KEY、再撞加序号）：档案叫 anthropic、实际指向 OpenRouter 时，不能把它的 key 写进 ANTHROPIC_API_KEY（覆盖原来那份），
      也不能把真正的 Anthropic 密钥当成 OpenRouter 的发出去（2026-12-13 复查）。
    claude_research 档案不在 providers 里也没关系：加载时 check_routes 会自动补回默认的那一份。"""
    out: dict[str, Any] = {}
    if providers is not None:
        built: dict[str, dict[str, Any]] = {}
        # 已经有主的变量名：.env 里有固定用途的，和这次各档案写明的
        taken = {k.name for k in ENV_KEYS} | {
            str(raw.get("api_key_env")).strip() for raw in providers.values()
            if isinstance(raw, Mapping) and isinstance(raw.get("api_key_env"), str) and raw.get("api_key_env").strip()}
        for name, raw in providers.items():
            name = str(name).strip()
            if not name:
                raise SettingsError("大模型档案名不能为空")
            raw = dict(raw)
            no_key = isinstance(raw.get("api_key_env"), str) and not raw["api_key_env"].strip()
            cfg = {k: v for k, v in raw.items() if v is not None}
            kind = cfg.get("kind")
            host, _ = _host_port(cfg.get("base_url"))
            if is_lmstudio(cfg):
                cfg["reasoning_effort"] = "none"
            model = str(cfg.get("model") or "").rsplit("/", 1)[-1]
            if kind == "openai_compat" and _REASONING_MODEL.match(model):
                cfg.setdefault("max_tokens_param", "max_completion_tokens")
            if no_key and kind != "anthropic":  # Claude 一定要 key：空字符串当“没给”
                cfg.pop("api_key_env", None)
            elif not cfg.get("api_key_env"):
                cfg.pop("api_key_env", None)
                if kind == "anthropic":
                    cfg["api_key_env"] = "ANTHROPIC_API_KEY"
                elif kind == "openai_compat" and host == OPENAI_HOST:
                    cfg["api_key_env"] = "OPENAI_API_KEY"
                elif (kind == "openai_compat" and host and not is_private_host(host)
                      and not is_lmstudio(cfg)):
                    cfg["api_key_env"] = _free_key_env(name, taken)
                    taken.add(cfg["api_key_env"])
            built[name] = cfg
        out["llm.providers"] = built
    if tasks is not None:
        out["llm.tasks"] = {str(t): [str(n) for n in names] for t, names in tasks.items()}
    return out
