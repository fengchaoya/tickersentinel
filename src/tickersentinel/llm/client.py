"""大模型路由：按 settings.yaml 的 llm.tasks 为每项任务依次尝试供应商，前一个失败就换下一个。

默认所有任务都走本机 LM Studio（llm.providers.local）。想切到云端，只要改 llm.tasks，例如：
    attribution: [anthropic]          # 归因改用 Claude（可联网检索）
    brief: [local, anthropic]         # 简报优先本地，本地服务没开时用 Claude
全部失败时抛 LLMUnavailable，调用方走降级逻辑（简报只列标题，归因只列新闻），不影响其他功能。
带工具的对话（complete_with_tools）同样按链路依次尝试：换供应商时从头再来（工具都是只读查询，重复执行无副作用）；
不支持工具的供应商不带工具直接回答。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping

from tickersentinel.config import LLMCfg, LLMProviderCfg
from tickersentinel.llm.base import (
    ChatProvider,
    LLMError,
    LLMResult,
    LLMUnavailable,
    ToolExecutor,
    ToolOutput,
    ToolSpec,
)
from tickersentinel.llm.openai_compat import OpenAICompatProvider, provider_api_key

log = logging.getLogger(__name__)


__all__ = ["LLMClient", "LLMError", "LLMResult", "LLMUnavailable", "ToolOutput", "ToolSpec", "build_provider",
           "extract_json", "provider_key", "provider_key_env"]


def provider_key(cfg: LLMProviderCfg, env: Mapping[str, str] | None = None) -> str | None:
    """档案实际用的密钥（和 build_provider 同一套规则）：anthropic 没写 api_key_env 时按 SDK 惯例读 ANTHROPIC_API_KEY。"""
    e = dict(env) if env is not None else None
    key = provider_api_key(cfg, e)
    if cfg.kind == "anthropic" and key is None and not cfg.api_key_env:
        key = provider_api_key(cfg.model_copy(update={"api_key_env": "ANTHROPIC_API_KEY"}), e)
    return key


def provider_key_env(cfg: LLMProviderCfg) -> str | None:
    """档案从哪个环境变量读密钥（.env 里这个键变了，LLMClient 要重建这个档案）。本机服务没有。"""
    if cfg.api_key_env:
        return cfg.api_key_env
    return "ANTHROPIC_API_KEY" if cfg.kind == "anthropic" else None


def build_provider(name: str, cfg: LLMProviderCfg, env: Mapping[str, str] | None = None) -> ChatProvider:
    key = provider_key(cfg, env)
    if cfg.kind == "anthropic":
        from tickersentinel.llm.anthropic_api import AnthropicProvider

        return AnthropicProvider(name, cfg, key)
    return OpenAICompatProvider(name, cfg, key)


def _signature(cfg: LLMProviderCfg, env: Mapping[str, str] | None) -> tuple[str, str | None]:
    """档案的“身份”：配置相同、密钥相同就沿用旧对象（LM Studio 管理器记着服务开没开、模型加载了没有）。"""
    return cfg.model_dump_json(), provider_key(cfg, env)


class LLMClient:
    def __init__(self, cfg: LLMCfg, providers: Mapping[str, ChatProvider] | None = None, *,
                 env: Mapping[str, str] | None = None):
        self.cfg = cfg
        self._env = env
        self.providers: dict[str, ChatProvider] = (
            dict(providers) if providers is not None
            else {name: build_provider(name, pcfg, env) for name, pcfg in cfg.providers.items()}
        )
        # 每个档案建出来时的配置 + 密钥：reconfigure 据此判断哪些档案没变、沿用旧对象（外面传进来的假供应商按同名档案记）
        self._sigs: dict[str, tuple[str, str | None]] = {
            name: _signature(cfg.providers[name], env) for name in self.providers if name in cfg.providers}
        # 换下来的旧档案：正在进行的归因 / 对话还拿着它，不立刻关；用它的调用全部结束后（或 aclose 时）再关。
        # 不按 timeout_seconds 定时关：一次对话有好几轮工具调用、LM Studio 还要先加载模型，可能比一次请求的超时长得多
        self._retired: list[ChatProvider] = []
        self._retire_tasks: set[asyncio.Task] = set()
        self._inflight: dict[int, int] = {}  # id(供应商) → 正在进行、可能用到它的调用数（_first_success 整条链都算）

    def reconfigure(self, cfg: LLMCfg, env: Mapping[str, str] | None = None) -> list[str]:
        """换成新的大模型配置（设置页改了档案 / 任务链，或 .env 里的密钥变了）：按新配置重建档案，配置和密钥都没变的沿用旧对象。
        env 不给时用构造时的（App 里是 None = 当前进程的 os.environ）。返回重建了的档案名（新增的也算；删掉的不列）。
        调用方共享这一个 LLMClient（简报、归因、对话、事件汇总、/scope），换完它们下一次调用就用新的。"""
        if env is not None:
            self._env = env
        env = self._env
        new: dict[str, ChatProvider] = {}
        sigs: dict[str, tuple[str, str | None]] = {}
        rebuilt: list[str] = []
        for name, pcfg in cfg.providers.items():
            sig = _signature(pcfg, env)
            old = self.providers.get(name)
            if old is not None and self._sigs.get(name) == sig:
                new[name] = old
            else:
                new[name] = build_provider(name, pcfg, env)
                rebuilt.append(name)
            sigs[name] = sig
        kept = {id(p) for p in new.values()}
        for p in self.providers.values():
            if id(p) not in kept:
                self._retire(p)
        self.cfg, self.providers, self._sigs = cfg, new, sigs
        if rebuilt:
            log.info("大模型档案已更新：%s", "、".join(rebuilt))
        return rebuilt

    def _retire(self, provider: ChatProvider) -> None:
        if any(p is provider for p in self._retired):
            return
        self._retired.append(provider)
        if not self._inflight.get(id(provider)):
            self._close_retired(provider)

    def _close_retired(self, provider: ChatProvider) -> None:
        """没有调用在用它了：从 _retired 拿掉并关闭（在后台关，不耽误调用方）。不在事件循环里时留给 aclose。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # 命令行、测试：等 aclose 时一起关
            return
        if not any(p is provider for p in self._retired):
            return
        self._retired = [p for p in self._retired if p is not provider]
        task = loop.create_task(_close(provider))
        self._retire_tasks.add(task)
        task.add_done_callback(self._retire_tasks.discard)

    def _hold(self, chain: list[ChatProvider]) -> None:
        for p in chain:
            self._inflight[id(p)] = self._inflight.get(id(p), 0) + 1

    def _release(self, chain: list[ChatProvider]) -> None:
        for p in chain:
            n = self._inflight.get(id(p), 0) - 1
            if n > 0:
                self._inflight[id(p)] = n
                continue
            self._inflight.pop(id(p), None)
            if any(r is p for r in self._retired):
                self._close_retired(p)

    async def health(self, provider: ChatProvider) -> str:
        """体检用：调这个档案的 health()，期间算“在用”（同 _first_success）——体检时（LM Studio 先加载模型，最长几分钟）
        在设置页改了档案或密钥，reconfigure 换下的旧对象等这次体检结束才关，不会报“client has been closed”。"""
        self._hold([provider])
        try:
            return await provider.health()
        finally:
            self._release([provider])

    def route(self, task: str) -> list[ChatProvider]:
        names: list[str] = getattr(self.cfg.tasks, task, [])
        return [self.providers[n] for n in names if n in self.providers and self.providers[n].configured]

    def available(self, task: str) -> bool:
        return bool(self.route(task))

    def describe(self, task: str) -> str:
        chain = self.route(task)
        return " → ".join(f"{p.name}({p.model})" for p in chain) if chain else "未配置（降级模式）"

    async def complete(self, task: str, *, system: str, prompt: str, max_tokens: int | None = None,
                       json_schema: dict | None = None, web_search: bool = False, max_searches: int = 4) -> LLMResult:
        return await self._first_success(task, lambda p: p.complete(
            system=system, prompt=prompt, max_tokens=max_tokens, json_schema=json_schema, web_search=web_search,
            max_searches=max_searches))

    async def complete_with_tools(self, task: str, *, system: str, prompt: str, tools: list[ToolSpec],
                                  execute: ToolExecutor, max_rounds: int = 4, max_tokens: int | None = None,
                                  system_no_tools: str | None = None) -> LLMResult:
        """带工具的多轮调用（对话用）。tools 为空时等同 complete（用 system_no_tools，没给就用 system）。
        system_no_tools 也交给不支持工具的供应商，让它按“查不了实时数据”的口径回答。"""
        if not tools:
            return await self.complete(task, system=system_no_tools or system, prompt=prompt, max_tokens=max_tokens)
        return await self._first_success(task, lambda p: p.complete_with_tools(
            system=system, prompt=prompt, tools=tools, execute=execute, max_rounds=max_rounds, max_tokens=max_tokens,
            system_no_tools=system_no_tools))

    async def _first_success(self, task: str, call: Callable[[ChatProvider], Awaitable[LLMResult]]) -> LLMResult:
        chain = self.route(task)
        if not chain:
            raise LLMUnavailable(f"任务 {task} 没有可用的大模型（检查 llm.tasks.{task} 与密钥）")
        errors: list[str] = []
        # 整条链在这次调用结束前都算“在用”：中途 reconfigure 换下来的档案（包括还没轮到的后备）等这次调用结束才关
        self._hold(chain)
        try:
            for provider in chain:
                try:
                    res = await call(provider)
                except LLMError as exc:
                    log.warning("大模型 %s 调用失败（任务 %s）：%s", provider.name, task, exc)
                    errors.append(str(exc))
                    continue
                except Exception as exc:  # 意料之外的错误也换下一个供应商，但留下完整堆栈
                    log.exception("大模型 %s 调用出错（任务 %s）", provider.name, task)
                    errors.append(f"[{provider.name}] {type(exc).__name__}: {exc}")
                    continue
                res.provider = provider.name
                return res
        finally:
            self._release(chain)
        raise LLMUnavailable("；".join(errors))

    async def aclose(self) -> None:
        if self._retire_tasks:  # 后台正在关的旧档案：等它关完（不取消，取消了就没人关了）
            await asyncio.gather(*list(self._retire_tasks), return_exceptions=True)
        retired, self._retired = self._retired, []
        for p in [*self.providers.values(), *retired]:
            await _close(p)


async def _close(p: ChatProvider) -> None:
    try:
        await p.aclose()
    except Exception:  # pragma: no cover
        log.debug("关闭大模型客户端出错", exc_info=True)


def extract_json(text: str, required_key: str | None = None) -> dict | None:
    """从模型输出里取出最后一个合法的 JSON 对象（容忍前后有说明文字或 ```json 代码块）。"""
    if not text:
        return None
    decoder = json.JSONDecoder()
    found: dict | None = None
    i = text.find("{")
    while i != -1:
        try:
            obj, end = decoder.raw_decode(text, i)
        except ValueError:
            i = text.find("{", i + 1)
            continue
        if isinstance(obj, dict) and (required_key is None or required_key in obj):
            found = obj
        i = text.find("{", end)
    return found
