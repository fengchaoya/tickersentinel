"""把方案写进配置（tsen scope add / remove / undo，飞书 /scope）。

- 写之前把要改的文件备份到 data/scope_history/<时间>-<动作>-<代码>/（data/ 不进 git），写完立刻重新读一遍配置，
  读不通就自动还原；undo 还原最近一次（新建的主题文件删掉，改过的文件换回原样）。
- assets.yaml 用 ruamel.yaml 读写（保留注释和格式；原样读写一字不差，只多出新加的那一项）；移除持仓时只删那一项自己的行，
  前后的注释不动。新主题写成 config/themes/<主题>.yaml，开头注明是哪天根据什么数据生成的。
- 卖掉某个主题的最后一只持仓时，主题文件留着（不生效，以后再买可以直接用）。
- 写入只有一个入口 `ScopeEditor.commit(意图, 预期)`（飞书 /scope、命令行 tsen scope、网页灵敏度页共用）：按磁盘上现在的配置
  重新算一遍改动 → 和读者看到的预览比对 → 核对出方案之后文件没被改过（Change.base 记的指纹）→ 加锁写入；预览模式（readonly）在这里统一拒绝。
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import re
import shutil
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from tickersentinel.config import DEFAULT_THEME, Settings, exchange_of, is_pseudo, is_us_symbol, load_settings
from tickersentinel.scope.discover import MARKET, PEER_WINDOW, Proposal, short_name, single_alert
from tickersentinel.timeutil import utcnow

HISTORY_DIR = "scope_history"
MAX_HISTORY = 30
LOCK_FILE = ".lock"
READONLY_MESSAGE = "预览模式不写配置（tsen web --preview、tsen ask 不加 --keep）：要写入请在飞书里发同样的命令，或用 tsen scope / tsen run 打开的网页"


class ScopeEditError(Exception):
    pass


class ScopeConflict(ScopeEditError):
    """出方案（读者看到预览）之后配置被别处改过：重新算出来的和预览不一样，或文件指纹变了。没有写入。"""


@dataclass
class Committed:
    """commit 的结果。change 为 None：没有写（现在的配置已经是目标那样了，或者是撤销）。"""

    summary: str
    settings: Settings
    change: "Change | None" = None


@dataclass
class Change:
    action: str  # add / remove / tune / edit
    symbol: str
    summary: str
    files: dict[str, str]  # 路径 → 写入后的完整内容
    created: list[str] = field(default_factory=list)  # 新建的文件（撤销时删掉）
    # 出方案时读到的每个文件的指纹（sha256；None = 当时还不存在）：apply 写之前逐个核对，不一致说明之后被别处改过，拒绝写入。
    # None 表示不核对（手工构造的 Change）
    base: dict[str, str | None] | None = None

    def describe(self) -> str:
        lines = [self.summary]
        for path in self.files:
            p = Path(path)
            lines.append(f"- {'新建' if path in self.created else '修改'} {p.parent.name}/{p.name}")
        return "\n".join(lines)


def _num(x: float) -> float | int:
    return int(x) if float(x) == int(x) else float(x)


def _q(x: Any) -> str:
    return json.dumps(x, ensure_ascii=False)


def _comment(x: Any) -> str:
    """要拼进 YAML 注释的文字：换行、制表等控制字符换成空格（候选的理由、主题名带换行时，否则会另起一行变成顶层键或读不通，scope-6）。"""
    return re.sub(r"\s+", " ", "".join(c if c.isprintable() else " " for c in str(x))).strip()


def _flow(d: dict[str, list[str]]) -> str:
    return "{" + ", ".join(f"{k}: [{', '.join(_q(v) for v in vs)}]" for k, vs in d.items()) + "}"


def _flow_alert(alert: dict[str, Any]) -> str:
    """{"rapid_pct": {5: 1.9, ...}, "day_pct": [6, 10]} → YAML 行内写法。"""
    parts = []
    if alert.get("rapid_pct"):
        parts.append("rapid_pct: {" + ", ".join(f"{k}: {v:g}" for k, v in sorted(alert["rapid_pct"].items())) + "}")
    if alert.get("day_pct"):
        parts.append("day_pct: [" + ", ".join(f"{v:g}" for v in alert["day_pct"]) + "]")
    return "{" + ", ".join(parts) + "}"


def theme_yaml(p: Proposal, today: str) -> str:
    """新主题文件的内容（带上实测数字作为注释，以后重新校准时有参照）。"""
    out = [f"# 主题「{_comment(p.theme_name)}」：{today} 由 tsen scope 在新增持仓 {_comment(p.symbol)} 时根据近一年日线生成，可以手工修改。",
           "# 字段说明见 memory.yaml 的开头。下面行尾的数字是生成时的实测值（会随行情阶段变化）："]
    if p.bench_scores:
        top = "、".join(f"{k} {v:.2f}" for k, v in sorted(p.bench_scores.items(), key=lambda kv: -kv[1])[:5])
        out.append(f"#   板块基准 R²：{top}")
    out += ["", f"name: {_q(p.theme_name)}"]
    if p.focus:
        out.append(f"focus: {_q(p.focus)}")
    out.append(f"benchmark: {p.benchmark}" + ("                # 下面 peers 里美股的等权篮子" if p.benchmark == "basket" else ""))
    peers = p.chosen("peers")
    if peers:
        out += ["", f"peers:                         # 剔除大盘（{MARKET}）后的残差相关，近 {PEER_WINDOW} 个交易日"]
        out += [f"  {_q(x.symbol)}: {_q(x.name or x.symbol)}" + (f"   # {x.score:.2f}" if x.score is not None else "") for x in peers]
    night = p.chosen("overnight")
    if night:
        out += ["", f"overnight:                      # 夜间信号：当天涨跌与 {p.symbol} 次日开盘跳空的偏相关（剔除前一天涨跌）"]
        # 同一交易所 2 只以上会合成篮子触发（成分只跑“个股特异”）：阈值写给篮子（overnight_alert，按篮子的日波动换算），
        # 单独成组的才写自己的 alert（按它自己的日波动，scope-9）
        by_ex = Counter(exchange_of(x.symbol) for x in night)
        pooled = bool(p.overnight_alert) and any(n >= 2 for ex, n in by_ex.items() if ex)
        for x in night:
            # 读者用“加上”加回的样本不足候选没有分数（score 为 None）：注释里只写天数
            stat = f"{x.score:.2f}，{x.n} 天" if x.score is not None else f"样本不足，{x.n} 天"
            own = single_alert(p, x) if by_ex.get(exchange_of(x.symbol), 0) < 2 else None
            if own:
                out.append(f"  {_q(x.symbol)}: {{name: {_q(x.name or x.symbol)}, alert: {_flow_alert(own)}}}   # {stat}")
            else:
                out.append(f"  {_q(x.symbol)}: {_q(x.name or x.symbol)}   # {stat}")
        if pooled:
            out.append(f"overnight_alert: {_flow_alert(p.overnight_alert)}   # 同一交易所的几只合成篮子触发：按篮子的日波动换算")
    cats = p.chosen("catalysts")
    if cats:
        out += ["", "catalysts:                      # 大客户 / 供应商：只进事件日历和归因"]
        out += [f"  {_q(x.symbol)}: {_q(x.name or x.symbol)}" + (f"   # {_comment(x.note)[:40]}" if _comment(x.note) else "") for x in cats]
    if p.news:
        out += ["", "news:"] + [f"  {k}: [{', '.join(_q(v) for v in vs)}]" for k, vs in p.news.items()]
    if p.indicators:
        out += ["", "indicators:"]
        for i in p.indicators:
            out.append("  - {" + ", ".join(f"{k}: {_q(v) if isinstance(v, str) else v}" for k, v in i.items()) + "}")
    return "\n".join(out) + "\n"


def _yaml():
    from ruamel.yaml import YAML

    y = YAML()
    y.preserve_quotes = True
    y.width = 4096
    y.indent(mapping=2, sequence=4, offset=2)
    return y


def add_asset_text(text: str, entry: dict[str, Any], comment: str) -> str:
    """在 assets.yaml 的 assets 列表末尾加一项（保留原有注释和格式）。"""
    from ruamel.yaml.comments import CommentedMap, CommentedSeq

    y = _yaml()
    data = y.load(text) if text.strip() else None
    if data is None:
        data = CommentedMap()
    if "assets" not in data or data["assets"] is None:
        data["assets"] = CommentedSeq()
    seq = data["assets"]
    item = CommentedMap()
    for k, v in entry.items():
        if isinstance(v, dict):
            m = CommentedMap()
            for kk, vv in v.items():
                if isinstance(vv, list):
                    sq = CommentedSeq(vv)
                    sq.fa.set_flow_style()
                    m[kk] = sq
                elif isinstance(vv, dict):
                    mm = CommentedMap(vv)
                    mm.fa.set_flow_style()
                    m[kk] = mm
                else:
                    m[kk] = vv
            m.fa.set_flow_style()
            item[k] = m
        else:
            item[k] = v
    seq.append(item)
    seq.yaml_set_comment_before_after_key(len(seq) - 1, before=comment, indent=2)
    buf = io.StringIO()
    y.dump(data, buf)
    return buf.getvalue()


def _entry_pattern(symbol: str) -> re.Pattern:
    """assets 列表里 symbol 那一项的起始行：块格式 “- symbol: X” 或单行 “- {symbol: X, …}”，代码可以带引号。"""
    return re.compile(r"^(?P<indent>[ \t]*)-[ \t]+(?:\{[ \t]*)?symbol:[ \t]*['\"]?" + re.escape(symbol)
                      + r"['\"]?[ \t]*(?:[,}#]|$)")


def remove_asset_text(text: str, symbol: str) -> str:
    """删掉 assets.yaml 里 symbol 那一项自己的行（缩进比“- ”深的续行），前后的注释不动；
    紧挨着它上面那行如果是 tsen scope 加的标记注释，也一起删。"""
    lines = text.splitlines(keepends=True)
    pat = _entry_pattern(symbol)
    start = next((i for i, ln in enumerate(lines) if pat.match(ln)), None)
    if start is None:
        raise ScopeEditError(f"assets.yaml 里没找到 {symbol}")
    col = len(pat.match(lines[start]).group("indent"))

    def indent(ln: str) -> int:
        return len(ln) - len(ln.lstrip(" \t"))

    def loose(ln: str) -> bool:  # 空行、和“- ”同列或更浅的注释：本身看不出属于哪一项
        return not ln.strip() or (ln.lstrip().startswith("#") and indent(ln) <= col)

    end = start + 1
    while end < len(lines):
        ln = lines[end]
        if loose(ln):
            # 项内的空行 / 注释：看后面第一行真正的内容，缩进比“- ”深就还是这一项的（一起删），否则这一项到此为止
            nxt = next((j for j in range(end + 1, len(lines))
                        if lines[j].strip() and not lines[j].lstrip().startswith("#")), None)
            if nxt is None or indent(lines[nxt]) <= col:
                break
            end = nxt + 1
            continue
        if indent(ln) <= col:
            break
        end += 1
    if start > 0 and "由 tsen scope 加入" in lines[start - 1] and lines[start - 1].lstrip().startswith("#"):
        start -= 1
    return "".join(lines[:start] + lines[end:])


def _check_removed(old: str, new: str, symbol: str) -> None:
    """结构核对：删完后的 assets.yaml 必须正好等于原来去掉 symbol 那一项（其他项一个字段都不能变）。
    按行删的 remove_asset_text 遇到少见的写法可能把半截留给上一项，只靠“写完能读通”查不出来。"""
    import yaml

    try:
        a, b = yaml.safe_load(old) or {}, yaml.safe_load(new) or {}
    except yaml.YAMLError as exc:
        raise ScopeEditError(f"删掉 {symbol} 之后 assets.yaml 读不通（{type(exc).__name__}）：请手工删掉那一项") from exc
    items = list(a.get("assets") or [])
    hit = next((k for k, it in enumerate(items)
                if isinstance(it, dict) and str(it.get("symbol", "")).upper() == symbol.upper()), None)
    if hit is not None:
        items.pop(hit)
    if hit is None or items != list(b.get("assets") or []) or {k: v for k, v in a.items() if k != "assets"} != {
            k: v for k, v in b.items() if k != "assets"}:
        raise ScopeEditError(f"自动删除 {symbol} 没把握（assets.yaml 的写法特殊，删完后别的项也变了）：没有改动，请手工删掉那一项")


def convert_watch_text(text: str, symbol: str, entry: dict[str, Any]) -> str:
    """assets.yaml 里已有的只盯盘资产改成持仓：去掉 holding: false，按方案补上主题、检索词、警报标准；
    这一项原有的其他字段（名称、类别、underlying、注释……）原样保留。"""
    from ruamel.yaml.comments import CommentedMap, CommentedSeq

    y = _yaml()
    data = y.load(text)
    item = next((i for i in (data.get("assets") or []) if isinstance(i, dict)
                 and str(i.get("symbol", "")).upper() == symbol.upper()), None)
    if item is None:
        raise ScopeEditError(f"assets.yaml 里没找到 {symbol}")

    def flow(v: Any) -> Any:
        if isinstance(v, dict):
            m = CommentedMap((k, flow(x)) for k, x in v.items())
            m.fa.set_flow_style()
            return m
        if isinstance(v, list):
            sq = CommentedSeq(v)
            sq.fa.set_flow_style()
            return sq
        return v

    def put(key: str, value: Any) -> None:
        """设一个键：已有的原地改；新加的放在最后一个键前面（最后一个键后面的整段注释在 ruamel 里挂在它身上，
        直接追加会把新键排到那段注释——往往是下一段被注释掉的示例——后面去）。"""
        if key in item or not item:
            item[key] = value
            return
        last = list(item.keys())[-1]
        item.insert(len(item) - 1 if last in item.ca.items else len(item), key, value)

    if "holding" in item:
        del item["holding"]  # 默认就是持仓
    theme = entry.get("theme")
    if theme:
        key = "themes" if "themes" in item else "theme"
        have = item.get(key)
        have = [] if have is None else [str(have)] if isinstance(have, str) else [str(t) for t in have]
        if theme not in have:
            put(key, theme if not have else flow([theme, *have]))  # 方案的主题作主主题（决定板块基准）
    if entry.get("queries") and not item.get("queries"):
        put("queries", flow(entry["queries"]))
    if entry.get("alert"):
        alert = item.get("alert")
        if not isinstance(alert, dict):
            alert = flow({})
            put("alert", alert)
        if "day_pct" in entry["alert"] and "levels_pct" in alert:
            del alert["levels_pct"]
        for k, v in entry["alert"].items():
            alert[k] = flow(v)
    buf = io.StringIO()
    y.dump(data, buf)
    return buf.getvalue()


def read_versioned(path: Path) -> tuple[str | None, str | None]:
    """(文本, 指纹)：同一次读取；不存在时 (None, None)。指纹按原始字节算（和 _digest 一样），文本的换行统一成 \n（同 read_text）。"""
    if not path.exists():
        return None, None
    raw = path.read_bytes()
    return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n"), hashlib.sha256(raw).hexdigest()


def _same_rules(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """两份 {"rapid_pct": {窗口: %}, "day_pct": [...]} 是否一样（JSON 往返后窗口是字符串、数字是 int / float 都算一样）。"""
    def norm(d: dict[str, Any]) -> tuple:
        return (tuple(sorted((int(w), float(v)) for w, v in (d.get("rapid_pct") or {}).items())),
                tuple(sorted(float(x) for x in d.get("day_pct") or [])))
    return norm(a) == norm(b)


class ScopeEditor:
    def __init__(self, settings: Settings, data_dir: Path | None = None, *, readonly: bool = False):
        self.settings = settings
        self.cfg_path, self.assets_path, self.themes_dir = settings.paths
        self.data_dir = Path(data_dir) if data_dir else settings.resolve_path(settings.storage.sqlite_path).parent
        self.history_dir = self.data_dir / HISTORY_DIR
        self.readonly = readonly  # 预览模式：出方案可以，写入 / 撤销一律拒绝

    def _writable(self) -> None:
        if self.readonly:
            raise ScopeEditError(READONLY_MESSAGE)

    @contextlib.contextmanager
    def _lock(self) -> Iterator[None]:
        """跨进程串行化“核对 → 备份 → 写入 → 验证”（tsen run 里的飞书、tsen web、终端里的 tsen scope 可能同时写）。"""
        self.history_dir.mkdir(parents=True, exist_ok=True)
        try:
            import fcntl
        except ImportError:  # 没有 fcntl 的平台：不加锁（只靠指纹核对）
            yield
            return
        with open(self.history_dir / LOCK_FILE, "a+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    # ───────── 生成改动 ─────────

    def plan_add(self, p: Proposal) -> Change:
        u = self.settings.universe
        if p.symbol in u.symbols:
            raise ScopeEditError(f"{p.symbol} 已经是持仓")
        today = utcnow().astimezone(self.settings.tz).strftime("%Y-%m-%d")
        files: dict[str, str] = {}
        created: list[str] = []
        base: dict[str, str | None] = {}
        if p.new_theme:
            path = self.themes_dir / f"{p.theme_key}.yaml"
            if path.exists():
                raise ScopeEditError(f"主题文件 {path.name} 已经存在：换个主题名，或用 --theme {p.theme_key} 并入它")
            files[str(path)] = theme_yaml(p, today)
            created.append(str(path))
            base[str(path)] = None  # 写入时还必须不存在
        entry: dict[str, Any] = {"symbol": p.symbol, "name": short_name(p.name), "class": p.asset_class}
        if p.theme_key and p.theme_key != DEFAULT_THEME:
            entry["theme"] = p.theme_key
        if p.queries:
            entry["queries"] = p.queries
        alert: dict[str, Any] = {}
        rules = self.settings.rules_for(p.symbol)
        if p.rapid and dict(p.rapid) != dict(rules.min_move_pct):
            alert["rapid_pct"] = {int(w): _num(v) for w, v in p.rapid.items()}
        if p.day_pct and list(p.day_pct) != list(rules.day_pct):
            alert["day_pct"] = [_num(x) for x in p.day_pct]
        if alert:
            entry["alert"] = alert
        text, digest = read_versioned(self.assets_path)
        base[str(self.assets_path)] = digest
        where = (f"新建主题「{p.theme_name}」（{p.theme_key}.yaml）" if p.new_theme
                 else f"并入主题「{p.theme_name}」")
        watched = next((i for i in u.watchlist if i.symbol.upper() == p.symbol.upper()), None)
        if watched is not None and text is not None:
            # assets.yaml 里已经有这只（只盯盘）：把那一项改成持仓，不再追加一项（同一代码两项会被检测两遍）
            files[str(self.assets_path)] = convert_watch_text(text, watched.symbol, entry)
            return Change("add", watched.symbol, f"把 {watched.symbol} 从只盯盘改成持仓，{where}", files, created, base)
        files[str(self.assets_path)] = add_asset_text(text or "assets:\n", entry,
                                                      f"{today} 由 tsen scope 加入（主题 {p.theme_key}）")
        return Change("add", p.symbol, f"新增持仓 {p.symbol}，{where}", files, created, base)

    def plan_remove(self, symbol: str) -> Change:
        u = self.settings.universe
        sym = symbol.strip().upper()
        inst = next((i for i in u.watchlist if i.symbol.upper() == sym), None)
        if inst is None:
            auto = u.find(sym)
            if auto is not None and auto.origin == "theme":
                raise ScopeEditError(f"{sym} 是主题「{u.theme_of(sym).name}」的夜间信号，不在 assets.yaml 里：要去掉就改主题文件的 overnight")
            raise ScopeEditError(f"{sym} 不在 assets.yaml 里（tsen scope 查看现在的范围）")
        text, digest = read_versioned(self.assets_path)
        if text is None:
            raise ScopeEditError(f"找不到 {self.assets_path}")
        new = remove_asset_text(text, inst.symbol)
        _check_removed(text, new, inst.symbol)
        summary = f"移除 {inst.symbol}（{inst.name}）"
        for key in inst.themes:
            rest = [s for s in u.theme_holdings(key) if s != inst.symbol]
            if not rest and key in u.themes:
                summary += f"；主题「{u.themes[key].name}」不再有持仓，整体停用（文件保留，以后可以再用）"
        return Change("remove", inst.symbol, summary, {str(self.assets_path): new}, base={str(self.assets_path): digest})

    # ───────── 写入 / 撤销 ─────────

    async def commit(self, intent: dict[str, Any], expected: dict[str, Any] | None = None) -> Committed:
        """写配置的统一入口（飞书 /scope 确认、命令行 tsen scope、网页灵敏度页和持仓页）。

        intent：读者确认的意图（存意图而不是算好的文件内容）——
          {"kind": "add", "proposal": Proposal.to_dict()} / {"kind": "remove", "symbol": 代码}
          {"kind": "tune", "target": 代码, "day": [...], "rapid": {窗口: %，0 = 去掉这一档}}（tune_intent(plan)：完整的目标值）
          {"kind": "edit", "symbol": 代码, "asset": {...}, "themes": {主题: {...}}}（持仓页“编辑”：scope/details.plan_edit）
          {"kind": "undo", "force": bool}
        expected：读者看到的预览——"base"：出方案时文件的指纹（Change.base）；"rules"：tune 预览里的“改后”；
          "summary" / "at"：undo 预览里要撤销的那一次。
        步骤：预览模式拒绝 → 按磁盘上现在的配置重算（不用内存里可能过期的那份）→ 和预览比对 → apply 里加锁、核对指纹、写入。
        不一致抛 ScopeConflict，什么都不写。"""
        self._writable()
        expected = dict(expected or {})
        kind = intent.get("kind")
        if kind == "undo":
            hist = self.history()
            last = hist[-1] if hist else None
            for k in ("at", "summary"):
                if expected.get(k) is not None and (last is None or last.get(k) != expected[k]):
                    raise ScopeConflict(f"要撤销的「{expected.get('summary') or expected[k]}」已经不是最近一次改动了"
                                        f"（现在最近一次：{last['summary'] if last else '没有'}），没有撤销：请重新看一下再确认")
            msg, new = self.undo(force=bool(intent.get("force")))
            return Committed(msg, new)
        current = self.reload()
        fresh = ScopeEditor(current, self.data_dir)
        if kind == "add":
            prop = intent["proposal"]
            change = fresh.plan_add(prop if isinstance(prop, Proposal) else Proposal.from_dict(prop))
        elif kind == "remove":
            change = fresh.plan_remove(str(intent["symbol"]))
        elif kind == "tune":
            from tickersentinel.scope.tune import propose_tune, rules_text

            rapid = {int(w): float(v) for w, v in (intent.get("rapid") or {}).items()} or None
            plan = await propose_tune(current, str(intent["target"]), None, day=intent.get("day"), rapid=rapid,
                                      replay_days=0)
            if expected.get("old") is not None and not _same_rules(plan.old, expected["old"]):
                raise ScopeConflict(f"预览之后原来的标准变了（现在是 {rules_text(plan.old)}），没有写入：请重新出方案再确认")
            if expected.get("rules") is not None and not _same_rules(plan.new, expected["rules"]):
                raise ScopeConflict(f"预览之后标准变了（现在算出来是 {rules_text(plan.new)}），没有写入：请重新出方案再确认")
            if plan.change is None:
                return Committed("阈值已经是这样了，没有改动。", current)
            change = plan.change
        elif kind == "edit":
            from tickersentinel.scope.details import plan_edit

            change = plan_edit(current, str(intent["symbol"]), intent.get("asset"), intent.get("themes")).change
            if change is None:
                return Committed("和现在的配置一样，没有改动。", current)
        else:
            raise ScopeEditError(f"不认识的改动：{kind!r}")
        if expected.get("base") is not None:
            change.base = {**(change.base or {}), **expected["base"]}  # 按出方案那一刻的版本核对，不按重算时读到的
        new = self.apply(change)
        return Committed(change.summary, new, change)

    def apply(self, change: Change) -> Settings:
        """加锁 → 核对指纹 → 备份 → 写入 → 重新读配置验证；读不通就还原并报错。返回新的 Settings。
        读者确认过的改动请走 commit（先重算、和预览比对）；直接调 apply 只用于刚算出来的 change。"""
        self._writable()
        with self._lock():
            if change.base is not None:
                stale = [p for p, d in change.base.items() if _digest(Path(p)) != d]
                if stale:
                    raise ScopeConflict(f"出方案之后这些文件又被改过：{'、'.join(Path(p).name for p in stale)}；"
                                        "没有写入（照旧方案写会覆盖掉别处的改动），请重新出方案再确认")
            return self._apply(change)

    def _apply(self, change: Change) -> Settings:
        stamp = utcnow().strftime("%Y%m%d-%H%M%S-%f")  # 带微秒：同一秒里的两次改动不共用（覆盖）一个备份目录
        entry = self.history_dir / f"{stamp}-{change.action}-{re.sub(r'[^A-Za-z0-9]+', '_', change.symbol)}"
        entry.mkdir(parents=True, exist_ok=True)
        backups: dict[str, str | None] = {}
        for i, path in enumerate(change.files):
            src = Path(path)
            if src.exists():
                dst = entry / f"{i}-{src.name}"
                shutil.copy2(src, dst)
                backups[path] = dst.name
            else:
                backups[path] = None
        manifest = {"action": change.action, "symbol": change.symbol, "summary": change.summary,
                    "at": utcnow().isoformat(), "backups": backups, "created": change.created}
        (entry / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
        try:
            for path, content in change.files.items():
                Path(path).parent.mkdir(parents=True, exist_ok=True)
                Path(path).write_text(content, encoding="utf-8")
            new = self.reload()
        except Exception as exc:
            self._restore(entry)
            shutil.rmtree(entry, ignore_errors=True)
            raise ScopeEditError(f"写入后配置读不通，已还原：{type(exc).__name__}: {exc}") from exc
        # 记下写入后每个文件的指纹：撤销前核对，之后又被改过（手工编辑、git pull）就不整份覆盖
        manifest["written"] = {path: _digest(Path(path)) for path in change.files}
        (entry / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
        self._prune()
        return new

    def reload(self) -> Settings:
        new = load_settings(self.cfg_path, load_env=False)
        new.secrets = self.settings.secrets
        return new

    def _restore(self, entry: Path) -> None:
        manifest = json.loads((entry / "manifest.json").read_text(encoding="utf-8"))
        for path, backup in manifest["backups"].items():
            if backup is None:
                Path(path).unlink(missing_ok=True)
            else:
                shutil.copy2(entry / backup, path)

    def history(self) -> list[dict[str, Any]]:
        if not self.history_dir.is_dir():
            return []
        out = []
        for d in sorted(self.history_dir.iterdir()):
            m = d / "manifest.json"
            if m.exists():
                out.append({**json.loads(m.read_text(encoding="utf-8")), "dir": str(d)})
        # 按写入时刻排（目录名只到秒、同一秒里按代码的字母序，最近一次可能排错）
        out.sort(key=lambda h: (str(h.get("at") or ""), h["dir"]))
        return out

    def undo(self, *, force: bool = False) -> tuple[str, Settings]:
        """撤销最近一次改动。返回 (说明, 新的 Settings)。撤销是整份还原备份：那次改动之后文件又被改过的话，
        之后的改动会一起丢掉，所以先核对指纹，不一致就拒绝（force=True 照样还原）。"""
        self._writable()
        with self._lock():
            return self._undo(force=force)

    def _undo(self, *, force: bool) -> tuple[str, Settings]:
        hist = self.history()
        if not hist:
            raise ScopeEditError("没有可以撤销的改动")
        last = hist[-1]
        entry = Path(last["dir"])
        if foreign := self.foreign_paths(last):  # 加了 --force 也不行：撤销只还原这份配置自己的文件
            raise ScopeEditError(f"「{last['summary']}」改的不是现在这份配置的文件（{'、'.join(foreign)}），不能在这里撤销"
                                 f"（data/ 是从别处拷来的？备份在 {entry}）")
        if not force:
            written = last.get("written")
            if written is None:
                raise ScopeEditError(f"「{last['summary']}」是旧版本记下的，没有文件指纹，没法确认之后有没有再改过；"
                                     f"确定要整份还原就加 --force（备份在 {entry}）")
            changed = [p for p, d in written.items() if _digest(Path(p)) != d]
            if changed:
                raise ScopeEditError(f"「{last['summary']}」之后这些文件又被改过：{'、'.join(Path(p).name for p in changed)}；"
                                     f"撤销会把之后的改动一起丢掉。确定要还原就加 --force（备份在 {entry}）")
        self._restore(entry)
        try:
            new = self.reload()
        except Exception as exc:
            raise ScopeEditError(f"撤销后配置读不通：{type(exc).__name__}: {exc}（备份在 {entry}）") from exc
        shutil.rmtree(entry, ignore_errors=True)
        return f"已撤销：{last['summary']}", new

    def foreign_paths(self, entry: dict[str, Any]) -> list[str]:
        """一条改动记录里不属于现在这份配置的文件（不是这里的 assets.yaml，也不在这里的主题目录里）。
        tsen sandbox 把主目录的 data/（含 scope_history）拷进 worktree 时，记录里的绝对路径还指着主目录：
        照着还原就会改到主目录的配置，所以撤销前先核对。"""
        assets = self.assets_path.resolve()
        themes = Path(self.themes_dir).resolve()
        out = []
        for path in entry.get("backups") or {}:
            p = Path(path).resolve()
            if p != assets and p.parent != themes:
                out.append(str(path))
        return out

    def _prune(self) -> None:
        hist = self.history()
        for h in hist[:-MAX_HISTORY]:
            shutil.rmtree(h["dir"], ignore_errors=True)


def _digest(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def settings_after(settings: Settings, change: Change) -> Settings:
    """改动生效后的配置（写在临时目录里，不碰正式文件）：预览、回放用。"""
    import tempfile

    from tickersentinel.config import load_from

    cfg, assets, themes = settings.paths
    tmp = Path(tempfile.mkdtemp(prefix="tsen-scope-"))
    try:
        shutil.copy2(cfg, tmp / "settings.yaml")
        if assets.exists():
            shutil.copy2(assets, tmp / "assets.yaml")
        (tmp / "themes").mkdir()
        if themes.is_dir():
            for f in themes.glob("*.yaml"):
                shutil.copy2(f, tmp / "themes" / f.name)
        for path, content in change.files.items():
            p = Path(path)
            dst = tmp / "assets.yaml" if p == assets else tmp / "themes" / p.name
            dst.write_text(content, encoding="utf-8")
        try:
            new = load_from(tmp / "settings.yaml", tmp / "assets.yaml", tmp / "themes")
        except ValueError as exc:  # 含 pydantic 的 ValidationError：命令行、飞书 /scope 只认 ScopeEditError，不能冒出整段回溯
            raise ScopeEditError(f"这样改之后配置读不通，没有写入：{exc}") from exc
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    new.secrets = settings.secrets
    new._paths = settings.paths  # 指回正式文件：预览的配置只用来回放，不会被写回
    return new


async def replay_preview(settings_new: Settings, prices, symbols: list[str], days: int = 5) -> str:
    """按改动后的配置回放最近 days 个交易日，只看 symbols（新持仓及它的夜间信号）会推多少条。"""
    from collections import Counter

    from tickersentinel.jobs.replay import run_replay
    from tickersentinel.market_calendar import MarketCalendar

    res = await run_replay(settings_new, MarketCalendar(), prices, days, symbols)
    counts = Counter(a.symbol for _, a in res.alerts)
    if not res.segments:
        return f"回放：最近 {days} 个交易日没有可回放的时段"
    total = sum(counts.values())
    per = "、".join(f"{settings_new.universe.label(s)} {n} 条" for s, n in counts.most_common()) or "没有"
    return f"按建议的警报标准回放最近 {days} 个交易日：共 {total} 条（{per}）"


def describe_change_effects(old: Settings, new: Settings) -> list[str]:
    """改动前后范围的差别（多 / 少盯了哪些代码、哪些主题生效 / 停用），给读者确认用。"""
    ou, nu = old.universe, new.universe
    lines = []
    ot, nt = ({t.key for t in u.active_themes} - {DEFAULT_THEME} for u in (ou, nu))  # 默认主题 = 没归入主题，不算一个主题
    if nt - ot:
        lines.append("生效的主题：+" + "、".join(nu.themes[k].name for k in nt - ot))
    if ot - nt:
        lines.append("停用的主题：" + "、".join(ou.themes[k].name for k in ot - nt))
    om, nm = {i.symbol for i in ou.monitored}, {i.symbol for i in nu.monitored}
    if nm - om:
        lines.append("开始盯盘：" + "、".join(nu.display(s) for s in sorted(nm - om)))
    if om - nm:
        lines.append("不再盯盘：" + "、".join(ou.display(s) for s in sorted(om - nm)))
    oe, ne = set(ou.event_symbols), set(nu.event_symbols)
    if ne - oe:
        lines.append(f"事件日历多收集 {len(ne - oe)} 家：" + "、".join(sorted(ne - oe)[:12]))
    if oe - ne:
        lines.append(f"事件日历少收集 {len(oe - ne)} 家")
    us = [s for s in nu.intraday_symbols if s not in ou.intraday_symbols and is_us_symbol(s)]
    if us:
        lines.append(f"每分钟多取 {len(us)} 个美股代码的行情")
    lines += threshold_changes(old, new)
    return lines


def _rules_text(settings: Settings, symbol: str) -> dict[str, str]:
    r = settings.rules_for(symbol)
    if r.rules == ["idio"]:
        return {"单独大动": f"±{r.idiosyncratic.min_move_pct:g}%"}
    return {"全天": "/".join(f"{x:g}" for x in r.day_pct) + "%",
            "急涨急跌": "、".join(f"{w}分钟 {r.min_move_pct[w]:g}%" for w in r.windows_minutes),
            "z": f"{r.z_threshold:g}", "时段": settings.hours_for(symbol) if not is_pseudo(symbol) else ""}


def threshold_changes(old: Settings, new: Settings) -> list[str]:
    """两边都在盯的资产，警报标准有没有变（改了 assets.yaml / 主题文件里的阈值时告诉读者改成了什么）。"""
    both = [i.symbol for i in new.universe.monitored if old.universe.find(i.symbol) is not None
            and any(j.symbol == i.symbol for j in old.universe.monitored)]
    out = []
    for sym in both:
        a, b = _rules_text(old, sym), _rules_text(new, sym)
        diffs = [f"{k} {a.get(k, '—')} → {v}" for k, v in b.items() if a.get(k) != v and v]
        if diffs:
            out.append(f"{new.universe.display(sym)}：" + "；".join(diffs))
    return out


__all__ = ["Change", "Committed", "ScopeConflict", "ScopeEditor", "ScopeEditError", "add_asset_text", "convert_watch_text", "remove_asset_text", "theme_yaml",
           "short_name", "describe_change_effects", "datetime"]
