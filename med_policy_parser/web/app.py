"""med_policy_parser.web.app — FastAPI 实例与 lifespan 启动（环境变量 fail-fast）。

设计要点：
- lifespan 启动时调 Config.from_env()，缺凭据立即抛 ConfigMissingError，
  进程不进入服务期。
- EventBus 单例在 lifespan 内初始化（也允许按需 get_event() 自动创建）。
- CORS 中间件仅允许本机（同源）；不放宽。
- 静态文件挂载 /static 与 /。
- 路由占位（upload / events / confirm / sql-preview / export）由 T23-T27 挂载。
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from ..config import Config, ConfigMissingError
from ..errors import ERROR_HTTP_MAP, AppError
from .sse import get_event, reset_event_bus

logger = logging.getLogger("med_policy_parser.web.app")


@asynccontextmanager
async def app_lifespan(app: FastAPI):  # noqa: ARG001 — FastAPI 签名
    """FastAPI lifespan：启动期 fail-fast 校验 + 资源初始化；关闭期清理。"""
    # 启动期
    try:
        cfg = Config.from_env()
    except ConfigMissingError as exc:
        logger.error("startup aborted: %s (env_var=%s)", exc, exc.context.get("env_var"))
        raise

    logger.info(
        "startup ok is_stub=%s upload_max_bytes=%d",
        cfg.is_stub,
        cfg.upload_max_bytes,
    )
    # EventBus 单例预热（让 get_event() 拿到可用的实例）。
    bus = get_event()
    app.state.event = bus
    app.state.config = cfg

    try:
        yield
    finally:
        # 关闭期：清理 EventBus 单例，避免下一个 lifespan 残留。
        reset_event_bus()
        logger.info("shutdown ok")


def _resolve_static_dir() -> Path:
    """定位静态文件目录。允许环境变量覆盖，否则用项目子目录的 web/static。"""
    env = os.environ.get("MED_POLICY_PARSER_STATIC_DIR")
    if env:
        return Path(env)
    return Path(__file__).resolve().parent / "static"


def create_app() -> FastAPI:
    """工厂：可重复创建 FastAPI 实例（便于测试）。"""
    app = FastAPI(
        title="med-policy-parser",
        version="0.1.0",
        lifespan=app_lifespan,
    )

    # CORS：仅本机 + 显式 allow_credentials（False 默认）。
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://127.0.0.1", "http://localhost"],
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
    )

    static_dir = _resolve_static_dir()
    if static_dir.exists():
        # /static 显式挂载 + / 根挂载（指向 index.html）。
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

        @app.get("/", include_in_schema=False)
        async def root_index():  # pragma: no cover - 由测试客户端覆盖
            from fastapi.responses import FileResponse

            return FileResponse(str(static_dir / "index.html"))
    else:  # pragma: no cover - 业务必建
        @app.get("/", include_in_schema=False)
        async def root_placeholder():
            return {"status": "ok", "service": "med-policy-parser", "note": "static not built yet"}

    # 占位路由：upload / events / confirm / sql-preview / export
    # —— 由 T23–T27 在 routes/ 子包中挂载。
    from .routes import register_placeholder_routes

    register_placeholder_routes(app)

    # 业务异常 → HTTP：按 ERROR_HTTP_MAP 翻译成对应 status_code，
    # 保留 code/message/context 三个字段给前端 / CLI 解析。
    @app.exception_handler(AppError)
    async def _app_error_handler(_request, exc: AppError):  # type: ignore[no-redef]
        from fastapi.responses import JSONResponse

        status_code = ERROR_HTTP_MAP.get(exc.code, 500)
        return JSONResponse(
            status_code=status_code, content={"detail": exc.to_dict()}
        )

    @app.get("/api/health", include_in_schema=False)
    async def healthcheck():
        return {"status": "ok", "service": "med-policy-parser"}

    return app


# 进程级默认实例（uvicorn 入口用）。
app = create_app()
