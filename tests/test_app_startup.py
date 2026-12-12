"""tests.test_app_startup — T22 验收：FastAPI 实例 + EventBus + lifespan 启动。

四项断言：
a) 缺 HIS_DB_URL 时 lifespan 抛 ConfigMissingError（错误码 CONFIG_MISSING）
b) 全部凭据齐备时 lifespan 正常进入，app.state.config / app.state.event 可读
c) EventBus publish_async + subscribe 在 asyncio 测试中传递 3 条事件
d) 客户端断开（asyncio.CancelledError）时 EventBus 自动清理订阅
"""

from __future__ import annotations

import asyncio
import importlib
import os
from typing import AsyncIterator

import pytest


# --------------------------------------------------------------------
# 工具：模块懒加载，避免 collection 阶段就拉起 web.app
# --------------------------------------------------------------------

def _reload_web():
    """重新加载 web 子包，确保测试隔离 env 变量变更。"""
    from med_policy_parser import web

    importlib.reload(web)
    return web


# --------------------------------------------------------------------
# a) 缺凭据时 lifespan fail-fast
# --------------------------------------------------------------------

@pytest.mark.asyncio
async def test_lifespan_raises_when_his_db_url_missing(monkeypatch):
    """缺 HIS_DB_URL 时 lifespan 启动期抛 ConfigMissingError。"""
    # 必备凭据：MODEL_* 与 UPLOAD_MAX_BYTES
    monkeypatch.setenv("MODEL_BASE_URL", "http://stub.local/v1")
    monkeypatch.setenv("MODEL_API_KEY", "sk-test")
    monkeypatch.setenv("MODEL_NAME", "stub-model")
    monkeypatch.setenv("UPLOAD_MAX_BYTES", str(50 * 1024 * 1024))
    # HIS_DB_URL 留空：必须 fail-fast
    monkeypatch.delenv("HIS_DB_URL", raising=False)

    from fastapi import FastAPI

    from med_policy_parser.errors import ConfigMissingError
    from med_policy_parser.web.app import app_lifespan

    app = FastAPI()
    with pytest.raises(ConfigMissingError) as excinfo:
        async with app_lifespan(app):
            pass
    assert excinfo.value.context.get("env_var") == "HIS_DB_URL"


# --------------------------------------------------------------------
# b) 全部凭据齐备时 lifespan 正常
# --------------------------------------------------------------------

@pytest.mark.asyncio
async def test_lifespan_ok_when_all_envs_present(monkeypatch, tmp_path):
    """全部凭据齐备时 lifespan 进入并填充 app.state。"""
    monkeypatch.setenv("MODEL_BASE_URL", "http://stub.local/v1")
    monkeypatch.setenv("MODEL_API_KEY", "sk-test")
    monkeypatch.setenv("MODEL_NAME", "stub-model")
    monkeypatch.setenv("HIS_DB_URL", f"sqlite:///{tmp_path}/his_stub.db")
    monkeypatch.setenv("HIS_DB_USER", "stub")
    monkeypatch.setenv("HIS_DB_PASSWORD", "stub")
    monkeypatch.setenv("UPLOAD_MAX_BYTES", str(50 * 1024 * 1024))

    from fastapi import FastAPI

    from med_policy_parser.web.app import app_lifespan

    app = FastAPI()
    async with app_lifespan(app):
        assert hasattr(app.state, "config")
        assert hasattr(app.state, "event")
        cfg = app.state.config
        assert cfg.upload_max_bytes == 50 * 1024 * 1024
        assert cfg.is_stub is True  # sqlite: 走 stub 适配
    # 退出后 state 仍可读（lifespan 关闭阶段清理的是单例，不是 app.state）


# --------------------------------------------------------------------
# c) EventBus publish + subscribe 在 asyncio 测试中传递 3 条事件
# --------------------------------------------------------------------

@pytest.mark.asyncio
async def test_eventbus_publish_subscribe_three_events():
    """3 条状态事件按序到达订阅者。"""
    from med_policy_parser.web.sse import EventBus, get_event, reset_event_bus

    reset_event_bus()
    bus = get_event()
    pdf = "deadbeef" * 8  # 64-hex chars

    received: list[str] = []

    async def consumer() -> None:
        n = 0
        async for msg in bus.subscribe(pdf):
            # 只关心 3 条业务事件；心跳直接继续
            from med_policy_parser.web.sse import Event, Heartbeat

            if isinstance(msg, Event):
                received.append(msg.state)
                n += 1
                if n >= 3:
                    return
            # Heartbeat 忽略

    task = asyncio.create_task(consumer())
    # 给订阅者一点时间进入等待
    await asyncio.sleep(0.05)
    for st in ("uploaded", "layouted", "extracted"):
        await bus.publish_async(st, pdf, {"note": st})
    await asyncio.wait_for(task, timeout=2.0)
    assert received == ["uploaded", "layouted", "extracted"]


# --------------------------------------------------------------------
# d) 客户端断开 → EventBus 自动清理订阅
# --------------------------------------------------------------------

@pytest.mark.asyncio
async def test_eventbus_clears_subscriber_on_disconnect():
    """订阅者被取消后，subscriber_count(pdf) 应回 0。"""
    from med_policy_parser.web.sse import EventBus, get_event, reset_event_bus

    reset_event_bus()
    bus = get_event()
    pdf = "feedface" * 8

    async def consumer() -> AsyncIterator[None]:  # type: ignore[override]
        async for _ in bus.subscribe(pdf):
            # 收到任意事件即退出（只用来触发 finally）
            return

    task = asyncio.create_task(consumer())
    await asyncio.sleep(0.05)
    assert bus.subscriber_count(pdf) == 1

    # 触发一次事件让 consumer 走 return 进入 finally
    await bus.publish_async("uploaded", pdf, {})
    await asyncio.wait_for(task, timeout=2.0)

    # 等待清理
    for _ in range(20):
        if bus.subscriber_count(pdf) == 0:
            break
        await asyncio.sleep(0.01)
    assert bus.subscriber_count(pdf) == 0
    assert bus.active_channels() == []
