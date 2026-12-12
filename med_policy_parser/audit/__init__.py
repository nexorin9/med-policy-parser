"""审计追加写、归档与按需导出（audit）。

公开入口：
    AuditLogger          线程安全 JSONL 追加写，按月分文件 audit_log-YYYY-MM.jsonl
    export_entries       按 pdf_sha256 + 时间窗口筛选导出 CSV / JSONL
    default_window_check 24 月保留窗口判断（pure function）
    month_for_file       从文件名反解 YYYY-MM（pure function）

详见 audit_log.py / exporter.py。SSE 钩子 / 状态机 on_progress /
HIS 写库失败处理均会调用本子包把字段落盘，禁止静默通过。
"""

from med_policy_parser.audit.audit_log import (
    AuditLogger,
    default_window_check,
    month_for_file,
)
from med_policy_parser.audit.exporter import export_entries

__all__ = [
    "AuditLogger",
    "default_window_check",
    "export_entries",
    "month_for_file",
]
