"""数据目录里 .env 的读写（设置页 / 首次向导填密钥、联系邮箱；tsen migrate / sandbox 写 TICKERSENTINEL_SETTINGS）。

- 密钥的唯一来源是 HOME/.env（LaunchAgent plist 不带密钥）。这里只认 ENV_KEYS 里列出的键，加上大模型档案的自定义
  `<名字>_API_KEY`（settings_store.llm_patch 生成）；内部调用可以用 extra_keys 放行别的键（TICKERSENTINEL_SETTINGS）。
- 读：status() 对密钥只给“填没填 + 末 4 位”，**从不回显值**；非密钥（会话 id、联系邮箱、open_id）给值。
- 写：保留其余所有行（注释、顺序、`export ` 前缀、不认识的键）；已有未注释的同名行就地替换（重复的同名行删掉，只留一行），
  模板里注释掉的 `# KEY=` 不动、在末尾追加。值需要时加单引号并转义；写完用 python-dotenv 读回核对，对不上就不替换文件。
  原子写（同目录临时文件 0o600 + os.replace），结果权限一定 600；目录加 flock；**不留任何备份**（备份就是一份明文密钥）。
- 只 import 标准库、python-dotenv 和 paths：worktree.py / home.py 也用它。
"""

from __future__ import annotations

import contextlib
import os
import re
from collections.abc import Collection, Iterator, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from tickersentinel import paths

ENV_FILE = ".env"
CUSTOM_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*_API_KEY$")  # 大模型档案的自定义密钥名（api_key_env）
_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_BARE_VALUE = re.compile(r"^[A-Za-z0-9_./:@+=,%-]*$")  # 不用加引号的值（不含空格、#、引号、$、反斜杠）
_EXPORT = re.compile(r"^\s*export\s+")
# python-dotenv 读取时会展开 ${VAR}（不管单双引号都展开，也没有转义写法）：这样的值写进去读不回原样
_INTERPOLATION = re.compile(r"\$\{[^}:]*(?::-[^}]*)?\}")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$")
CONTACT_KEYS = ("SEC_EDGAR_USER_AGENT", "BLS_USER_AGENT")
CONTACT_PREFIX = "tickersentinel"
TAIL_MIN_LENGTH = 12  # 密钥至少这么长才显示末 4 位（太短的显示末几位等于泄露大半）


class EnvError(ValueError):
    """名字 / 值不合法，或写入后读回对不上。没有改文件。"""


@dataclass(frozen=True)
class EnvKey:
    name: str
    group: str  # contact / llm / sources / notify
    label: str
    help: str = ""
    link: str = ""  # 去哪申请
    secret: bool = True  # True：只显示填没填和末 4 位，从不回显
    personal: bool = False  # 含个人信息（邮箱、open_id）
    pattern: str | None = None  # 值必须匹配的正则（re.search）

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


