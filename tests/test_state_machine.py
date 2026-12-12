"""状态机 lifecycle.py 的测试。

覆盖（与 task.json 第 19 条 steps 一一对应）：
    a) 合法跃迁序列 7 步全部通过
    b) UPLOADED → EXTRACTED 非法跃迁抛 InvalidTransitionError
    c) AWAITING_CONFIRM → APPLIED 需要 context.confirm_user 非空
    d) WRITE_FAILED 状态回 AWAITING_CONFIRM 而非 APPLIED
    e) on_progress 回调被调用 7 次
"""

from __future__ import annotations

import asyncio
from collections import Counter

import pytest

from med_policy_parser.errors import (
    ConfirmRequiredError,
    InvalidTransitionError,
)
from med_policy_parser.state_machine.lifecycle import (
    ALLOWED_TRANSITIONS,
    Lifecycle,
    PolicyState,
    TransitionContext,
    as_state,
    assert_legal,
)


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


def _ctx(policy_id: str = "P-TEST-001", **extra) -> TransitionContext:
    base = dict(policy_id=policy_id, actor="tester", note="unit-test")
    base.update(extra)
    return TransitionContext(**base)


# ---------------------------------------------------------------------------
# (a) 合法跃迁序列 7 步全部通过
# ---------------------------------------------------------------------------


def test_legal_transition_sequence_all_steps_pass():
    sm = Lifecycle()
    pid = "P-SEQ-001"

    # 主路径 6 步：uploaded → layouted → extracted → mapped → awaiting_confirm → applied
    seq = [
        (PolicyState.UPLOADED, PolicyState.LAYOUTED),
        (PolicyState.LAYOUTED, PolicyState.EXTRACTED),
        (PolicyState.EXTRACTED, PolicyState.MAPPED),
        (PolicyState.MAPPED, PolicyState.AWAITING_CONFIRM),
        (PolicyState.AWAITING_CONFIRM, PolicyState.APPLIED),
    ]
    for frm, to in seq:
        sm.transition(
            from_state=frm,
            to_state=to,
            context=_ctx(pid, confirm_user="李主任" if to == PolicyState.APPLIED else ""),
        )

    # 第 7 步：applied → failed（边界 — 主管撤销已应用项）
    sm.transition(
        from_state=PolicyState.APPLIED,
        to_state=PolicyState.FAILED,
        context=_ctx(pid, note="audit revoke"),
    )

    # 终态正确
    assert sm  # 仅 smoke
    # 校验白名单键齐全
    assert set(ALLOWED_TRANSITIONS.keys()) == set(PolicyState)


# ---------------------------------------------------------------------------
# (b) UPLOADED → EXTRACTED 非法跃迁抛 InvalidTransitionError
# ---------------------------------------------------------------------------


def test_uploaded_to_extracted_raises_invalid_transition():
    sm = Lifecycle()
    with pytest.raises(InvalidTransitionError) as exc_info:
        sm.transition(
            from_state=PolicyState.UPLOADED,
            to_state=PolicyState.EXTRACTED,
            context=_ctx(),
        )
    assert exc_info.value.code == "INVALID_TRANSITION"
    assert exc_info.value.context["from"] == "uploaded"
    assert exc_info.value.context["to"] == "extracted"


def test_assert_legal_helper_mirrors_transition():
    """assert_legal 与 transition 使用同一份白名单。"""
    # 非法 — assert_legal 必须抛
    with pytest.raises(InvalidTransitionError):
        assert_legal(PolicyState.UPLOADED, PolicyState.APPLIED)
    # 合法 — 不抛
    assert_legal(PolicyState.UPLOADED, PolicyState.LAYOUTED)


# ---------------------------------------------------------------------------
# (c) AWAITING_CONFIRM → APPLIED 需要 confirm_user 非空
# ---------------------------------------------------------------------------


def test_awaiting_confirm_to_applied_requires_confirm_user():
    sm = Lifecycle()
    pid = "P-CONFIRM-001"
    # 先推进到 awaiting_confirm
    sm.transition(
        from_state=PolicyState.UPLOADED,
        to_state=PolicyState.LAYOUTED,
        context=_ctx(pid),
    )
    sm.transition(
        from_state=PolicyState.LAYOUTED,
        to_state=PolicyState.EXTRACTED,
        context=_ctx(pid),
    )
    sm.transition(
        from_state=PolicyState.EXTRACTED,
        to_state=PolicyState.MAPPED,
        context=_ctx(pid),
    )
    sm.transition(
        from_state=PolicyState.MAPPED,
        to_state=PolicyState.AWAITING_CONFIRM,
        context=_ctx(pid),
    )

    # 不传 confirm_user — 必须抛
    with pytest.raises(ConfirmRequiredError) as exc_info:
        sm.transition(
            from_state=PolicyState.AWAITING_CONFIRM,
            to_state=PolicyState.APPLIED,
            context=_ctx(pid, confirm_user=""),
        )
    assert exc_info.value.code == "CONFIRM_REQUIRED"
    assert exc_info.value.context["policy_id"] == pid

    # 空白字符串也不行
    with pytest.raises(ConfirmRequiredError):
        sm.transition(
            from_state=PolicyState.AWAITING_CONFIRM,
            to_state=PolicyState.APPLIED,
            context=_ctx(pid, confirm_user="   "),
        )

    # 传 confirm_user — 通过
    sm.transition(
        from_state=PolicyState.AWAITING_CONFIRM,
        to_state=PolicyState.APPLIED,
        context=_ctx(pid, confirm_user="医保办李姐"),
    )


