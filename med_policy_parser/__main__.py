"""``python -m med_policy_parser`` 入口：默认起 uvicorn 服务。

实际 4 子命令走 ``python -m med_policy_parser.cli`` / 显式 CLI 模块；
本入口仅服务启动与 ``--reload`` 等 uvicorn 选项透传。
"""

from __future__ import annotations

import argparse
import os

import uvicorn


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="med_policy_parser",
        description="med-policy-parser 服务入口（默认 uvicorn）",
    )
    parser.add_argument("--host", default="127.0.0.1", help="绑定 host（默认 127.0.0.1）")
    parser.add_argument("--port", default=8765, type=int, help="绑定 port（默认 8765）")
    parser.add_argument("--reload", action="store_true", help="开发态热重载")
    parser.add_argument(
        "--log-level",
        default="info",
        choices=("critical", "error", "warning", "info", "debug", "trace"),
    )
    return parser


def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()
    # 让 uvicorn 也读日志级别（保持一致）
    os.environ.setdefault("UVICORN_LOG_LEVEL", args.log_level)
    uvicorn.run(
        "med_policy_parser.web.app:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        log_level=args.log_level,
    )


if __name__ == "__main__":
    main()