ENV_KEYS: tuple[EnvKey, ...] = (
    EnvKey("SEC_EDGAR_USER_AGENT", "contact", "SEC 联系方式",
           "SEC 要求请求头带联系邮箱，格式“项目名 + 邮箱”。不填可能被 SEC 限流或拒绝，公告、Form 144、6-K 会缺。",
           secret=False, personal=True),
    EnvKey("BLS_USER_AGENT", "contact", "BLS 联系方式",
           "美国劳工统计局（BLS）同样要求联系邮箱。不填则事件日历里没有 CPI / PPI / 非农 / JOLTS 的发布日程。",
           secret=False, personal=True),
    EnvKey("ANTHROPIC_API_KEY", "llm", "Anthropic API Key", "用 Claude 写简报、归因、对话时需要；按用量计费。",
           link="https://console.anthropic.com"),
    EnvKey("OPENAI_API_KEY", "llm", "OpenAI API Key", "用 OpenAI 模型时需要；按用量计费。",
           link="https://platform.openai.com"),
    EnvKey("FINNHUB_API_KEY", "sources", "Finnhub API Key", "公司新闻和财报日历（免费注册）。不填少一个新闻源。",
           link="https://finnhub.io"),
    EnvKey("ALPACA_API_KEY_ID", "sources", "Alpaca Key ID",
           "行情兜底、日线官方收盘价、成交量修补（免费账户即可）。Key ID 和 Secret 两项都要。", link="https://alpaca.markets"),
    EnvKey("ALPACA_API_SECRET_KEY", "sources", "Alpaca Secret Key", "和 Key ID 配对。", link="https://alpaca.markets"),
    EnvKey("FEISHU_APP_ID", "notify", "飞书 App ID", "飞书自建应用的 App ID（cli_ 开头）：推送、对话、日历 / 表格同步都要。",
           link="https://open.feishu.cn/app"),
    EnvKey("FEISHU_APP_SECRET", "notify", "飞书 App Secret", "和 App ID 配对。", link="https://open.feishu.cn/app"),
    EnvKey("FEISHU_CHAT_ID", "notify", "飞书会话 ID",
           "推送和对话发往的会话（oc_ 开头）。用“绑定飞书”流程自动获取，不用手抄。", link="https://open.feishu.cn/app",
           secret=False, pattern=r"^oc_"),
    EnvKey("FEISHU_OWNER_OPEN_ID", "notify", "飞书主人 open_id",
           "会话是群聊时只回答这个人（ou_ 开头）；也是日历 / 表格共享给谁。单聊不用填。", link="https://open.feishu.cn/app",
           secret=False, personal=True, pattern=r"^ou_"),
    EnvKey("OPENDART_API_KEY", "sources", "OpenDART API Key",
           "韩国 DART 公告、业绩说明会时间、内部人交易计划（首尔代码 .KS / .KQ 用；免费申请）。",
           link="https://opendart.fss.or.kr"),
)

_BY_NAME = {k.name: k for k in ENV_KEYS}


def env_key(name: str) -> EnvKey | None:
    return _BY_NAME.get(name)


def is_custom_key(name: str) -> bool:
    return name not in _BY_NAME and bool(CUSTOM_KEY_RE.match(name))


def api_key_env_for(profile_name: str) -> str:
    """大模型档案名 → 默认的密钥变量名：deepseek → DEEPSEEK_API_KEY，my-router → MY_ROUTER_API_KEY。"""
    base = re.sub(r"[^A-Z0-9]+", "_", profile_name.upper()).strip("_")
    if not base or not base[0].isalpha():
        base = "LLM_" + base if base else "LLM"
    return f"{base}_API_KEY"


def tail_of(value: str | None) -> str | None:
    if not value or len(value) < TAIL_MIN_LENGTH:
        return None
    return value[-4:]


def default_env_path() -> Path:
    return paths.HOME / ENV_FILE


def _quote(value: str) -> str:
    """写进 .env 的值：简单的原样写，其余加单引号（反斜杠、单引号转义；python-dotenv 的单引号解析认这两种转义）。"""
    if _BARE_VALUE.match(value):
        return value
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


