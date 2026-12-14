"""首次向导的进度：HOME/data/setup.json（设置界面第 4 段，.work/settings-ui/stage4-spec.md §2）。

    {"version": 1, "completed": false, "step": "basics", "updated_at": "2026-12-13T…Z"}

- 只有 `tsen init` 这一次从示例拷出 config/ 时才写（completed = false）：已有配置的、migrate 搬来的、老用户都**没有这个文件**，
  一律当作已完成（`status()` = "done"）。
- appinfo 的 `setup` 字段、网页的 /api/setup 都读它；向导每一步只记“走到哪”，各步的完成情况从磁盘上的配置现推（web/setup_data.py）。
- 轻量：只用标准库（appinfo 要 1 秒内返回）。
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

FILE_NAME = "setup.json"
VERSION = 1
STEPS = ("basics", "holdings", "llm", "notify", "sources", "finish")


def path_of(home: Path) -> Path:
    return Path(home) / "data" / FILE_NAME


def read(home: Path) -> dict[str, Any] | None:
    """setup.json 的内容；没有、读不通、格式不对时 None（= 当作已完成）。"""
    try:
        data = json.loads(path_of(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("completed"), bool):
        return None
    return data


def status(home: Path) -> str:
    """"pending"（向导还没走完）或 "done"（走完了、跳过了，或者根本没有这个文件）。"""
    data = read(home)
    return "pending" if data is not None and data["completed"] is False else "done"


def state(home: Path) -> dict[str, Any]:
    """给网页的完整状态：{exists, completed, step, updated_at, status}。没有文件时 completed = True、step = None。"""
    data = read(home)
    if data is None:
        return {"exists": False, "completed": True, "step": None, "updated_at": None, "status": "done"}
    step = data.get("step") if data.get("step") in STEPS else None
    return {"exists": True, "completed": data["completed"], "step": step, "updated_at": data.get("updated_at"),
            "status": "pending" if data["completed"] is False else "done"}


def confirmed(home: Path) -> list[str]:
    """用户在向导里点过“保存，下一步”的步骤（setup.json 的 confirmed）：配置值碰巧和示例一样（时区本来就是 America/New_York）
    也算设置过了。"""
    data = read(home) or {}
    vals = data.get("confirmed")
    return [v for v in vals if v in STEPS] if isinstance(vals, list) else []


def write(home: Path, *, completed: bool | None = None, step: str | None = None, **extra: Any) -> dict[str, Any]:
    """改 setup.json（原子写）。没给的字段沿用文件里的；文件不存在时 completed 默认 True（没有文件本来就算完成，
    在 embedded 网页里重走向导时记一下走到哪，不会把老用户变回“未完成”）。返回写进去的内容。"""
    if step is not None and step not in STEPS:
        raise ValueError(f"unknown step: {step}")
    old = read(home) or {}
    data: dict[str, Any] = {
        "version": VERSION,
        "completed": completed if completed is not None else bool(old.get("completed", True)),
        "step": step if step is not None else (old.get("step") if old.get("step") in STEPS else STEPS[0]),
        "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        **{k: v for k, v in old.items() if k not in ("version", "completed", "step", "updated_at")},
        **extra,
    }
    target = path_of(home)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, target)
    return data


def mark_new(home: Path) -> bool:
    """tsen init 刚从示例拷出配置时调用：写 {"completed": false}。已有 setup.json 时不动（返回 False）。"""
    if path_of(home).exists():
        return False
    write(home, completed=False, step=STEPS[0])
    return True
