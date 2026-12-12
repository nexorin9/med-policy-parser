"""CLI 4 子命令实现（healthcheck / replay / doctor / export）。

设计要点：

- **仅运维通道**：不向医保办经办暴露；经办走浏览器一屏（web/static）。
- **不依赖正在运行的服务**（除 healthcheck）：replay / doctor / export
  均读本地文件，无需 HIS / ModelGateway 凭据。
- **失败可读**：所有子命令退出码明确（0 成功 / 1 健康失败 / 2 参数错），
  错误信息走 stderr，stdout 仅放结果；便于 CI / shell 管道判定。
- **doctor 容错**：
    templates/、domain/dictionaries/、domain/groupers/ 三处可能为空或缺失。
    缺失时 ``is_in_sync=False`` 并在 diffs 里说明「目录不存在」，**不抛异常**。
    这样 CI 在仓库尚未挂字典资产时也能跑出可读报告。
- **replay 重放安全**：
    - 默认拒绝在状态 ``applied`` 后再次重放（避免重复入账）。
    - 仅重放审计 + 落库草稿，**不**再触真实 HIS 写库（防线上事故）。
    - ``--apply-dry-run`` 时走 ``route_and_extract`` + ``tri_link`` 重新生成
      sql-preview 字符串到 stdout，便于排查。
- **export 与 web /export 对齐**：直接复用 ``med_policy_parser.audit.exporter``，
  保持 CSV / JSONL 出口口径一致。
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from med_policy_parser.cli.doctor import (
    check_template_health,
    write_report as _write_doctor_report,
)


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

# 默认服务地址（与 web 路由同源；信息科起本地服务时一般用 127.0.0.1:8765）。
DEFAULT_HEALTHCHECK_URL = "http://127.0.0.1:8765/api/health"

# 默认报告输出目录（项目根下；首次创建）
DEFAULT_REPORTS_DIR = "reports"

# 退出码（独立常量以便测试与 CI 复用）
EXIT_OK = 0
EXIT_HEALTH_FAIL = 1
EXIT_ARG_ERROR = 2


# ---------------------------------------------------------------------------
# 子命令入口
# ---------------------------------------------------------------------------


def cmd_healthcheck(args: argparse.Namespace) -> int:
    """GET ``/api/health`` 验证服务在线。返回 0/1，不抛异常。

    显式 timeout，避免信息科在目标服务宕机时挂死脚本（默认 3s）。
    """
    url = args.url or DEFAULT_HEALTHCHECK_URL
    timeout = float(args.timeout)
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            print(f"OK  {url}  status={resp.status}")
            print(body)
            return EXIT_OK
    except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as exc:
        print(f"FAIL  {url}  error={exc!r}", file=sys.stderr)
        return EXIT_HEALTH_FAIL


def _scan_audit_log(audit_dir: Path, pdf_sha256: str) -> list[dict[str, Any]]:
    """扫 ``audit_dir`` 下 ``audit_log-*.jsonl`` 取所有匹配 ``pdf_sha256`` 的记录。"""
    if not audit_dir.exists():
        return []
    out: list[dict[str, Any]] = []
    for path in sorted(audit_dir.glob("audit_log-*.jsonl")):
        try:
            with path.open("r", encoding="utf-8") as fp:
                for line in fp:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(rec, dict) and rec.get("pdf_sha256") == pdf_sha256:
                        out.append(rec)
        except OSError:
            continue
    return out


def _latest_status(records: list[dict[str, Any]]) -> str:
    """从审计记录推最新状态（apply_ts > confirm_ts > 上传事件）。"""
    if not records:
        return "unknown"
    has_apply = any(r.get("apply_ts") for r in records)
    if has_apply:
        return "applied"
    has_confirm = any(r.get("confirm_ts") for r in records)
    if has_confirm:
        return "awaiting_confirm"
    return "uploaded_or_layouted"


def cmd_replay(args: argparse.Namespace) -> int:
    """按 audit_log 重放某 pdf_sha256 的流水线，仅生成 sql-preview 草稿。

    不触真实 HIS 写库（避免线上重入）。输出 JSON 行到 stdout：
        ``{"pdf_sha256":..., "audit_records":N, "latest_status":..., "skipped":...}``
    """
    pdf_sha256 = args.pdf_sha256
    audit_dir = Path(args.audit_dir)
    if not pdf_sha256 or len(pdf_sha256) != 64:
        print(
            f"FAIL  pdf_sha256 非法：{pdf_sha256!r}（需 64 位 hex）",
            file=sys.stderr,
        )
        return EXIT_ARG_ERROR

    records = _scan_audit_log(audit_dir, pdf_sha256)
    latest = _latest_status(records)
    skipped = False
    note = ""

    if latest == "applied":
        skipped = True
        note = "已有 apply_ts 记录，不再触发重放（避免重入）"

    # 如果指定了 --pdf 路径，重新跑 layout_pdf + template_router
    sql_preview = ""
    if args.pdf:
        try:
            pdf_bytes = Path(args.pdf).read_bytes()
        except OSError as exc:
            print(f"FAIL  读 PDF 失败：{exc}", file=sys.stderr)
            return EXIT_ARG_ERROR
        try:
            from med_policy_parser.pipeline.pdf_layout import layout_pdf
            from med_policy_parser.pipeline.template_router import (
                route_and_extract,
                list_supported_templates,
            )
            from med_policy_parser.mapping.tri_link import build_tri_link

            page_layout = layout_pdf(pdf_bytes)
            template_id = args.template_id
            if template_id not in list_supported_templates():
                template_id = "catalog_adjustment"  # 默认兜底
            result = route_and_extract(pdf_bytes, template_id)
            tri_links = build_tri_link(
                result.get("clauses", []),
                pdf_sha256=page_layout.get("pdf_sha256", pdf_sha256),
            )
            if tri_links:
                from med_policy_parser.mapping.sql_preview import (
                    render_sql_preview,
                )

                sql_preview = render_sql_preview(
                    tri_links,
                    pdf_sha256=page_layout.get("pdf_sha256", pdf_sha256),
                    template_version="2025-v1",
                )
        except Exception as exc:  # noqa: BLE001 — 兜底给运维可读输出
            note = f"重新生成 sql-preview 失败：{type(exc).__name__}: {exc}"

    payload = {
        "pdf_sha256": pdf_sha256,
        "audit_records": len(records),
        "latest_status": latest,
        "skipped": skipped,
        "note": note,
        "sql_preview_lines": sql_preview.count("\n") + (1 if sql_preview else 0),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return EXIT_OK


def _parse_frontmatter(path: Path) -> dict[str, str]:  # pragma: no cover — 转发到 cli.doctor
    """向后兼容的薄包装：``cli.doctor.parse_frontmatter`` 才是真源。"""
    from med_policy_parser.cli.doctor import parse_frontmatter

    return parse_frontmatter(path)


def _scan_resource_versions(  # pragma: no cover — 转发到 cli.doctor
    root: Path,
    fm_key: str = "version",
) -> tuple[str | None, list[dict[str, str]]]:
    """向后兼容的薄包装：``cli.doctor.scan_resource_versions`` 才是真源。"""
    from med_policy_parser.cli.doctor import scan_resource_versions

    return scan_resource_versions(root, fm_key=fm_key)


def cmd_doctor(args: argparse.Namespace) -> int:
    """三方版本对齐报告。

    扫 templates/、domain/dictionaries/、domain/groupers/ 三处资源的
    frontmatter ``version`` 字段，输出 ``reports/template_health.json``。

    业务逻辑由 ``cli.doctor.check_template_health`` 承担（真源）；
    本函数只做 argv 解析 + 路径拼装 + 落盘，**不抛异常**。
    """
    project_root = Path(args.project_root).resolve()
    templates_dir = project_root / "templates"
    dict_dir = args.dict_dir or str(project_root.parent / "domain" / "dictionaries")
    groupers_dir = args.groupers_dir or str(project_root.parent / "domain" / "groupers")

    health = check_template_health(
        templates_dir=templates_dir,
        dict_dir=dict_dir,
        groupers_dir=groupers_dir,
    )
    out_dir = Path(args.reports_dir)
    out_path = _write_doctor_report(health, out_dir / "template_health.json")
    print(out_path)
    return EXIT_OK


def cmd_export(args: argparse.Namespace) -> int:
    """审计导出 CLI：复用 ``audit.exporter.export_entries`` 写文件。

    与 ``GET /api/policies/{pdf_sha256}/export`` 同口径，避免运维记两份说明。
    """
    from datetime import datetime as _dt

    from med_policy_parser.audit.exporter import export_entries

    log_dir = Path(args.log_dir)
    since = _dt.fromisoformat(args.since) if args.since else None
    until = _dt.fromisoformat(args.until) if args.until else None
    fmt = args.format

    try:
        content = export_entries(
            log_dir=log_dir,
            pdf_sha256=args.pdf_sha256,
            since=since,
            until=until,
            fmt=fmt,
        )
    except ValueError as exc:
        print(f"FAIL  参数错误：{exc}", file=sys.stderr)
        return EXIT_ARG_ERROR

    out_path = Path(args.output)
    if out_path.parent and not out_path.parent.exists():
        out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(content, encoding="utf-8")
    print(out_path)
    return EXIT_OK


# ---------------------------------------------------------------------------
# argparse 主入口
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="med_policy_parser.cli",
        description="med-policy-parser 运维 CLI（仅供信息科 / 医保办主管）",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    # healthcheck
    p_hc = sub.add_parser("healthcheck", help="验证 Web 服务在线")
    p_hc.add_argument(
        "--url",
        default=DEFAULT_HEALTHCHECK_URL,
        help="health 端点 URL（默认 http://127.0.0.1:8765/api/health）",
    )
    p_hc.add_argument(
        "--timeout",
        type=float,
        default=3.0,
        help="请求超时秒数（默认 3）",
    )
    p_hc.set_defaults(func=cmd_healthcheck)

    # replay
    p_rp = sub.add_parser("replay", help="按 audit_log 重放某 pdf_sha256 流水线")
    p_rp.add_argument("pdf_sha256", help="64 位 hex PDF 指纹")
    p_rp.add_argument(
        "--audit-dir",
        default="audit",
        help="审计日志目录（默认 ./audit）",
    )
    p_rp.add_argument(
        "--pdf",
        default=None,
        help="可选：重新跑 layout → extract → sql_preview 的 PDF 路径",
    )
    p_rp.add_argument(
        "--template-id",
        default="catalog_adjustment",
        help="配合 --pdf 使用的模板 id（默认 catalog_adjustment）",
    )
    p_rp.set_defaults(func=cmd_replay)

    # doctor
    p_dr = sub.add_parser("doctor", help="三方版本对齐健康检查")
    p_dr.add_argument(
        "--project-root",
        default=".",
        help="项目根目录（默认当前目录）",
    )
    p_dr.add_argument(
        "--dict-dir",
        default=None,
        help="domain/dictionaries 路径（默认 ../domain/dictionaries）",
    )
    p_dr.add_argument(
        "--groupers-dir",
        default=None,
        help="domain/groupers 路径（默认 ../domain/groupers）",
    )
    p_dr.add_argument(
        "--reports-dir",
        default=DEFAULT_REPORTS_DIR,
        help="报告输出目录（默认 ./reports）",
    )
    p_dr.set_defaults(func=cmd_doctor)

    # export
    p_ex = sub.add_parser("export", help="按 pdf_sha256 + 时间窗口导出审计")
    p_ex.add_argument(
        "--log-dir",
        default="audit",
        help="审计日志目录（默认 ./audit）",
    )
    p_ex.add_argument("--pdf-sha256", default=None, help="可选：精确匹配的 pdf_sha256")
    p_ex.add_argument("--since", default=None, help="ISO 时间窗口下界（含）")
    p_ex.add_argument("--until", default=None, help="ISO 时间窗口上界（含）")
    p_ex.add_argument(
        "--format",
        choices=("csv", "jsonl"),
        default="csv",
        help="导出格式（默认 csv）",
    )
    p_ex.add_argument(
        "--output",
        required=True,
        help="输出文件路径",
    )
    p_ex.set_defaults(func=cmd_export)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 主入口：解析 argv → 调子命令 → 返回退出码。"""
    parser = _build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover — 模块入口
    raise SystemExit(main())
