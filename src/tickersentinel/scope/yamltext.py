"""按位置改 YAML 文本：只动要改的那几行，注释、空行、引号、对齐、其他项一字不差（网页持仓页编辑 assets.yaml / themes/*.yaml 用）。

为什么不直接用 ruamel.yaml 改完再写：它把一项后面的注释（下一组的小标题、空行）挂在前一项身上，删掉 ORCL 会把紧跟着的
“# AI 芯片与代工……”一起删掉，追加的新项会排到空行后面（2026-12-23 实测）。主题文件的注释里有实测数字，丢了补不回来。

做法：`sync(text, path, new)` 把 path 处的值改成 new —— 用 PyYAML 的 compose 拿到每个节点在原文里的位置，逐处改；
映射 / 列表按项增删改，其余（标量、行内列表）和逐项改行不通的整段替换。改完再解析一遍，必须正好等于想要的数据，否则抛 YamlEditError
（调用方不写入）。
"""

from __future__ import annotations

import json
import re
from collections import Counter
from difflib import SequenceMatcher
from typing import TYPE_CHECKING, Any

import yaml

if TYPE_CHECKING:
    from collections.abc import Callable

Path = tuple[Any, ...]
STALE_COMMENT_KEYS = ("benchmark", "theme", "themes")  # 行尾注释说的是旧值（“# 费城半导体 ETF”）：换值时一起去掉


class YamlEditError(Exception):
    pass


# ───────── 写出 ─────────

_PLAIN = re.compile(r"^[^\W\d_][\w .+/&()（）、·'%-]*$")  # 字母 / 汉字开头、没有 YAML 特殊字符的才不加引号


