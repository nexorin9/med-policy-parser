"""``python -m med_policy_parser.cli`` 入口：4 子命令的对外入口。

调用 ``main(argv)`` 派发到 ``cli.commands`` 的 argparse 处理器。
"""

from med_policy_parser.cli.commands import main

if __name__ == "__main__":
    raise SystemExit(main())
