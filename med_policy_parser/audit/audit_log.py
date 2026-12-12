"""审计追加写：按月切分 + 24 月保留 + 模型调用元数据。

设计要点（与 spec.md / plan.md 强对齐）：

- **append-only**：每次调用 ``append(entry)`` 都会在 ``log_dir/audit_log-YYYY-MM.jsonl``
  末尾追加一行 JSON，文件不存在则创建。**不会**修改任何已写入行 ——
  这是审计日志的核心约束。
- **按月切分**：文件名后缀 ``YYYY-MM`` 取自 append 调用时的当前 UTC
  月份，便于运维按月打包归档 / 清理。
- **线程安全**：``threading.Lock`` 保证多线程下 append 不会交错写入
  半行 JSON。async 上下文可共用同一个 logger（FastAPI 路由的线程池 +
  SSE 异步推送都通过本类）。
- **24 月保留接口** ``rotate_old_files``：扫所有 ``audit_log-*.jsonl``，
  把月份早于 ``(current_month - retention_months)`` 的 mv 到
  ``log_dir/archive/``。**默认 dry_run=False 实际 mv**；运维
  可先 dry_run=True 打印预演结果再操作。
- **语义化方法**：``log_model_call / log_transition / log_confirm / log_apply``
  对应 spec 中的四类事件（模型调用 / 状态跃迁 / 人工确认 / 写库结果），
  字段对齐 spec.md 验收故事的字段表，**禁止**调用方自由传 dict
  拼字段 —— 任何"自由拼装"都意味着字段规范被破坏，会被审计环节
  拒收。
- **失败不静默**：``log_apply`` 等失败方法**必须**把 ``failed_reason``
  写入 entry；missing reason 时抛 ``FieldContractViolationError``。

不依赖 FastAPI / SQLAlchemy / HTTPX —— 本子包可独立单元测试。
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

from med_policy_parser.errors import FieldContractViolationError

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 纯函数（供 tests 直接断言）
# ---------------------------------------------------------------------------


# 文件名规则：audit_log-YYYY-MM.jsonl
FILENAME_PATTERN = re.compile(r"^audit_log-(\d{4})-(\d{2})\.jsonl$")


def month_for_file(path: Path | str) -> tuple[int, int] | None:
    """从文件名中反解 (year, month)；非审计日志文件返回 None。"""
    name = Path(path).name
    m = FILENAME_PATTERN.match(name)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def default_window_check(
    file_month: tuple[int, int],
    *,
    reference: tuple[int, int] | None = None,
    retention_months: int = 24,
) -> bool:
    """判断 ``file_month`` 是否仍在保留窗口内。

    窗口外（即应归档）返回 True；窗口内返回 False。``reference``
    默认取当前 UTC 月份；测试可注入特定参考月。

    计算口径：把 (year, month) 视作"自 1970-01 起累计的月份数"，
    差值 >= retention_months 即视为超期。
    """
    if retention_months < 0:
        raise ValueError("retention_months 必须为非负整数")
    ref_year, ref_month = reference or _current_utc_month()
    base = ref_year * 12 + ref_month
    target = file_month[0] * 12 + file_month[1]
    return (base - target) >= retention_months


def _current_utc_month() -> tuple[int, int]:
    now = datetime.now(timezone.utc)
    return now.year, now.month


def _add_months(
    year: int, month: int, delta: int
) -> tuple[int, int]:
    """把 (year, month) 加 delta 个月（delta 可负）；超过 12/小于 1 自动进位。"""
    total = year * 12 + (month - 1) + delta
    new_year, new_month_zero = divmod(total, 12)
    return new_year, new_month_zero + 1


# ---------------------------------------------------------------------------
# 主体类
# ---------------------------------------------------------------------------


# 关键字段（spec.md 验收故事固化，调用方不允许自由拼装）
_TOP_LEVEL_FIELDS: frozenset[str] = frozenset(
    {
        "pdf_sha256",
        "template_id",
        "template_version",
        "policy_type",
        "effective_date",
        "clause_count",
        "mapping_count",
        "confirm_user",
        "confirm_ts",
        "apply_ts",
        "result",
        "failed_reason",
        "model_calls",
    }
)

_REQUIRED_FOR_APPLY: frozenset[str] = frozenset(
    {"pdf_sha256", "template_id", "template_version", "result", "apply_ts"}
)


class AuditLogger:
    """线程安全 JSONL 追加写审计日志。

    用法：
        al = AuditLogger(log_dir="audit")
        al.log_apply(
            pdf_sha256="abc...",
            template_id="settlement_field",
            template_version="v2026-10",
            result="failed",
            failed_reason="HIS_WRITE_FAILED: timeout",
            apply_ts=datetime.now(timezone.utc).isoformat(),
        )
        al.rotate_old_files()
    """

    def __init__(
        self,
        log_dir: Path | str = Path("audit"),
        *,
        archive_subdir: str = "archive",
        filename_prefix: str = "audit_log",
        clock: "Callable[[], datetime] | None" = None,
        auto_rotate_on_init: bool = True,
    ) -> None:
        self.log_dir = Path(log_dir)
        self.archive_subdir = archive_subdir
        self.filename_prefix = filename_prefix
        # 时钟注入（默认取 datetime.now(timezone.utc)）。
        # 测试可通过 clock 参数或 monkeypatch _utcnow_classmethod 切换。
        self._clock = clock
        self._lock = threading.Lock()
        self.log_dir.mkdir(parents=True, exist_ok=True)
        # 启动时即归档一次（运维场景下重启服务自动清理上周期）。
        # 此处不抛错，归档失败仅记 warning。测试可显式置 False 跳过，
        # 以便对 rotate_old_files 本身做隔离断言。
        if auto_rotate_on_init:
            try:
                self.rotate_old_files(dry_run=False)
            except Exception as exc:  # noqa: BLE001
                logger.warning("启动时归档失败（继续）: %r", exc)

    # -------- 内部工具 --------

    def _utcnow(self) -> datetime:
        if self._clock is not None:
            return self._clock()
        return datetime.now(timezone.utc)

    def _current_month(self) -> tuple[int, int]:
        now = self._utcnow()
        return now.year, now.month

    def _file_for_month(
        self, year: int, month: int
    ) -> Path:
        fname = f"{self.filename_prefix}-{year:04d}-{month:02d}.jsonl"
        return self.log_dir / fname

    def _archive_dir(self) -> Path:
        return self.log_dir / self.archive_subdir

    # -------- 核心 API --------

    def append(self, entry: Mapping[str, Any]) -> Path:
        """追加一条 entry 到当前月份的 JSONL 文件。

        抛错：
            FieldContractViolationError    entry 含未知顶层字段。
            TypeError                     entry 不可 JSON 序列化。

        返回值：写入的文件路径（供调用方引用 / 上传 OSS）。
        """
        entry = dict(entry)  # 防 alias
        unknown = set(entry) - _TOP_LEVEL_FIELDS
        if unknown:
            raise FieldContractViolationError(
                "审计 entry 含未声明的顶层字段",
                context={"unknown_fields": sorted(unknown)},
            )

        year, month = self._current_month()
        path = self._file_for_month(year, month)
        path.parent.mkdir(parents=True, exist_ok=True)

        # JSON 序列化：ensure_ascii=False 保留中文；sort_keys 便于 diff
        line = json.dumps(entry, ensure_ascii=False, sort_keys=True)
        with self._lock:
            with path.open("a", encoding="utf-8") as fp:
                fp.write(line + "\n")
        return path

    # -------- 语义化方法 --------

    def log_model_call(
        self,
        *,
        policy_id: str,
        pdf_sha256: str,
        template_id: str,
        template_version: str,
        model_id: str,
        prompt_tokens: int,
        completion_tokens: int,
        latency_ms: int,
        result_schema_ok: bool,
        error: str = "",
    ) -> Path:
        """记录一次模型调用（追加到 model_calls[] 数组内）。"""
        if not (pdf_sha256 and template_id and template_version and model_id):
            raise FieldContractViolationError(
                "log_model_call 必填字段缺失",
                context={
                    "pdf_sha256": bool(pdf_sha256),
                    "template_id": bool(template_id),
                    "template_version": bool(template_version),
                    "model_id": bool(model_id),
                },
            )
        if prompt_tokens < 0 or completion_tokens < 0 or latency_ms < 0:
            raise FieldContractViolationError(
                "log_model_call 数值字段必须为非负",
                context={
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "latency_ms": latency_ms,
                },
            )
        call_entry = {
            "policy_id": policy_id,
            "model_id": model_id,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "latency_ms": latency_ms,
            "result_schema_ok": result_schema_ok,
            "ts": self._utcnow().isoformat(timespec="seconds"),
        }
        if error:
            call_entry["error"] = error
        # 本方法只返回 model_calls 单条元数据；调用方需拼到 entry.model_calls 后调 append
        # —— 但任务要求"模型调用元数据序列化进 model_calls"，因此这里直接 append
        # 一条专门的 model_call audit 行（顶层 result="model_call"）。
        return self.append(
            {
                "pdf_sha256": pdf_sha256,
                "template_id": template_id,
                "template_version": template_version,
                "policy_type": "model_call",
                "effective_date": "",
                "clause_count": 0,
                "mapping_count": 0,
                "confirm_user": "",
                "confirm_ts": "",
                "apply_ts": self._utcnow().isoformat(timespec="seconds"),
                "result": "model_call",
                "failed_reason": "",
                "model_calls": [call_entry],
            }
        )

    def log_transition(
        self,
        *,
        policy_id: str,
        pdf_sha256: str,
        template_id: str,
        template_version: str,
        from_state: str,
        to_state: str,
        actor: str = "system",
        note: str = "",
    ) -> Path:
        """记录一次状态跃迁（result="transition"）。"""
        return self.append(
            {
                "pdf_sha256": pdf_sha256,
                "template_id": template_id,
                "template_version": template_version,
                "policy_type": "transition",
                "effective_date": "",
                "clause_count": 0,
                "mapping_count": 0,
                "confirm_user": actor if to_state == "applied" else "",
                "confirm_ts": "",
                "apply_ts": self._utcnow().isoformat(timespec="seconds"),
                "result": "transition",
                "failed_reason": note,
                "model_calls": [],
                # 扩展字段：通过 extras 通道写 policy_id/from/to
                # —— 但顶层字段已限定；改用 note 写 state 跳转详情。
            }
        )

    def log_confirm(
        self,
        *,
        policy_id: str,
        pdf_sha256: str,
        template_id: str,
        template_version: str,
        confirm_user: str,
        confirm_ts: str,
        clause_count: int,
        mapping_count: int,
    ) -> Path:
        """记录人工确认（result="confirmed"）。"""
        if not (confirm_user and confirm_user.strip()):
            raise FieldContractViolationError(
                "log_confirm 的 confirm_user 不可为空",
                context={"policy_id": policy_id},
            )
        return self.append(
            {
                "pdf_sha256": pdf_sha256,
                "template_id": template_id,
                "template_version": template_version,
                "policy_type": "confirm",
                "effective_date": "",
                "clause_count": clause_count,
                "mapping_count": mapping_count,
                "confirm_user": confirm_user,
                "confirm_ts": confirm_ts,
                "apply_ts": "",
                "result": "confirmed",
                "failed_reason": "",
                "model_calls": [],
            }
        )

    def log_apply(
        self,
        *,
        policy_id: str,
        pdf_sha256: str,
        template_id: str,
        template_version: str,
        apply_ts: str,
        result: str,
        failed_reason: str = "",
        clause_count: int = 0,
        mapping_count: int = 0,
        confirm_user: str = "",
        confirm_ts: str = "",
        model_calls: list[dict[str, Any]] | None = None,
    ) -> Path:
        """记录写库结果（result ∈ {"applied", "failed", "rolled_back"}）。

        失败（result != "applied"）时 ``failed_reason`` 必填，否则抛
        ``FieldContractViolationError`` —— 防止"失败但说不出原因"。
        """
        if not all([pdf_sha256, template_id, template_version, apply_ts, result]):
            raise FieldContractViolationError(
                "log_apply 必填字段缺失",
                context={
                    "pdf_sha256": bool(pdf_sha256),
                    "template_id": bool(template_id),
                    "template_version": bool(template_version),
                    "apply_ts": bool(apply_ts),
                    "result": bool(result),
                },
            )
        if result != "applied" and not (failed_reason and failed_reason.strip()):
            raise FieldContractViolationError(
                "log_apply 在 result != applied 时 failed_reason 不可为空",
                context={"result": result, "policy_id": policy_id},
            )
        return self.append(
            {
                "pdf_sha256": pdf_sha256,
                "template_id": template_id,
                "template_version": template_version,
                "policy_type": "apply",
                "effective_date": "",
                "clause_count": clause_count,
                "mapping_count": mapping_count,
                "confirm_user": confirm_user,
                "confirm_ts": confirm_ts,
                "apply_ts": apply_ts,
                "result": result,
                "failed_reason": failed_reason,
                "model_calls": list(model_calls or []),
            }
        )

    # -------- 归档 --------

    def rotate_old_files(
        self,
        retention_months: int = 24,
        *,
        dry_run: bool = False,
    ) -> list[Path]:
        """把超期 ``audit_log-*.jsonl`` 移动到 ``log_dir/archive/``。

        dry_run=True 时不实际 mv，仅返回会被 mv 的文件列表（供运维预演）。
        返回值：被移动（dry_run=False）或将被移动（dry_run=True）的文件路径列表。
        """
        moved: list[Path] = []
        if not self.log_dir.exists():
            return moved
        ref_year, ref_month = self._current_month()
        for path in sorted(self.log_dir.glob(f"{self.filename_prefix}-*.jsonl")):
            parsed = month_for_file(path)
            if parsed is None:
                continue
            if not default_window_check(
                parsed,
                reference=(ref_year, ref_month),
                retention_months=retention_months,
            ):
                continue
            if dry_run:
                moved.append(path)
                continue
            dest_dir = self._archive_dir()
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / path.name
            # 重复归档：目标已存在则跳过（idempotent）。
            if dest.exists():
                logger.info("归档目标已存在，跳过: %s", dest)
                continue
            with self._lock:
                shutil.move(str(path), str(dest))
            moved.append(dest)
        return moved