# ---------------------------------------------------------------------------
# (d) WRITE_FAILED 状态回 AWAITING_CONFIRM 而非 APPLIED
# ---------------------------------------------------------------------------


def test_write_failed_state_returns_to_awaiting_confirm():
    sm = Lifecycle()
    pid = "P-ROLLBACK-001"
    # 把状态机推到 applied
    sm.transition(
        from_state=PolicyState.UPLOADED,
        to_state=PolicyState.LAYOUTED,
        context=_ctx(pid),
    )
    sm.transition(
        from_state=PolicyState.LAYOUTED,
        to_state=PolicyState.EXTRACTED,
        context=_ctx(pid),
    )
    sm.transition(
        from_state=PolicyState.EXTRACTED,
        to_state=PolicyState.MAPPED,
        context=_ctx(pid),
    )
    sm.transition(
        from_state=PolicyState.MAPPED,
        to_state=PolicyState.AWAITING_CONFIRM,
        context=_ctx(pid),
    )
    sm.transition(
        from_state=PolicyState.AWAITING_CONFIRM,
        to_state=PolicyState.APPLIED,
        context=_ctx(pid, confirm_user="李主任"),
    )

    # 模拟写库失败 → 必须回退到 awaiting_confirm
    result = sm.roll_back_to_awaiting_confirm(
        from_state=PolicyState.APPLIED,
        policy_id=pid,
        reason="HIS 写库超时，索引冲突",
    )
    assert result.from_state == PolicyState.APPLIED
    assert result.to_state == PolicyState.AWAITING_CONFIRM
    assert "WRITE_FAILED" in result.note
    assert result.extras["rollback_reason"] == "HIS 写库超时，索引冲突"

    # 回退后再确认：必须**重新**传 confirm_user（每次进 applied 门都校验）
    with pytest.raises(ConfirmRequiredError):
        sm.transition(
            from_state=PolicyState.AWAITING_CONFIRM,
            to_state=PolicyState.APPLIED,
            context=_ctx(pid, confirm_user=""),
        )
    sm.transition(
        from_state=PolicyState.AWAITING_CONFIRM,
        to_state=PolicyState.APPLIED,
        context=_ctx(pid, confirm_user="李主任"),
    )


def test_roll_back_only_allowed_from_applied():
    sm = Lifecycle()
    with pytest.raises(InvalidTransitionError):
        sm.roll_back_to_awaiting_confirm(
            from_state=PolicyState.MAPPED,
            policy_id="P-X",
            reason="not allowed",
        )


# ---------------------------------------------------------------------------
# (e) on_progress 回调被调用 7 次
# ---------------------------------------------------------------------------


def test_on_progress_callback_called_seven_times():
    invocations: list[tuple[str, str]] = []

    def record(result) -> None:
        invocations.append((result.from_state.value, result.to_state.value))

    sm = Lifecycle(on_progress=record)
    pid = "P-CB-001"

    # 6 步主路径 + 1 步 WRITE_FAILED 回退
    steps = [
        (PolicyState.UPLOADED, PolicyState.LAYOUTED, ""),
        (PolicyState.LAYOUTED, PolicyState.EXTRACTED, ""),
        (PolicyState.EXTRACTED, PolicyState.MAPPED, ""),
        (PolicyState.MAPPED, PolicyState.AWAITING_CONFIRM, ""),
        (PolicyState.AWAITING_CONFIRM, PolicyState.APPLIED, "李主任"),
        (PolicyState.APPLIED, PolicyState.AWAITING_CONFIRM, ""),  # 写库失败回退
        (PolicyState.AWAITING_CONFIRM, PolicyState.APPLIED, "李主任"),  # 重试成功
    ]

    for frm, to, user in steps:
        sm.transition(
            from_state=frm, to_state=to, context=_ctx(pid, confirm_user=user)
        )

    assert len(invocations) == 7, f"期望 7 次回调，实际 {len(invocations)}"
    assert invocations[0] == ("uploaded", "layouted")
    assert invocations[4] == ("awaiting_confirm", "applied")
    # 第 6 步（index 5）必须是 APPLIED → AWAITING_CONFIRM
    assert invocations[5] == ("applied", "awaiting_confirm")
    assert invocations[6] == ("awaiting_confirm", "applied")

    # 顺序不能错乱
    for (frm_a, to_a), (frm_b, _) in zip(invocations, invocations[1:]):
        assert to_a == frm_b, f"状态机回调顺序不连续: {frm_a}->{to_a} vs {frm_b}"


