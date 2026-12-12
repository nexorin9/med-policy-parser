"""med_policy_parser.web.sse — EventBus（单例）与 SSE 事件发布/订阅。

设计要点：
- 进程内单例：同 app 共享 EventBus 实例。
- 订阅者按 pdf_sha256 频道隔离：一个 PDF 一组订阅。
- publish_async(state, pdf_sha256, context) 在事件循环线程内投递；publish() 任意线程可用。
- 非阻塞队列 asyncio.Queue；心跳由订阅端按 heartbeat_seconds 触发。
- 客户端断开时 asyncio.CancelledError 会进入 finally，自动从订阅集合中清理。
- 不持有 FastAPI 引用，纯净进程内 pub/sub 单元。
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, AsyncIterator


@dataclass(frozen=True)
class Event:
    """一条状态跃迁事件。"""

    state: str
    pdf_sha256: str
    context: dict[str, Any] = field(default_factory=dict)
    ts: float = field(default_factory=time.time)

    def to_sse(self) -> str:
        """渲染为 SSE data 行（不含 event:/id: 前缀）。"""
        payload = {
            "state": self.state,
            "pdf_sha256": self.pdf_sha256,
            "ts": self.ts,
            "context": self.context,
        }
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


@dataclass(frozen=True)
class Heartbeat:
    """心跳哨兵；订阅端 yield 此对象供上层渲染 ``event: heartbeat`` 行。"""

    ts: float = field(default_factory=time.time)

    def to_sse(self) -> str:
        return f"event: heartbeat\ndata: {json.dumps({'ts': self.ts})}\n\n"


class EventBus:
    """进程内 EventBus 单例。

    线程模型：
    - ``subscribe()`` 必须在事件循环线程内调用（其内部创建 asyncio.Queue）。
    - ``publish_async()`` 必须在事件循环线程内调用。
    - ``publish()`` 可在任何线程调用；若在事件循环线程内则安排异步投递，
      否则仅递增 in-memory 状态（同步线程用例由业务侧负责）。
    """

    DEFAULT_HEARTBEAT_SECONDS = 1.0

    def __init__(self, heartbeat_seconds: float | None = None) -> None:
        self._lock = threading.Lock()
        self._subscribers: dict[str, set[asyncio.Queue]] = defaultdict(set)
        self._heartbeat_seconds = (
            heartbeat_seconds
            if heartbeat_seconds is not None
            else self.DEFAULT_HEARTBEAT_SECONDS
        )

    @property
    def heartbeat_seconds(self) -> float:
        return self._heartbeat_seconds

    # ------------------------------------------------------------------
    # 异步接口（必须在事件循环线程内）
    # ------------------------------------------------------------------

    async def publish_async(
        self, state: str, pdf_sha256: str, context: dict[str, Any] | None = None
    ) -> int:
        """异步发布：直接 put_nowait 到订阅队列。

        Returns: 投递成功的订阅者数。
        """
        evt = Event(state=state, pdf_sha256=pdf_sha256, context=context or {})
        queues = list(self._subscribers.get(pdf_sha256, ()))
        for q in queues:
            try:
                q.put_nowait(evt)
            except asyncio.QueueFull:  # pragma: no cover - 队列无上限
                pass
        return len(queues)

    async def subscribe(self, pdf_sha256: str) -> AsyncIterator[Any]:
        """异步订阅一个 pdf_sha256 频道。

        产出：``Event`` 或 ``Heartbeat``；客户端 ``asyncio.CancelledError`` 自动清理订阅。
        """
        q: asyncio.Queue = asyncio.Queue()
        with self._lock:
            self._subscribers[pdf_sha256].add(q)
        try:
            while True:
                try:
                    evt = await asyncio.wait_for(q.get(), timeout=self._heartbeat_seconds)
                except asyncio.TimeoutError:
                    yield Heartbeat()
                    continue
                yield evt
        finally:
            with self._lock:
                subs = self._subscribers.get(pdf_sha256)
                if subs is not None:
                    subs.discard(q)
                    if not subs:
                        self._subscribers.pop(pdf_sha256, None)

    # ------------------------------------------------------------------
    # 同步接口（任意线程）
    # ------------------------------------------------------------------

    def publish(
        self, state: str, pdf_sha256: str, context: dict[str, Any] | None = None
    ) -> int:
        """同步发布：若在事件循环线程内则安排异步投递；否则仅统计订阅者数。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            loop.create_task(
                self.publish_async(state, pdf_sha256, context or {})
            )
        return self.subscriber_count(pdf_sha256)

    def subscriber_count(self, pdf_sha256: str) -> int:
        with self._lock:
            return len(self._subscribers.get(pdf_sha256, ()))

    def active_channels(self) -> list[str]:
        with self._lock:
            return [k for k, v in self._subscribers.items() if v]

    def reset(self) -> None:
        """测试钩子：清空所有订阅（保留单例对象本身）。"""
        with self._lock:
            self._subscribers.clear()


# 单例 + 便捷访问
_bus: EventBus | None = None
_bus_lock = threading.Lock()


def get_event() -> EventBus:
    """返回进程内 EventBus 单例。"""
    global _bus
    if _bus is None:
        with _bus_lock:
            if _bus is None:
                _bus = EventBus()
    return _bus


def reset_event_bus() -> EventBus:
    """测试钩子：重置单例为全新实例并返回。"""
    global _bus
    with _bus_lock:
        _bus = EventBus()
    return _bus
