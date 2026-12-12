"""CLI 子包（4 子命令：healthcheck / replay / doctor / export）。

仅供信息科与医保办主管运维通道使用，不向医保办经办暴露。
python -m med_policy_parser.cli <subcommand> 是公开入口；
python -m med_policy_parser 默认起 uvicorn 服务（见 ``__main__.py``）。
"""

from med_policy_parser.cli.commands import (
    cmd_doctor,
    cmd_export,
    cmd_healthcheck,
    cmd_replay,
    main,
)

__all__ = [
    "cmd_doctor",
    "cmd_export",
    "cmd_healthcheck",
    "cmd_replay",
    "main",
]