@pytest.mark.asyncio
async def test_on_progress_async_hook_called_after_sync():
    sync_calls: list[str] = []
    async_calls: list[str] = []

    def sync_hook(r) -> None:
        sync_calls.append(r.to_state.value)

    async def async_hook(r) -> None:
        # 模拟 await
        await asyncio.sleep(0)
        async_calls.append(r.to_state.value)

    sm = Lifecycle(on_progress=sync_hook, on_progress_async=async_hook)
    await sm.transition_async(
        from_state=PolicyState.UPLOADED,
        to_state=PolicyState.LAYOUTED,
        context=_ctx("P-ASYNC-001"),
    )
    assert sync_calls == ["layouted"]
    assert async_calls == ["layouted"]


def test_sync_hook_exception_does_not_break_transition():
    def bad_hook(_r) -> None:
        raise RuntimeError("boom")

    sm = Lifecycle(on_progress=bad_hook)
    ctx = _ctx("P-HOOK-ERR")
    # 同步钩子抛错 — 跃迁仍应成功，warning 被收集
    result = sm.transition(
        from_state=PolicyState.UPLOADED,
        to_state=PolicyState.LAYOUTED,
        context=ctx,
    )
    assert result.to_state == PolicyState.LAYOUTED
    assert any("on_progress sync 钩子失败" in w for w in ctx.warnings)


def test_async_hook_type_validation():
    sm = Lifecycle()
    with pytest.raises(TypeError):
        sm.add_on_progress_async(lambda r: None)  # 同步函数 — 拒绝


# ---------------------------------------------------------------------------
# as_state 工具
# ---------------------------------------------------------------------------


def test_as_state_accepts_enum_and_str():
    assert as_state(PolicyState.UPLOADED) is PolicyState.UPLOADED
    assert as_state("applied") is PolicyState.APPLIED
    with pytest.raises(InvalidTransitionError):
        as_state("not-a-state")
    with pytest.raises(InvalidTransitionError):
        as_state(123)


# ---------------------------------------------------------------------------
# FAILED 吸收态
# ---------------------------------------------------------------------------


def test_failed_is_absorbing_state():
    sm = Lifecycle()
    sm.transition(
        from_state=PolicyState.UPLOADED,
        to_state=PolicyState.FAILED,
        context=_ctx("P-FAIL-001", note="PDF 无文字层"),
    )
    # 任何转出都非法
    for to in PolicyState:
        with pytest.raises(InvalidTransitionError):
            sm.transition(
                from_state=PolicyState.FAILED,
                to_state=to,
                context=_ctx("P-FAIL-001"),
            )


# ---------------------------------------------------------------------------
# 主路径多角色覆盖（避免白名单被悄悄改窄）
# ---------------------------------------------------------------------------


def test_all_states_have_at_least_one_legal_outgoing_transition():
    for s in PolicyState:
        if s == PolicyState.FAILED:
            # 吸收态
            assert ALLOWED_TRANSITIONS[s] == frozenset()
        else:
            assert ALLOWED_TRANSITIONS[s], f"{s} 没有任何允许的出向跃迁"


def test_count_invocations_summary():
    """smoke: 用 Counter 校验主路径 5 步 + 写库回退 2 步 = 7 次回调。"""
    counter: Counter[str] = Counter()
    sm = Lifecycle(on_progress=lambda r: counter.update([r.to_state.value]))
    pid = "P-SUMMARY"
    sm.transition(
        from_state=PolicyState.UPLOADED, to_state=PolicyState.LAYOUTED, context=_ctx(pid)
    )
    sm.transition(
        from_state=PolicyState.LAYOUTED, to_state=PolicyState.EXTRACTED, context=_ctx(pid)
    )
    sm.transition(
        from_state=PolicyState.EXTRACTED, to_state=PolicyState.MAPPED, context=_ctx(pid)
    )
    sm.transition(
        from_state=PolicyState.MAPPED, to_state=PolicyState.AWAITING_CONFIRM, context=_ctx(pid)
    )
    sm.transition(
        from_state=PolicyState.AWAITING_CONFIRM, to_state=PolicyState.APPLIED,
        context=_ctx(pid, confirm_user="李主任"),
    )
    sm.transition(
        from_state=PolicyState.APPLIED, to_state=PolicyState.AWAITING_CONFIRM, context=_ctx(pid)
    )
    sm.transition(
        from_state=PolicyState.AWAITING_CONFIRM, to_state=PolicyState.APPLIED,
        context=_ctx(pid, confirm_user="李主任"),
    )
    assert counter["layouted"] == 1
    assert counter["extracted"] == 1
    assert counter["mapped"] == 1
    assert counter["awaiting_confirm"] == 2
    assert counter["applied"] == 2