def scalar(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return f"{v:g}" if float(f"{v:g}") == v else repr(v)
    s = str(v)
    if _PLAIN.match(s) and s == s.strip():
        try:
            if yaml.safe_load(f"{{k: [{s}]}}") == {"k": [s]} and yaml.safe_load(f"{s}: 1") == {s: 1}:
                return s  # NO / on / null 这类会被读成别的类型的，走下面加引号
        except yaml.YAMLError:
            pass
    return json.dumps(s, ensure_ascii=False).replace("\x7f", "\\x7f").replace("\x85", "\\x85").replace(
        "\u2028", "\\u2028").replace("\u2029", "\\u2029").replace("\ufeff", "\\ufeff")


def flow(v: Any) -> str:
    """一个值的行内写法。"""
    if isinstance(v, dict):
        return "{" + ", ".join(f"{scalar(k)}: {flow(x)}" for k, x in v.items()) + "}"
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(flow(x) for x in v) + "]"
    return scalar(v)


def entry(key: Any, value: Any, indent: int = 0) -> list[str]:
    """映射里新的一项。peers 这类映射一行一项；其他值行内写。"""
    pad = " " * indent
    if isinstance(value, dict) and value and key in ("peers", "overnight", "catalysts", "news", "queries"):
        return [f"{pad}{scalar(key)}:\n", *(f"{pad}  {scalar(k)}: {flow(x)}\n" for k, x in value.items())]
    if isinstance(value, list) and value and all(isinstance(x, dict) for x in value):
        return [f"{pad}{scalar(key)}:\n", *(f"{pad}  - {flow(x)}\n" for x in value)]
    return [f"{pad}{scalar(key)}: {flow(value)}\n"]


# ───────── 读位置 ─────────


def _node(root: yaml.Node | None, path: Path) -> yaml.Node:
    cur = root
    for p in path:
        if isinstance(cur, yaml.MappingNode):
            cur = next((v for k, v in cur.value if _value(k) == p), None)
        elif isinstance(cur, yaml.SequenceNode) and isinstance(p, int) and p < len(cur.value):
            cur = cur.value[p]
        else:
            cur = None
        if cur is None:
            raise YamlEditError(f"找不到 {'/'.join(map(str, path))}")
    return cur


def _value(node: yaml.Node) -> Any:
    loader = yaml.SafeLoader("")
    try:
        return loader.construct_object(node, deep=True)
    finally:
        loader.dispose()


def _last_leaf(node: yaml.Node) -> yaml.Node:
    """最后一个子节点。块格式集合自己的 end_mark 会越过后面的注释，不能用。"""
    while isinstance(node, (yaml.MappingNode, yaml.SequenceNode)) and not node.flow_style and node.value:
        last = node.value[-1]
        node = last[1] if isinstance(last, tuple) else last
    return node


def _span(lines: list[str], key: yaml.Node, value: yaml.Node) -> tuple[int, int]:
    """一项占哪几行 [a, b)：从键（或列表项）那一行到值的最后一个字符那一行；后面的空行、注释不算它的。"""
    start = key.start_mark.line
    leaf = _last_leaf(value)
    end = leaf.end_mark.line + 1
    if isinstance(leaf, yaml.ScalarNode) and leaf.style in ("|", ">"):  # 块标量的 end_mark 在它后面那一行的开头，可能越过注释
        end = min(leaf.end_mark.line, len(lines)) if leaf.end_mark.column == 0 else end
        col = key.start_mark.column
        while end > start + 1 and (not (ln := lines[end - 1]).strip() or (
                ln.lstrip().startswith("#") and len(ln) - len(ln.lstrip()) <= col)):
            end -= 1
    elif isinstance(leaf, yaml.ScalarNode) and leaf.start_mark.index == leaf.end_mark.index:  # 空值（“note:” 后面什么都没写）
        end = min(end, leaf.start_mark.line + 1)
    return start, max(end, start + 1)


# ───────── 改 ─────────


def _splice(text: str, a: int, b: int, new: str) -> str:
    return text[:a] + new + text[b:]


def _is_empty(node: yaml.Node) -> bool:
    return isinstance(node, yaml.ScalarNode) and node.start_mark.index == node.end_mark.index


def _replace(text: str, path: Path, new: Any) -> str:
    """整段换掉 path 处的值。"""
    root = yaml.compose(text)
    node = _node(root, path)
    if isinstance(node, (yaml.MappingNode, yaml.SequenceNode)) and not node.flow_style or (
            isinstance(node, yaml.ScalarNode) and node.style in ("|", ">")) or _is_empty(node):
        parent = _node(root, path[:-1])
        if not isinstance(parent, yaml.MappingNode) or parent.flow_style:
            raise YamlEditError("这种写法不能自动改")
        key = next(k for k, _ in parent.value if _value(k) == path[-1])
        lines = text.splitlines(keepends=True)
        a, b = _span(lines, key, node)
        return "".join([*lines[:a], *entry(path[-1], new, key.start_mark.column), *lines[b:]])
    end = node.end_mark.index
    if path[-1] in STALE_COMMENT_KEYS:
        nl = text.find("\n", end)
        nl = len(text) if nl < 0 else nl
        if text[end:nl].lstrip().startswith("#"):
            end = nl
    return _splice(text, node.start_mark.index, end, flow(new))


def _nl(lines: list[str]) -> list[str]:
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    return lines


def _sync_map(text: str, path: Path, old: dict, new: dict) -> str:
    for k in [k for k in old if k not in new]:
        node = _node(yaml.compose(text), path)
        key, val = next((kk, vv) for kk, vv in node.value if _value(kk) == k)
        lines = text.splitlines(keepends=True)
        a, b = _span(lines, key, val)
        if len(node.value) == 1 and path:
            raise YamlEditError("删空了")  # 调用方（sync）整段换
        first = lines[a][:key.start_mark.column]
        if first.strip():  # 列表项的第一个键（“- symbol: X”）：不能删掉整行
            raise YamlEditError("不能删列表项的第一个字段")
        text = "".join(lines[:a] + lines[b:])
    for k in [k for k in new if k in old and new[k] != old[k]]:
        text = _sync(text, (*path, k), old[k], new[k])
    for k in [k for k in new if k not in old]:
        lines = _nl(text.splitlines(keepends=True))
        text = "".join(lines)
        node = _node(yaml.compose(text), path)
        key, val = node.value[-1]
        _, b = _span(lines, key, val)
        col = node.value[0][0].start_mark.column
        gap = ["\n"] if col == 0 else []  # 顶层的新一段前面空一行
        text = "".join([*lines[:b], *gap, *entry(k, new[k], col), *lines[b:]])
    return text


def _ident(x: Any) -> str:
    """列表里的一项按什么认：字典按 key / symbol，其余按值。认得出是同一项的只改它自己，不重写别的项。"""
    if isinstance(x, dict):
        for k in ("key", "symbol"):
            if k in x:
                return f"{k}:{x[k]}"
    return f"{type(x).__name__}:{x!r}"


def _sync_list(text: str, path: Path, old: list, new: list) -> str:
    """块格式列表：逐项改、删、加，没动的项（连同行尾注释）留着。"""
    ops = SequenceMatcher(None, [_ident(x) for x in old], [_ident(x) for x in new], autojunk=False).get_opcodes()
    for tag, i1, i2, j1, j2 in ops:  # 先原地改（不影响下标）
        if tag in ("equal", "replace"):
            for i, j in zip(range(i1, i2), range(j1, j2), strict=False):
                text = _sync(text, (*path, i), old[i], new[j])
    for tag, i1, i2, j1, j2 in reversed(ops):  # 再从后往前加、删
        if tag == "equal":
            continue
        n = min(i2 - i1, j2 - j1)
        if j1 + n < j2:
            lines = _nl(text.splitlines(keepends=True))
            items = _node(yaml.compose("".join(lines)), path).value
            at = i1 + n
            ref = items[at - 1] if at else items[0]
            a, b = _span(lines, ref, ref)
            pad = lines[a][:lines[a].index("-")]
            where = b if at else a
            text = "".join([*lines[:where], *(f"{pad}- {flow(x)}\n" for x in new[j1 + n:j2]), *lines[where:]])
        for i in range(i2 - 1, i1 + n - 1, -1):
            item = _node(yaml.compose(text), path).value[i]
            lines = text.splitlines(keepends=True)
            a, b = _span(lines, item, item)
            text = "".join(lines[:a] + lines[b:])
    return text


def _list_to_map(text: str, path: Path, names: dict) -> str:
    """块格式的代码列表（- WDC  # 0.72）改成 {代码: 名称}（WDC: 西部数据  # 0.72）：同业第一次有了名称时用，行尾注释留着。"""
    node = _node(yaml.compose(text), path)
    parent = _node(yaml.compose(text), path[:-1])
    col = next(k for k, _ in parent.value if _value(k) == path[-1]).start_mark.column
    for item in reversed(node.value):
        dash = text.rindex("-", 0, item.start_mark.index)
        if not isinstance(item, yaml.ScalarNode) or node.start_mark.column <= col or text[dash + 1:item.start_mark.index].strip(" "):
            raise YamlEditError("这种写法不能逐行转")
        code = _value(item)
        text = _splice(text, dash, item.end_mark.index, f"{scalar(code)}: {scalar(names.get(code, ''))}")
    return text


def _sync_flow_map(text: str, path: Path, old: dict, new: dict) -> str:
    """行内的 {…}（可能跨几行、中间夹着注释）：只动变了的那几个字段。"""
    for k in [k for k in old if k not in new]:
        node = _node(yaml.compose(text), path)
        i = next(i for i, (kk, _) in enumerate(node.value) if _value(kk) == k)
        if i + 1 < len(node.value):
            text = _splice(text, node.value[i][0].start_mark.index, node.value[i + 1][0].start_mark.index, "")
        else:
            text = _splice(text, node.value[i - 1][1].end_mark.index, node.value[i][1].end_mark.index, "")
    for k in [k for k in new if k in old and new[k] != old[k]]:
        text = _sync(text, (*path, k), old[k], new[k])
    for k in [k for k in new if k not in old]:
        end = _node(yaml.compose(text), path).value[-1][1].end_mark.index
        text = _splice(text, end, end, f", {scalar(k)}: {flow(new[k])}")
    return text


def _try(text: str, path: Path, new: Any, how: Callable[[], str]) -> str | None:
    """逐项改的办法行不通（写法特殊、核对不上）时返回 None，由调用方整段换。"""
    try:
        out = how()
        return out if get(yaml.safe_load(out), path) == new else None
    except (YamlEditError, yaml.YAMLError, KeyError, IndexError, StopIteration, TypeError, ValueError):
        return None


def _sync(text: str, path: Path, old: Any, new: Any) -> str:
    if old == new and type(old) is type(new):
        return text
    node = _node(yaml.compose(text), path)
    nested = isinstance(node, (yaml.MappingNode, yaml.SequenceNode))
    block = nested and not node.flow_style
    out = None
    if isinstance(old, dict) and isinstance(new, dict) and any(k in new for k in old):
        if block:
            return _sync_map(text, path, old, new)
        if nested:
            out = _try(text, path, new, lambda: _sync_flow_map(text, path, old, new))
    elif block and isinstance(old, list) and old and new:
        if isinstance(new, list):
            out = _try(text, path, new, lambda: _sync_list(text, path, old, new))
        elif isinstance(new, dict) and any(k in new for k in old):
            mapped = {k: new.get(k, "") for k in old}
            out = _try(text, path, new, lambda: _sync_map(_list_to_map(text, path, new), path, mapped, new))
    if out is not None:
        return out
    if not path:
        raise YamlEditError("不能整份换掉")
    return _replace(text, path, new)


def comments(text: str) -> list[str]:
    """全部注释（标量里的 # 不算），按出现的顺序。"""
    scalars = [(t.start_mark.index, t.end_mark.index) for t in yaml.scan(text) if isinstance(t, yaml.ScalarToken)]
    out, pos, done = [], 0, 0
    for m in re.finditer(r"(?m)(?:^|(?<=[ \t]))#(?=(.*)$)", text):
        while pos < len(scalars) and scalars[pos][1] <= m.start():
            pos += 1
        if m.start() >= done and (pos == len(scalars) or m.start() < scalars[pos][0]):
            out.append(f"#{m.group(1)}".rstrip())
            done = m.end(1)
    return out


def lost_comments(before: str, after: str) -> list[str]:
    """改完之后没有了的注释（跟着被去掉的那一项走的）：预览里要告诉读者。"""
    return list((Counter(comments(before)) - Counter(comments(after))).elements())


def get(data: Any, path: Path) -> Any:
    for p in path:
        data = data[p]
    return data


def sync(text: str, path: Path, new: Any) -> str:
    """把 text 里 path 处的值改成 new，返回新的文本。改完核对：除了这一处，解析出来的数据必须和原来完全一样。"""
    try:
        data = yaml.safe_load(text)
        old = get(data, path)
        if old == new:
            return text
        out = _sync(text, path, old, new)
        want: Any = new
        if path:
            get(data, path[:-1])[path[-1]] = new
            want = data
        got = yaml.safe_load(out)
    except (yaml.YAMLError, KeyError, IndexError, StopIteration, TypeError, ValueError) as exc:
        raise YamlEditError(f"{type(exc).__name__}: {exc}") from exc
    if got != want:
        raise YamlEditError("改完核对不上")
    return out


__all__ = ["YamlEditError", "sync", "scalar", "flow", "entry", "get", "comments", "lost_comments"]
