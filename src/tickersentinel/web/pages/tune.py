"""灵敏度页（/tune）：在网页里做 tsen scope tune 做的事（决策 19「调阈值」）。

- GET  /tune?code=MU              页面：全部盯盘资产的警报标准总表；带 code 时下面是这一只的调整面板
- GET  /partials/tune/table       总表（带日波动与“几倍日波动”：要取日线，所以页面先出不带的，再用这个换上）
- GET  /api/tune/plan?code=&day=&rapid=&suggest=1
                                  改成这样会怎样（scope/tune.propose_tune，不回放）：suggest=1 按日波动给建议；
                                  否则按给的数字——day “5 8 12”，rapid “5:1.5 60:3”（只改写出来的窗口，“60:0”去掉这一档）
- POST /api/tune/replay {code, day, rapid, days}   开一个回放对比（后台线程，web/tune_jobs.py），返回任务编号
- GET  /api/tune/jobs/{id}        回放进度；跑完时带上结果（html）
- POST /api/tune/apply {code, day, rapid}          确认写入（ScopeEditor：先备份、写完验证、可撤销），然后热更新
- GET  /partials/tune/undo        最近一次监控范围的改动（tsen scope undo 撤销的那一次）
- POST /api/tune/undo {expect}    撤销它（核对文件指纹：之后又被改过就拒绝，网页上不提供 --force）；expect 是卡片上那一条的
                                  编号（备份目录名），最近一次已经不是它时 409
预览模式（tsen web --preview）下两个写接口返回 409：页面上写明“不写配置”。单独运行的 tsen web 写进配置文件后，
正在运行的 tsen run 一分钟内自动读到（App.maybe_reload_scope）；反过来，别处改了配置，这一页的每个接口用之前先重读
（WebContext.refresh_scope，同一个 maybe_reload_scope）。
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from tickersentinel.scope.discover import ScopeError
from tickersentinel.scope.edit import ScopeConflict, ScopeEditError, ScopeEditor, _digest, describe_change_effects
from tickersentinel.scope.tune import (
    current_rules,
    parse_numbers,
    propose_tune,
    render_tune,
    resolve_target,
    tune_expected,
    tune_intent,
)
from tickersentinel.web import i18n
from tickersentinel.web.common import render
from tickersentinel.web.i18n import t, ui_display
from tickersentinel.web.context import WebContext
from tickersentinel.web.markdown import md_to_html
from tickersentinel.web.tune_data import COUNT_DAYS, build_rows, fetch_sigmas, rule_sources
from tickersentinel.web.tune_jobs import Busy, TuneJobs

router = APIRouter()
log = logging.getLogger(__name__)

SIGMA_TIMEOUT = 45.0  # 秒：总表取日线
DAILY_TTL = 1800.0  # 秒：日线缓存多久（日波动用近 120 个交易日，半小时内不会变）
MAX_REPLAY_DAYS = 20  # yfinance 的 1 分钟线只有最近约 30 天
DEFAULT_REPLAY_DAYS = 10  # 同 tsen scope tune


def _ctx(request: Request) -> WebContext:
    return request.app.state.ctx


async def _fresh_ctx(request: Request) -> WebContext:
    """先核对配置文件有没有被别处改过（tsen scope tune、飞书 /scope、手工改），改过就重读再用：单独运行的 tsen web
    没有检测任务每分钟替它查，否则页面显示的“现在”、出方案时的“原来”、写入前 expect 的核对都按过期的配置算。"""
    ctx = _ctx(request)
    if ctx.refresh_scope is not None:
        try:
            await ctx.refresh_scope()
        except Exception:  # 重读出错（文件写了一半……）：照旧按内存里的配置，不让页面 500
            log.exception("灵敏度页重读配置失败")
    return ctx


class DailyCache:
    """日线的小缓存（只给灵敏度页用）：总表一次取齐所有代码，之后每次预览、建议都不再联网。按代码记，半小时过期。
    这一次没取到的代码（返回里没有、又没记进 failed：yfinance 批量下载漏了一只）只记 MISS_TTL 秒，免得数据源恢复后
    半小时内仍拿不到；同时到达的几次请求（页面一打开，总表和“按日波动建议”一起发）排队，后到的直接用前一次的结果。"""

    MISS_TTL = 60.0  # 秒：没取到的代码多久后再试

    def __init__(self, inner, ttl: float = DAILY_TTL):
        self.inner = inner
        self.ttl = ttl
        self._data: dict[str, tuple[float, int, Any]] = {}  # 代码 → (取到的时刻, lookback, DataFrame 或 None)
        self._lock = asyncio.Lock()

    def _fresh(self, s: str, now: float, lookback_days: int) -> bool:
        hit = self._data.get(s)
        if hit is None or hit[1] < lookback_days:
            return False
        return now - hit[0] < (self.ttl if hit[2] is not None else self.MISS_TTL)

    async def daily_bars(self, symbols, lookback_days):
        failed: set[str] = set()
        async with self._lock:
            now = time.monotonic()
            missing = [s for s in symbols if not self._fresh(s, now, lookback_days)]
            if missing:
                got = await self.inner.daily_bars(missing, lookback_days)
                failed = set(getattr(got, "failed", None) or ())  # 这一次取数失败的（组合行情源一路出错）：不缓存，下次再取
                for s in missing:
                    if s not in failed:
                        self._data[s] = (now, lookback_days, got.get(s))
            # 这一次取数失败的也不返回过期 / lookback 不够的旧缓存（审查 round6 R2）：调用方会以为拿到了要求的长度
            return {s: hit[2] for s in symbols if s not in failed and (hit := self._data.get(s)) is not None
                    and hit[2] is not None}


def _jobs(request: Request) -> TuneJobs:
    st = request.app.state
    if getattr(st, "tune_jobs", None) is None:
        st.tune_jobs = TuneJobs()
    return st.tune_jobs


def _daily(request: Request) -> DailyCache | None:
    ctx = _ctx(request)
    if ctx.prices is None:
        return None
    st = request.app.state
    cache = getattr(st, "tune_daily", None)
    if cache is None or cache.inner is not ctx.prices:
        cache = st.tune_daily = DailyCache(ctx.prices)
    return cache


# ───────── 数字的写法（和命令行 / 飞书 /scope tune 一样，用 parse_numbers 解析） ─────────


def day_text(levels) -> str:
    return " ".join(f"{float(x):g}" for x in levels)


def rapid_text(rapid: dict) -> str:
    return " ".join(f"{int(w)}:{float(v):g}" for w, v in sorted(rapid.items()))


def parse_inputs(day: str | None, rapid: str | None) -> tuple[list[float] | None, dict[int, float] | None]:
    """输入框 → (全天的档位, 急涨急跌)。写了但没读出数字时 400（说明怎么写）。"""
    d = r = None
    if day and day.strip():
        d = None if (":" in day or "：" in day) else parse_numbers(day)[0]
        if not d:
            raise HTTPException(400, t("全天累计的档位写成几个数字，例如 5 8 12（单位 %）"))
        if any(x <= 0 for x in d):
            raise HTTPException(400, t("全天累计的档位要大于 0"))
    if rapid and rapid.strip():
        r = parse_numbers(rapid)[1]
        if not r:
            raise HTTPException(400, t("急涨急跌写成 窗口:幅度，例如 5:1.5 60:3（分钟:%；写 60:0 去掉这一档）"))
        if any(w < 1 for w in r):
            raise HTTPException(400, t("急涨急跌的窗口至少 1 分钟"))
    return d, r


async def make_plan(ctx: WebContext, code: str, day: str | None, rapid: str | None, *, suggest: bool = False,
                    prices=None):
    """和 tsen scope tune 同一个 propose_tune（不回放）。两项都空着时等于“不改”。"""
    try:
        if suggest:
            return await propose_tune(ctx.settings, code, prices, replay_days=0)
        d, r = parse_inputs(day, rapid)
        if d is None and r is None:
            target = resolve_target(ctx.settings, code)[0]
            d = current_rules(ctx.settings, target)["day_pct"]
        return await propose_tune(ctx.settings, code, prices, day=d, rapid=r, replay_days=0)
    except (ScopeError, ScopeEditError) as exc:
        raise HTTPException(400, str(exc)) from exc


def plan_json(ctx: WebContext, plan) -> dict[str, Any]:
    sig = plan.sigma_pct

    def mults(d: dict[str, Any]) -> dict[str, Any]:
        """阈值相当于几倍日波动。"""
        return {"rapid_sigma": {str(w): (v / sig if sig else None) for w, v in d["rapid_pct"].items()},
                "day_sigma": [(x / sig if sig else None) for x in d["day_pct"]]}

    return {
        "target": plan.target, "label": plan.label, "where": plan.where, "destination": plan.destination,
        "sigma": sig, "basis": basis_text(plan), "unchanged": plan.unchanged, "notes": [t(n) for n in plan.notes],
        "old": {"day": day_text(plan.old["day_pct"]), "rapid": rapid_text(plan.old["rapid_pct"]), **mults(plan.old)},
        "new": {"day": day_text(plan.new["day_pct"]), "rapid": rapid_text(plan.new["rapid_pct"]), **mults(plan.new)},
        "html": str(md_to_html(render_plan(plan))),
        "can_write": plan.change is not None and not ctx.readonly,
    }


def basis_text(plan) -> str:
    """方案依据（scope/tune.py 写的中文）的界面版。"""
    if i18n.is_en() and plan.basis.startswith("按日波动") and plan.sigma_pct:
        return f"Suggested from daily volatility σ≈{plan.sigma_pct:.1f}%"
    return t(plan.basis)


def render_plan(plan) -> str:
    """方案的说明（markdown）：中文时就是 tsen scope tune 的 render_tune；英文时同样的结构写英文
    （basis、notes、replay 是 scope/ 里生成的中文，过一下词表，认不出的照原样）。"""
    if not i18n.is_en():
        return render_tune(plan)
    def _fmt(d: dict[str, Any]) -> tuple[str, str]:
        rapid = ", ".join(f"{w}-min {v:g}%" for w, v in sorted(d["rapid_pct"].items()))
        return rapid, "/".join(f"{x:g}" for x in d["day_pct"]) + "%"

    basis = basis_text(plan)
    sig = f", daily σ≈{plan.sigma_pct:.1f}%" if plan.sigma_pct and "σ" not in plan.basis else ""
    lines = [f"**Adjust alert thresholds for {plan.label}** ({basis}{sig})"]
    (orap, oday), (nrap, nday) = _fmt(plan.old), _fmt(plan.new)
    if plan.unchanged:
        lines.append(f"- The thresholds are already set this way (sharp move {orap}; day {oday}); nothing to change")
    else:
        lines.append(f"- Sharp move: {orap} → {nrap}" if orap != nrap else f"- Sharp move: {orap} (unchanged)")
        lines.append(f"- Day: {oday} → {nday}" if oday != nday else f"- Day: {oday} (unchanged)")
        if plan.sigma_pct:
            lines.append(f"- Lowest day level after the change ≈ {plan.new['day_pct'][0] / plan.sigma_pct:.1f}σ")
        if plan.replay:
            lines.append(f"- {t(plan.replay)}")
        if plan.destination:
            lines.append(f"- Write to: {plan.destination}")
    lines += [f"- Note: {t(n)}" for n in plan.notes]
    return "\n".join(lines)


def _rows(ctx: WebContext, sigmas=None):
    return build_rows(ctx.settings, ctx.storage, ctx.clock(), sigmas)


# ───────── 页面 ─────────


@router.get("/tune")
async def page(request: Request, code: str | None = None):
    ctx = await _fresh_ctx(request)
    detail = None
    error = None
    if code:
        try:
            target, where, theme, notes = resolve_target(ctx.settings, code)
            rows = {r.code: r for r in _rows(ctx)}
            cur = current_rules(ctx.settings, target)
            detail = {"code": code, "target": target, "where": where, "theme": theme, "notes": notes,
                      "label": ui_display(ctx.settings.universe, target), "row": rows.get(target),
                      "day": day_text(cur["day_pct"]), "rapid": rapid_text(cur["rapid_pct"]),
                      "sources": rule_sources(ctx.settings, target)}
        except ScopeError as exc:
            error = str(exc)
    return render(request, "tune/index.html", nav="tune", rows=_rows(ctx), sigmas_loaded=False, count_days=COUNT_DAYS,
                  detail=detail, error=error, code=code or "", has_prices=ctx.prices is not None,
                  can_replay=ctx.prices is not None or ctx.replay_prices is not None,
                  replay_days=DEFAULT_REPLAY_DAYS, max_replay_days=MAX_REPLAY_DAYS)


@router.get("/partials/tune/table")
async def table(request: Request, code: str | None = None):
    ctx = await _fresh_ctx(request)
    sigmas, warn = None, None
    cache = _daily(request)
    if cache is None:
        warn = t("没有行情数据源：日波动一列空着")
    else:
        try:
            sigmas = await asyncio.wait_for(fetch_sigmas(ctx.settings, cache), SIGMA_TIMEOUT)
        except Exception as exc:  # 含超时：表照样出，只是没有日波动
            warn = t("日线取不到，日波动一列空着（{e}）", e=type(exc).__name__)
    return render(request, "tune/_table.html", rows=_rows(ctx, sigmas), sigmas_loaded=sigmas is not None,
                  count_days=COUNT_DAYS, code=code or "", warn=warn)


@router.get("/api/tune/plan")
async def api_plan(request: Request, code: str, day: str | None = None, rapid: str | None = None, suggest: bool = False):
    ctx = await _fresh_ctx(request)
    plan = await make_plan(ctx, code, day, rapid, suggest=suggest, prices=_daily(request))
    return plan_json(ctx, plan)


# ───────── 回放对比（后台任务） ─────────


async def _body(request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except ValueError as exc:
        raise HTTPException(400, t("请求体要是 JSON")) from exc
    if not isinstance(data, dict) or not str(data.get("code") or "").strip():
        raise HTTPException(400, t("缺少 code"))
    return data


@router.post("/api/tune/replay")
async def api_replay(request: Request):
    ctx = await _fresh_ctx(request)
    data = await _body(request)
    try:
        days = int(data.get("days") or DEFAULT_REPLAY_DAYS)
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, t("回放天数要是整数")) from exc
    days = max(1, min(days, MAX_REPLAY_DAYS))
    plan = await make_plan(ctx, str(data["code"]), data.get("day"), data.get("rapid"), prices=_daily(request))
    if plan.change is None:
        raise HTTPException(400, t("阈值没有改动，没什么可对比的"))
    factory = ctx.replay_prices
    if factory is None:
        if ctx.prices is None:
            raise HTTPException(503, t("没有行情数据源，做不了回放"))
        from tickersentinel.sources import build_price_source

        settings = ctx.settings
        factory = lambda: build_price_source(settings)  # noqa: E731
    # 浅拷贝：回放跑着的时候热更新换掉 settings.universe，也不影响这一次的“原来”
    before = ctx.settings.model_copy()
    try:
        job = _jobs(request).start(before, plan, days, factory, now=ctx.clock())
    except Busy as exc:
        return JSONResponse({"detail": str(exc), "job": exc.job.to_json()}, status_code=409)
    return job.to_json()


@router.get("/api/tune/jobs/{job_id}")
async def api_job(request: Request, job_id: int):
    job = _jobs(request).get(job_id)
    if job is None:
        raise HTTPException(404, t("没有这个回放任务（网页服务重启过？重新点一次回放对比）"))
    out = job.to_json()
    if job.status == "done" and job.result is not None:
        resp = render(request, "tune/_replay.html", job=job, diff=job.result)
        out["html"] = resp.body.decode("utf-8")
    return out


# ───────── 写入 / 撤销 ─────────


async def _after_write(ctx: WebContext, new) -> list[str]:
    """写入之后：tsen run / tsen web 的 App 热更新（返回范围的变化）；测试等没有 App 时只换 universe。"""
    if ctx.apply_scope is not None:
        return await ctx.apply_scope(new)
    effects = describe_change_effects(ctx.settings, new)
    ctx.settings.universe = new.universe
    return effects


def _readonly_guard(ctx: WebContext) -> None:
    if ctx.readonly:
        raise HTTPException(409, t("预览模式（tsen web --preview）不写配置：要写入请用 tsen web 或 tsen run 打开的网页"))


def _tail(ctx: WebContext) -> str:
    if ctx.mode == "setup":
        return t("启动盯盘后按新的范围检测。")
    if ctx.mode == "embedded":
        return t("已经生效，不用重启。")
    rt = ctx.runtime()
    return t("正在运行的 tsen run 一分钟内自动读到。") if rt["running"] else t("tsen run 没在运行：下次启动时按新的标准检测。")


@router.post("/api/tune/apply")
async def api_apply(request: Request):
    ctx = await _fresh_ctx(request)
    _readonly_guard(ctx)
    data = await _body(request)
    plan = await make_plan(ctx, str(data["code"]), data.get("day"), data.get("rapid"))
    expect = data.get("expect")
    if isinstance(expect, dict):  # 网页确认框里显示的“改后”：重新算出来的不一样（预览之后配置被别处改了）就不写
        got = {"day": day_text(plan.new["day_pct"]), "rapid": rapid_text(plan.new["rapid_pct"])}
        if any(str(expect.get(k, got[k])) != got[k] for k in got):
            raise HTTPException(409, t("预览之后标准变了（现在算出来是 全天 {d}；急涨急跌 {r}），没有写入：请看一下新的预览再确认",
                                       d=got["day"], r=got["rapid"]))
    if plan.change is None:
        return {"ok": False, "message": t("阈值已经是这样了，没有改动。")}
    try:  # 统一的写入入口：按磁盘上现在的配置重算、和这份预览比对、核对文件指纹，再加锁写入
        done = await ScopeEditor(ctx.settings, readonly=ctx.readonly).commit(tune_intent(plan), tune_expected(plan))
    except ScopeConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except (ScopeError, ScopeEditError) as exc:
        raise HTTPException(400, str(exc)) from exc
    if done.change is None:
        return {"ok": False, "message": done.summary}
    new = done.settings
    effects = await _after_write(ctx, new)
    lines = [t("已写入：{s}（{d}）", s=plan.change.summary, d=plan.destination), *effects, _tail(ctx)]
    return {"ok": True, "message": lines[0], "lines": lines[1:], "target": plan.target}


def last_change(ctx: WebContext) -> dict[str, Any] | None:
    """最近一次监控范围的改动（tsen scope undo 会撤销的那一次）以及能不能在网页上撤销。"""
    editor = ScopeEditor(ctx.settings)
    hist = editor.history()
    if not hist:
        return None
    last = hist[-1]
    written = last.get("written")
    foreign = editor.foreign_paths(last)
    changed = [] if foreign else [Path(p).name for p, d in (written or {}).items() if _digest(Path(p)) != d]
    blocked = None
    if foreign:
        blocked = t("改的不是现在这份配置的文件（{f}；data/ 是从别处拷来的？）", f=t("、").join(foreign))
    elif written is None:
        blocked = t("这次改动是旧版本记下的，没有文件指纹")
    elif changed:
        blocked = t("之后这些文件又被改过：{f}", f=t("、").join(changed))
    return {"id": Path(last["dir"]).name, "summary": last.get("summary", ""), "at": last.get("at"), "action": last.get("action"),
            "files": [Path(p).name for p in (last.get("backups") or {})], "blocked": blocked, "foreign": bool(foreign)}


@router.get("/partials/tune/undo")
async def undo_card(request: Request):
    ctx = await _fresh_ctx(request)
    return render(request, "tune/_undo.html", last=last_change(ctx))


@router.post("/api/tune/undo")
async def api_undo(request: Request):
    ctx = await _fresh_ctx(request)
    _readonly_guard(ctx)
    try:
        data = await request.json()
    except ValueError:
        data = None
    expect = data.get("expect") if isinstance(data, dict) else None
    editor = ScopeEditor(ctx.settings)
    if expect is not None:  # 撤销按钮带着卡片上那一条的编号：卡片过时（之后别处又改过一次）就不撤，免得撤掉确认框里没写的那次
        hist = editor.history()
        last = hist[-1] if hist else None
        if last is None or Path(last["dir"]).name != str(expect):
            now = t("现在最近一次是「{s}」", s=last.get("summary", "")) if last else t("现在没有可以撤销的改动")
            raise HTTPException(409, t("页面上显示的那次改动已经不是最近一次了（{n}），没有撤销：请看一下刷新后的卡片再决定", n=now))
    try:
        msg, new = editor.undo(force=False)
    except ScopeEditError as exc:
        raise HTTPException(409, str(exc)) from exc
    effects = await _after_write(ctx, new)
    return {"ok": True, "message": msg, "lines": [*effects, _tail(ctx)]}
