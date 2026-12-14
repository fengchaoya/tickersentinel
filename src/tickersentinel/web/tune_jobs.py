"""灵敏度页的“回放对比”后台任务：原来 / 改后两次回放（scope/tune.compare_replay）要几十秒、还要联网取分钟线，
所以放进单独的线程、单独的事件循环里跑，不占网页（嵌入 tsen run 时也是盘中检测）的事件循环；页面每秒轮询进度。

- 同一时间只跑一个（第二个请求得到 409 和正在跑的那个的编号）；最多 REPLAY_TIMEOUT 秒，超时记为失败。
- 线程里用自己的行情源（默认 build_price_source 新建一个，用完关掉）：App 的行情源（httpx 客户端）绑在主循环上，不能跨循环用。
  测试里换成假数据源（WebContext.replay_prices）。
- 只回放、不写任何东西（不碰数据库、配置文件），预览模式（tsen web --preview）里照样能用。
- 结果只留在内存里（最近 KEEP 个），重启就没了——它只是写入前的参考。
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from tickersentinel.web import i18n

if TYPE_CHECKING:
    from datetime import datetime

    from tickersentinel.config import Settings
    from tickersentinel.scope.tune import ReplayDiff, TunePlan
    from tickersentinel.sources.base import PriceSource

log = logging.getLogger(__name__)

REPLAY_TIMEOUT = 300.0  # 秒
KEEP = 8


class Busy(Exception):
    def __init__(self, job: "ReplayJob"):
        super().__init__(i18n.t("已经有一个回放在跑（{x}），等它跑完再试", x=job.label))
        self.job = job


@dataclass
class ReplayJob:
    id: int
    code: str
    label: str
    days: int
    old: dict[str, Any]
    new: dict[str, Any]
    status: str = "running"  # running / done / error
    progress: float = 0.0
    phase: str = "排队"
    error: str = ""
    result: "ReplayDiff | None" = None
    now: "datetime | None" = None  # 回放截到哪一刻（网页的时钟；测试里是合成行情的那一天）
    started: float = field(default_factory=time.monotonic)
    finished: float | None = None

    @property
    def elapsed(self) -> float:
        return (self.finished or time.monotonic()) - self.started

    def to_json(self) -> dict[str, Any]:
        return {"id": self.id, "code": self.code, "label": self.label, "days": self.days, "status": self.status,
                # 说明文字在后台线程里写（那里没有界面语言），读的时候再翻
                "progress": round(self.progress, 3), "phase": i18n.t(self.phase), "error": i18n.t(self.error),
                "elapsed": round(self.elapsed, 1), "new": rules_text(self.new)}


def rules_text(rules: dict[str, Any]) -> dict[str, str]:
    """回放的是哪组数字（写法同灵敏度页的输入框与 /api/tune/plan 的 new）：页面据此判断结果是不是输入框里这一组的。"""
    return {"day": " ".join(f"{float(x):g}" for x in rules.get("day_pct") or []),
            "rapid": " ".join(f"{int(w)}:{float(v):g}" for w, v in sorted((rules.get("rapid_pct") or {}).items()))}


class TuneJobs:
    def __init__(self, timeout: float = REPLAY_TIMEOUT):
        self.timeout = timeout
        self._ids = itertools.count(1)
        self._jobs: dict[int, ReplayJob] = {}
        self._lock = threading.Lock()

    def get(self, job_id: int) -> ReplayJob | None:
        return self._jobs.get(job_id)

    def running(self) -> ReplayJob | None:
        return next((j for j in self._jobs.values() if j.status == "running"), None)

    def start(self, before: "Settings", plan: "TunePlan", days: int,
              prices_factory: Callable[[], "PriceSource"], now: "datetime | None" = None) -> ReplayJob:
        """开一个回放对比；已经有一个在跑时抛 Busy。plan.change 必须有（阈值有改动）。"""
        with self._lock:
            if (cur := self.running()) is not None:
                raise Busy(cur)
            job = ReplayJob(next(self._ids), plan.target, plan.label, days, plan.old, plan.new, now=now)
            self._jobs[job.id] = job
            for old in sorted(self._jobs)[:-KEEP]:
                self._jobs.pop(old, None)
        t = threading.Thread(target=self._run, args=(job, before, plan, prices_factory), name=f"tune-replay-{job.id}",
                             daemon=True)
        t.start()
        return job

    def _run(self, job: ReplayJob, before: "Settings", plan: "TunePlan", prices_factory) -> None:
        try:
            asyncio.run(self._replay(job, before, plan, prices_factory))
        except Exception as exc:
            self._finish(job, error=f"{type(exc).__name__}: {exc}")
            log.warning("灵敏度页的回放对比失败：%s", job.error)
        finally:
            if job.status == "running":  # pragma: no cover - 不该出现
                self._finish(job, error="回放意外中止")

    @staticmethod
    def _finish(job: ReplayJob, *, error: str = "") -> None:
        if job.status != "running":
            return
        job.finished = time.monotonic()
        if error:
            job.status, job.error = "error", error
        else:
            job.status, job.progress, job.phase = "done", 1.0, "完成"

    async def _replay(self, job: ReplayJob, before: "Settings", plan: "TunePlan", prices_factory) -> None:
        from tickersentinel.scope.edit import settings_after
        from tickersentinel.scope.tune import compare_replay

        def progress(frac: float, text: str) -> None:
            job.progress, job.phase = frac, text

        after = settings_after(before, plan.change)
        prices = prices_factory()
        try:
            job.result = await asyncio.wait_for(
                compare_replay(before, after, prices, plan.target, job.days, now=job.now, progress=progress), self.timeout)
            self._finish(job)
        except TimeoutError:
            # 马上记为失败（页面不用等）：卡住的那个请求在线程池里，asyncio.run 收尾时还要等它自己超时（各数据源都有超时）
            self._finish(job, error=f"超过 {self.timeout / 60:.0f} 分钟还没跑完，放弃了（数据源太慢？稍后再试，或少回放几天）"
                         if self.timeout >= 60 else f"超过 {self.timeout:g} 秒还没跑完，放弃了")
        finally:
            try:
                await prices.aclose()
            except Exception:  # pragma: no cover
                log.debug("关闭回放用的行情源失败", exc_info=True)


__all__ = ["TuneJobs", "ReplayJob", "Busy", "REPLAY_TIMEOUT"]