class EnvFile:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path is not None else default_env_path()

    # ───────── 读 ─────────

    def values(self) -> dict[str, str]:
        """文件里所有键的值（python-dotenv 的解析；没有值的行算空字符串）。只给内核用，别交给界面。"""
        if not self.path.exists():
            return {}
        from dotenv import dotenv_values

        return {k: (v or "") for k, v in dotenv_values(self.path).items()}

    def status(self, extra: Collection[str] = ()) -> dict[str, dict[str, Any]]:
        """{name: {"set", "tail", "value"}}：ENV_KEYS 全部列出，文件里出现的自定义 *_API_KEY 也列（按密钥处理）。
        extra：另外要列的键名（按密钥处理；设置页传大模型档案手写的 api_key_env，比如 DEEPSEEK_TOKEN）。
        密钥只给 tail（长度 ≥ 12 时末 4 位，否则 None），value 一律 None；非密钥给 value。"""
        vals = self.values()
        out: dict[str, dict[str, Any]] = {}
        names = [k.name for k in ENV_KEYS] + sorted(n for n in vals if is_custom_key(n))
        names += sorted(n for n in set(extra) if n not in names and _KEY_RE.match(n))
        for name in names:
            v = vals.get(name) or ""
            key = _BY_NAME.get(name)
            secret = key.secret if key is not None else True
            out[name] = {"set": bool(v.strip()), "tail": tail_of(v.strip()) if secret else None,
                         "value": None if secret else (v or None)}
        return out

    # ───────── 写 ─────────

    def _check(self, name: str, value: str | None, extra_keys: Collection[str]) -> None:
        if not _KEY_RE.match(name):
            raise EnvError(f"变量名不合法：{name!r}")
        key = _BY_NAME.get(name)
        if key is None and name not in extra_keys and not CUSTOM_KEY_RE.match(name):
            raise EnvError(f"{name} 不是可以在这里设置的变量（只认 {', '.join(_BY_NAME)}，以及大模型档案的 <名字>_API_KEY）")
        if value is None:
            return
        if not isinstance(value, str):
            raise EnvError(f"{name} 的值应该是字符串")
        if any(c in value for c in "\r\n\0"):
            raise EnvError(f"{name} 的值里不能有换行")
        if _INTERPOLATION.search(value):
            raise EnvError(f"{name} 的值里不能有 ${{…}}（python-dotenv 读取时会当成变量展开）")
        if key is not None and key.pattern and value.strip() and not re.search(key.pattern, value.strip()):
            raise EnvError(f"{key.label}（{name}）格式不对：应该匹配 {key.pattern}")

    def update(self, changes: Mapping[str, str | None], *, extra_keys: Collection[str] = ()) -> list[str]:
        """改 .env 里的几个键。None = 清空（保留 `KEY=` 行，值置空；文件里本来没有的不加）。
        extra_keys：额外放行的键名（内部用，例如 tsen migrate / sandbox 写 TICKERSENTINEL_SETTINGS）。
        返回真正变了的键名（按 changes 的顺序）。名字 / 值不合法、写后读回对不上抛 EnvError，文件不动。"""
        clean: dict[str, str | None] = {}
        for name, value in changes.items():
            self._check(name, value, extra_keys)
            clean[name] = value.strip() if isinstance(value, str) else None
        if not clean:
            return []
        target = self.path.resolve() if self.path.is_symlink() else self.path
        target.parent.mkdir(parents=True, exist_ok=True)
        with _dir_lock(target.parent):
            from dotenv import dotenv_values
            from dotenv.parser import parse_stream

            raw = target.read_text(encoding="utf-8") if target.exists() else ""
            before = {k: (v or "") for k, v in dotenv_values(target).items()} if target.exists() else {}
            changed = [n for n, v in clean.items()
                       if (n in before and before[n] != (v or "")) or (n not in before and v)]
            if not changed:
                return []
            pieces: list[str] = []
            done: set[str] = set()
            import io

            for binding in parse_stream(io.StringIO(raw)):
                text = binding.original.string
                name = binding.key
                if name is not None and not binding.error and name in clean:
                    if name in done:  # 重复的同名行：python-dotenv 取最后一行，这里只留替换后的那一行
                        continue
                    done.add(name)
                    pieces.append(_replace_line(text, name, _quote(clean[name] or "")))
                    continue
                pieces.append(text)
            new = "".join(pieces)
            tail = [n for n in clean if n not in done and clean[n]]
            if tail:
                if new and not new.endswith("\n"):
                    new += "\n"
                new += "".join(f"{n}={_quote(clean[n] or '')}\n" for n in tail)
            self._verify(new, before, clean)
            _atomic_write(target, new)
        return [n for n in clean if n in changed]

    def _verify(self, text: str, before: dict[str, str], clean: Mapping[str, str | None]) -> None:
        """新内容按 python-dotenv 读回：改的键是新值，没改的键和原来一样。"""
        import io

        from dotenv import dotenv_values

        after = {k: (v or "") for k, v in dotenv_values(stream=io.StringIO(text)).items()}
        for name, value in clean.items():
            if after.get(name, "") != (value or ""):
                raise EnvError(f"{name} 写进去后读回来不一样，没有写入（值里有 python-dotenv 处理不了的字符？）")
        for name, value in before.items():
            if name not in clean and after.get(name) != value:
                raise EnvError(f"写入会改动 {name} 的读取结果，没有写入")


