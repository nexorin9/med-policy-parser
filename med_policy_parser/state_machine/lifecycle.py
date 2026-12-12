"""医保政策文件的状态机主体（六态 + 终态）。

设计要点（与 spec.md / plan.md 强对齐）：

- 状态枚举 ``PolicyState`` 共 **7** 个值（UPLOADED / LAYOUTED / EXTRACTED /
  MAPPED / AWAITING_CONFIRM / APPLIED / FAILED）。其中 FAILED 不属于主路径
  终点，仅表示"前置态异常后落地保留"，不是 APPLIED 的别名。
- ``ALLOWED_TRANSITIONS`` 是**显式白名单**，凡未列入此字典的 from → to
  一律抛 ``InvalidTransitionError``（错误码 INVALID_TRANSITION）。这避免了
  "默认 + 例外" 风格的状态机在分支增多后悄悄漏放的状态空间爆炸。
- ``AWAITING_CONFIRM → APPLIED`` 是**人工确认门**：`context.confirm_user`
  必须非空字符串，否则抛 ``ConfirmRequiredError``（错误码 CONFIRM_REQUIRED）。
  这是医保办主管点"确认"动作的硬门 — 系统不得自作主张写库。
- 写库失败 → ``WRITE_FAILED`` 路径：从 APPLIED 回退到 AWAITING_CONFIRM，
  不允许直接跳到 APPLIED 后再静默回退（防止"看似成功实则未落库"的错位）。
- ``on_progress`` / ``on_progress_async`` 钩子：每次 ``transition`` 成功
  后均会调用，便于 SSE 推送、审计写盘、UI 进度条刷新。同步钩子失败**不会**
  改变状态机结果（已成功落库的回退代价更高），但会被记录到 ``context.warnings``。

调用方（routes / CLI）只通过 ``Lifecycle`` 推进状态；**不**直接 setattr
``current_state``，避免状态机外的"暗门"推进。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Awaitable, Callable, Mapping

from med_policy_parser.errors import (
    ConfirmRequiredError,
    InvalidTransitionError,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 状态枚举
# ---------------------------------------------------------------------------


class PolicyState(str, Enum):
    """医保政策解析生命周期状态。

    字符串值直接用于 SSE event / 审计日志 / DB 落盘，避免枚举在跨层
    传递时被二次 mapping。
    """

    UPLOADED = "uploaded"
    LAYOUTED = "layouted"
    EXTRACTED = "extracted"
    MAPPED = "mapped"
    AWAITING_CONFIRM = "awaiting_confirm"
    APPLIED = "applied"
    FAILED = "failed"

    # 注：WRITE_FAILED 是**事件**，不是状态。写库失败的回退目标态是
    # AWAITING_CONFIRM（见 Lifecycle.roll_back_to_awaiting_confirm），
    # 由 TransitionResult.note 字段携带 "WRITE_FAILED rollback: <原因>" 字样，
    # 供审计日志与 SSE 消费方识别。


# ---------------------------------------------------------------------------
# 允许的跃迁白名单
# ---------------------------------------------------------------------------


# 主路径：uploaded → layouted → extracted → mapped → awaiting_confirm → applied
# 任何前置态失败 → failed（保留 PDF / 中间产物，不静默删除）。
# 写库失败回退：applied → awaiting_confirm（下次可幂等重试）。
ALLOWED_TRANSITIONS: dict[PolicyState, frozenset[PolicyState]] = {
    PolicyState.UPLOADED: frozenset(
        {PolicyState.LAYOUTED, PolicyState.FAILED}
    ),
    PolicyState.LAYOUTED: frozenset(
        {PolicyState.EXTRACTED, PolicyState.FAILED}
    ),
    PolicyState.EXTRACTED: frozenset(
        {PolicyState.MAPPED, PolicyState.FAILED}
    ),
    PolicyState.MAPPED: frozenset(
        {PolicyState.AWAITING_CONFIRM, PolicyState.FAILED}
    ),
    PolicyState.AWAITING_CONFIRM: frozenset(
        {PolicyState.APPLIED, PolicyState.FAILED}
    ),
    PolicyState.APPLIED: frozenset(
        # 写库失败回退：不是终态，可重试 applied
        {PolicyState.AWAITING_CONFIRM, PolicyState.FAILED}
    ),
    # FAILED 是吸收态（人工处置或重新上传新一条；不在本机内部再转出）
    PolicyState.FAILED: frozenset(),
}


# ---------------------------------------------------------------------------
# 跃迁上下文
# ---------------------------------------------------------------------------


@dataclass
class TransitionContext:
    """状态跃迁上下文。

    字段：
        policy_id         政策记录主键（字符串，由调用方决定；可为临时 UUID）。
        confirm_user      人工确认用户名（医保办主管）。``AWAITING_CONFIRM → APPLIED``
                          必填，其余跃迁可选。
        actor             触发跃迁的角色 / 系统名（默认 "system"）。
        note              备注（如"OCR 失败" / "医保办主管李姐复核通过"）。
        extras            调用方私有载荷（不进 audit_log JSONL 的核心字段）。
        warnings          由钩子 / 副作用收集的告警；不抛错，仅记日志。
    """

    policy_id: str
    confirm_user: str = ""
    actor: str = "system"
    note: str = ""
    extras: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


@dataclass
class TransitionResult:
    """一次跃迁的执行结果。

    用于 SSE event / 审计 / UI 进度展示。
    """

    policy_id: str
    from_state: PolicyState
    to_state: PolicyState
    actor: str
    note: str
    at: str  # ISO 8601 UTC 时间戳
    extras: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 钩子签名
# ---------------------------------------------------------------------------


SyncProgressHook = Callable[[TransitionResult], None]
AsyncProgressHook = Callable[[TransitionResult], Awaitable[None]]


# ---------------------------------------------------------------------------
# 状态机主体
# ---------------------------------------------------------------------------


class Lifecycle:
    """六态生命周期状态机。

    用法：
        sm = Lifecycle()
        sm.transition(
            from_state=PolicyState.UPLOADED,
            to_state=PolicyState.LAYOUTED,
            context=TransitionContext(policy_id="P-2026-0001"),
            on_progress=lambda r: print(r.to_state, r.at),
        )
    """

    def __init__(
        self,
        *,
        on_progress: SyncProgressHook | None = None,
        on_progress_async: AsyncProgressHook | None = None,
    ) -> None:
        self._sync_hooks: list[SyncProgressHook] = []
        self._async_hooks: list[AsyncProgressHook] = []
        if on_progress is not None:
            self._sync_hooks.append(on_progress)
        if on_progress_async is not None:
            self._async_hooks.append(on_progress_async)

    # -------- 钩子注册 --------

    def add_on_progress(self, hook: SyncProgressHook) -> None:
        if not callable(hook):
            raise TypeError("on_progress 钩子必须是可调用对象")
        self._sync_hooks.append(hook)

    def add_on_progress_async(self, hook: AsyncProgressHook) -> None:
        if not callable(hook):
            raise TypeError("on_progress_async 钩子必须是 async 可调用对象")

        if not inspect.iscoroutinefunction(hook):
            raise TypeError("on_progress_async 钩子必须以 async def 定义")
        self._async_hooks.append(hook)

    # -------- 主入口 --------

    def transition(
        self,
        *,
        from_state: PolicyState,
        to_state: PolicyState,
        context: TransitionContext,
    ) -> TransitionResult:
        """执行一次状态跃迁。

        抛错：
            InvalidTransitionError    from → to 不在白名单（HTTP 409）。
            ConfirmRequiredError      AWAITING_CONFIRM → APPLIED 但
                                      context.confirm_user 为空（HTTP 409）。
        """
        if not isinstance(from_state, PolicyState):
            raise InvalidTransitionError(
                f"from_state 必须是 PolicyState，实际: {type(from_state).__name__}",
                context={"got": str(from_state)},
            )
        if not isinstance(to_state, PolicyState):
            raise InvalidTransitionError(
                f"to_state 必须是 PolicyState，实际: {type(to_state).__name__}",
                context={"got": str(to_state)},
            )

        allowed = ALLOWED_TRANSITIONS.get(from_state, frozenset())
        if to_state not in allowed:
            raise InvalidTransitionError(
                f"非法跃迁: {from_state.value} -> {to_state.value}",
                context={
                    "policy_id": context.policy_id,
                    "from": from_state.value,
                    "to": to_state.value,
                    "allowed": sorted(s.value for s in allowed),
                },
            )

        # 人工确认门
        if (
            from_state == PolicyState.AWAITING_CONFIRM
            and to_state == PolicyState.APPLIED
        ):
            if not (context.confirm_user and context.confirm_user.strip()):
                raise ConfirmRequiredError(
                    "AWAITING_CONFIRM → APPLIED 必须由医保办主管确认 (confirm_user 非空)",
                    context={
                        "policy_id": context.policy_id,
                        "actor": context.actor,
                    },
                )

        result = TransitionResult(
            policy_id=context.policy_id,
            from_state=from_state,
            to_state=to_state,
            actor=context.actor,
            note=context.note,
            at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            extras=dict(context.extras or {}),
        )

        self._invoke_sync_hooks(result, context)
        return result

    # -------- 异步驱动（给 SSE / 异步 orchestrator） --------

    async def transition_async(
        self,
        *,
        from_state: PolicyState,
        to_state: PolicyState,
        context: TransitionContext,
    ) -> TransitionResult:
        """异步版本的 transition；额外触发 on_progress_async 钩子。

        同步钩子仍然会先被触发（顺序：sync → async），便于审计写盘先于
        异步 SSE 广播。
        """
        result = self.transition(
            from_state=from_state, to_state=to_state, context=context
        )
        await self._invoke_async_hooks(result, context)
        return result

    # -------- 回退便捷方法 --------

    def roll_back_to_awaiting_confirm(
        self,
        *,
        from_state: PolicyState,
        policy_id: str,
        reason: str,
        actor: str = "system",
    ) -> TransitionResult:
        """从 APPLIED 回退到 AWAITING_CONFIRM（写库失败时使用）。

        这是 spec 要求的"WRITE_FAILED 后回 AWAITING_CONFIRM"的语义实现：
        不是从 APPLIED 静默保留 FAILED，而是回退到上一次确认门前，
        让医保办主管可重新点确认 + 后续可幂等重试写库。
        """
        if from_state != PolicyState.APPLIED:
            raise InvalidTransitionError(
                "WRITE_FAILED 回退仅允许从 APPLIED 触发",
                context={"from": from_state.value, "policy_id": policy_id},
            )
        ctx = TransitionContext(
            policy_id=policy_id,
            actor=actor,
            note=f"WRITE_FAILED rollback: {reason}",
            extras={"rollback_reason": reason},
        )
        return self.transition(
            from_state=PolicyState.APPLIED,
            to_state=PolicyState.AWAITING_CONFIRM,
            context=ctx,
        )

    # -------- 内部：钩子派发 --------

    def _invoke_sync_hooks(
        self, result: TransitionResult, context: TransitionContext
    ) -> None:
        for hook in list(self._sync_hooks):
            try:
                hook(result)
            except Exception as exc:  # noqa: BLE001
                msg = f"on_progress sync 钩子失败: {exc!r}"
                logger.warning(msg, extra={"policy_id": result.policy_id})
                context.warnings.append(msg)

    async def _invoke_async_hooks(
        self, result: TransitionResult, context: TransitionContext
    ) -> None:
        for hook in list(self._async_hooks):
            try:
                await hook(result)
            except Exception as exc:  # noqa: BLE001
                msg = f"on_progress_async 钩子失败: {exc!r}"
                logger.warning(msg, extra={"policy_id": result.policy_id})
                context.warnings.append(msg)
                # 继续派发剩余钩子（不 raise），避免单点故障阻断 SSE
                continue


# ---------------------------------------------------------------------------
# 工具函数（供 tests / orchestrator 共用）
# ---------------------------------------------------------------------------


def assert_legal(
    from_state: PolicyState, to_state: PolicyState
) -> None:
    """只判断"是否合法跃迁"，不构造 TransitionResult。

    供 orchestrator 在编排前预检；与 ``Lifecycle.transition`` 的白名单
    同步维护（同一份 ALLOWED_TRANSITIONS）。
    """
    if to_state not in ALLOWED_TRANSITIONS.get(from_state, frozenset()):
        raise InvalidTransitionError(
            f"非法跃迁: {from_state.value} -> {to_state.value}",
            context={
                "from": from_state.value,
                "to": to_state.value,
            },
        )


def as_state(value: Any) -> PolicyState:
    """将外部字符串（DB / SSE / 旧任务上下文）映射回 PolicyState。

    找不到时抛 InvalidTransitionError（保持错误码一致性）。
    """
    if isinstance(value, PolicyState):
        return value
    if isinstance(value, str):
        try:
            return PolicyState(value)
        except ValueError as exc:
            raise InvalidTransitionError(
                f"未知状态字面量: {value!r}",
                context={"got": value},
            ) from exc
    raise InvalidTransitionError(
        f"无法转换为 PolicyState: {type(value).__name__}",
        context={"got": str(value)},
    )
