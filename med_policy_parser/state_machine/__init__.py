"""医保政策解析的六态生命周期（state_machine）。

公开入口：
    PolicyState     枚举，7 个状态值。
    Lifecycle       状态机主体，强制合法跃迁与人工确认门。

详见 lifecycle.py。本子包不依赖 web / his_writer，写库与 SSE 仅在调用方
按需注入 on_progress / on_progress_async 钩子。
"""

from med_policy_parser.state_machine.lifecycle import (
    ALLOWED_TRANSITIONS,
    Lifecycle,
    PolicyState,
    TransitionContext,
    TransitionResult,
)

__all__ = [
    "ALLOWED_TRANSITIONS",
    "Lifecycle",
    "PolicyState",
    "TransitionContext",
    "TransitionResult",
]