def _line_parts(text: str) -> tuple[str, str, str, str]:
    """一个 binding 的原文 → (前导空白（含前面的空行）, export 前缀, 行尾注释（含前面的空白）, 行尾换行)。
    python-dotenv 把键前面的空行算进这个 binding；照它的解析走一遍，找出值在哪里结束、注释从哪里开始。"""
    import io

    from dotenv import parser as dp

    bom = "\ufeff" if text.startswith("\ufeff") else ""
    body = text[len(bom):]
    lead = re.match(r"\s*", body).group()
    m = _EXPORT.match(body)
    export = body[len(lead):m.end()] if m else ""
    newline = re.search(r"(\r\n|\n|\r)?$", body).group()
    comment = ""
    try:
        r = dp.Reader(io.StringIO(body))
        r.read_regex(dp._multiline_whitespace)
        r.read_regex(dp._export)
        dp.parse_key(r)
        r.read_regex(dp._whitespace)
        if r.peek(1) == "=":
            (eq,) = r.read_regex(dp._equal_sign)
            if r.peek(1) not in ("'", '"', "", "\n", "\r") and not (len(eq) > 1 and r.peek(1) == "#"):
                # 没加引号的值：python-dotenv 把整行读进来，再按“空白 + #”切掉注释（parse_unquoted_value）
                (part,) = r.read_regex(dp._unquoted_value)
                found = re.search(r"\s+#.*", part)
                comment = found.group() if found else ""
            else:
                if not (len(eq) > 1 and r.peek(1) == "#"):
                    dp.parse_value(r)
                start = r.position.chars
                r.read_regex(dp._comment)
                comment = body[start:r.position.chars]
            if comment and not comment[0].isspace():  # `KEY=   # 说明`：空白算在等号里；新值不加空白会把 # 读进值
                comment = (eq[1:] or " ") + comment
    except Exception:  # python-dotenv 内部接口变了：只是不保留注释
        comment = ""
    return bom + lead, export, comment, newline


def _replace_line(text: str, name: str, quoted: str) -> str:
    """就地替换一行：保留前面的空行 / 缩进、export 前缀、行尾注释，只换值。"""
    lead, export, comment, newline = _line_parts(text)
    return f"{lead}{export}{name}={quoted}{comment}{newline}"


@contextlib.contextmanager
def _dir_lock(directory: Path) -> Iterator[None]:
    """对 .env 所在的目录加排他锁（不另建锁文件；.env 本身会被 os.replace 换掉，锁它没用）。没有 fcntl 时只能不加锁。"""
    try:
        import fcntl
    except ImportError:
        yield
        return
    fd = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _atomic_write(path: Path, text: str) -> None:
    """同目录临时文件（一开始就是 0o600）→ fsync → os.replace。结果权限 600，不管原文件、umask 是什么。"""
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{os.urandom(4).hex()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        try:
            os.write(fd, text.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


# ───────── 联系邮箱（SEC / BLS 两个 user agent 一次填） ─────────

def contact_email(email: str) -> dict[str, str]:
    """邮箱 → {"SEC_EDGAR_USER_AGENT": "tickersentinel 邮箱", "BLS_USER_AGENT": 同}。格式不对抛 EnvError。"""
    email = (email or "").strip()
    if not EMAIL_RE.match(email):
        raise EnvError(f"邮箱格式不对：{email!r}")
    ua = f"{CONTACT_PREFIX} {email}"
    return {k: ua for k in CONTACT_KEYS}


def contact_email_of(status: Mapping[str, Mapping[str, Any]]) -> str | None:
    """从 status() 的结果里认出联系邮箱（给界面回显）：SEC 优先，其次 BLS。"""
    for name in CONTACT_KEYS:
        value = (status.get(name) or {}).get("value") or ""
        for token in re.split(r"[\s()<>;,]+", value):
            if EMAIL_RE.match(token):
                return token
    return None


# ───────── 进程内生效 ─────────

def apply_to_process(changes: Mapping[str, str | None], settings: Any = None) -> None:
    """把改动写进 os.environ（None / 空 → 删掉），并按新环境重建 settings.secrets。
    原地改原来那个 Secrets 对象的字段（不换对象）：构造时存了 settings.secrets 引用的模块也能看到新值。"""
    for name, value in changes.items():
        if value is None or not str(value).strip():
            os.environ.pop(name, None)
        else:
            os.environ[name] = str(value).strip()
    if settings is None:
        return
    from tickersentinel.config import Secrets

    fresh = Secrets.from_env()
    current = getattr(settings, "secrets", None)
    if isinstance(current, Secrets):
        for name in type(fresh).model_fields:
            setattr(current, name, getattr(fresh, name))
    else:
        settings.secrets = fresh
