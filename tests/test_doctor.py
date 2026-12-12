"""cli/doctor 详细健康检查单元测试（task #32）。

覆盖（任务明文要求）：

- a) ``check_template_health`` 在三方 frontmatter ``version`` 一致时返回
  ``is_in_sync=True``，``diffs`` 空。
- b) template 与 dict / grouper 版本号不一致时 ``is_in_sync=False``，
  ``diffs`` 含该条记录（``action`` 字段明确）。
- c) grouper 目录缺失时：
      * 默认行为：``is_in_sync=False`` + diffs 含 ``action=MISSING``，**不静默**。
      * ``raise_on_missing=True`` 时抛 :class:`ConfigMissingError`。
- d) ``write_report`` 输出的 JSON 必能被 :func:`json.loads` 解析，且
  必含 ``current_dict_version`` / ``current_template_version`` /
  ``current_grouper_version`` / ``is_in_sync`` / ``diffs`` 五字段。

附加：

- ``parse_frontmatter`` 容错：缺 ``---`` 包裹、空文件、无 version 字段。
- 端到端 ``python -m med_policy_parser.cli doctor`` 在临时目录上写
  ``template_health.json`` 且可被反序列化。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from med_policy_parser.cli.doctor import (
    check_template_health,
    parse_frontmatter,
    scan_resource_versions,
    write_report,
)
from med_policy_parser.errors import ConfigMissingError


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _write_md(path: Path, version: str | None) -> Path:
    """写一份带 ``---`` frontmatter 的 .md。``version=None`` 不写 version 行。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if version is None:
        path.write_text("---\nkind: template\n---\n# body\n", encoding="utf-8")
    else:
        path.write_text(
            f"---\nversion: {version}\nkind: template\n---\n# body\n",
            encoding="utf-8",
        )
    return path


# ---------------------------------------------------------------------------
# (a) 三方一致 → is_in_sync=True
# ---------------------------------------------------------------------------


def test_check_template_health_in_sync_when_all_match(tmp_path: Path) -> None:
    """三方 frontmatter version 完全一致 → is_in_sync=True, diffs=[]。"""
    _write_md(tmp_path / "templates" / "t1.md", "2026-v1")
    _write_md(tmp_path / "templates" / "t2.md", "2026-v1")
    _write_md(tmp_path / "dictionaries" / "d1.md", "2026-v1")
    _write_md(tmp_path / "dictionaries" / "d2.md", "2026-v1")
    _write_md(tmp_path / "groupers" / "g1.md", "2026-v1")

    health = check_template_health(
        templates_dir=tmp_path / "templates",
        dict_dir=tmp_path / "dictionaries",
        groupers_dir=tmp_path / "groupers",
    )

    assert health["is_in_sync"] is True
    assert health["current_template_version"] == "2026-v1"
    assert health["current_dict_version"] == "2026-v1"
    assert health["current_grouper_version"] == "2026-v1"
    assert health["diffs"] == []
    # 时间戳是合法 ISO 字符串
    assert "T" in health["checked_at"]


# ---------------------------------------------------------------------------
# (b) template 与 dict / grouper 版本不一致 → is_in_sync=False + diffs
# ---------------------------------------------------------------------------


def test_check_template_health_flags_template_dict_mismatch(tmp_path: Path) -> None:
    """template_version=2026-v1 vs dict_version=2026-v2 → is_in_sync=False，
    diffs 应至少含 templates 资源的一行。
    """
    _write_md(tmp_path / "templates" / "t1.md", "2026-v1")
    _write_md(tmp_path / "dictionaries" / "d1.md", "2026-v2")
    _write_md(tmp_path / "groupers" / "g1.md", "2026-v1")

    health = check_template_health(
        templates_dir=tmp_path / "templates",
        dict_dir=tmp_path / "dictionaries",
        groupers_dir=tmp_path / "groupers",
    )

    assert health["is_in_sync"] is False
    assert health["current_template_version"] == "2026-v1"
    assert health["current_dict_version"] == "2026-v2"
    assert health["current_grouper_version"] == "2026-v1"
    # 跨资源版本号不一致 → 必含至少一条 MISMATCH 记录。
    # 多数(templates + groupers) = 2026-v1，落单的 dictionaries = 2026-v2
    # 会以 MISMATCH 形式被点名（declared=2026-v2, expected=2026-v1）。
    mismatches = [d for d in health["diffs"] if d.get("action") == "MISMATCH"]
    assert mismatches, "templates 与 dict 版本不一致时 diffs 必含至少一条 MISMATCH"
    # 必含一条针对 dictionaries 资源的 MISMATCH
    dict_mismatches = [d for d in mismatches if d["resource"] == "dictionaries"]
    assert dict_mismatches, "dictionaries 资源应作为离群方被点名"
    for d in dict_mismatches:
        assert d["declared"] == "2026-v2"
        assert d["expected"] == "2026-v1"


def test_check_template_health_flags_divergent_within_one_resource(tmp_path: Path) -> None:
    """同一目录内多版本（templates 内 2 个文件版本不同）→ is_in_sync=False，
    diffs 含 action=DIVERGENT。
    """
    _write_md(tmp_path / "templates" / "t1.md", "2026-v1")
    _write_md(tmp_path / "templates" / "t2.md", "2026-v2")
    _write_md(tmp_path / "dictionaries" / "d1.md", "2026-v1")
    _write_md(tmp_path / "groupers" / "g1.md", "2026-v1")

    health = check_template_health(
        templates_dir=tmp_path / "templates",
        dict_dir=tmp_path / "dictionaries",
        groupers_dir=tmp_path / "groupers",
    )

    assert health["is_in_sync"] is False
    divergent = [d for d in health["diffs"] if d.get("action") == "DIVERGENT"]
    assert divergent, "templates 内 2 个版本号 → diffs 应至少含一条 DIVERGENT"
    for d in divergent:
        assert d["resource"] == "templates"


# ---------------------------------------------------------------------------
# (c) grouper 缺失：默认非静默 + raise_on_missing=True 抛 ConfigMissingError
# ---------------------------------------------------------------------------


def test_check_template_health_grouper_missing_is_not_silent(tmp_path: Path) -> None:
    """grouper 目录缺失时默认行为：is_in_sync=False + diffs 含 MISSING。"""
    _write_md(tmp_path / "templates" / "t1.md", "2026-v1")
    _write_md(tmp_path / "dictionaries" / "d1.md", "2026-v1")
    # 不创建 groupers 目录

    health = check_template_health(
        templates_dir=tmp_path / "templates",
        dict_dir=tmp_path / "dictionaries",
        groupers_dir=tmp_path / "groupers",  # 不存在
    )

    # 非静默：函数不会因为 grouper 缺失而吞掉问题
    assert health["is_in_sync"] is False
    assert health["current_grouper_version"] is None
    missings = [d for d in health["diffs"] if d.get("action") == "MISSING"]
    assert any(d["resource"] == "groupers" for d in missings), (
        "grouper 缺失时 diffs 必含 resource=groupers 的 MISSING 记录，"
        "避免线上无人值守时被静默忽略"
    )


def test_check_template_health_grouper_missing_raises_config_missing(tmp_path: Path) -> None:
    """``raise_on_missing=True`` 时 grouper 缺失 → 抛 ConfigMissingError。"""
    _write_md(tmp_path / "templates" / "t1.md", "2026-v1")
    _write_md(tmp_path / "dictionaries" / "d1.md", "2026-v1")

    with pytest.raises(ConfigMissingError) as excinfo:
        check_template_health(
            templates_dir=tmp_path / "templates",
            dict_dir=tmp_path / "dictionaries",
            groupers_dir=tmp_path / "groupers",
            raise_on_missing=True,
        )
    err = excinfo.value
    assert err.code == "CONFIG_MISSING"
    # context 是 {groupers_dir: <绝对路径>, templates_version, dict_version}
    assert "groupers_dir" in err.context
    assert "templates_version" in err.context
    assert "dict_version" in err.context
    assert err.context["templates_version"] == "2026-v1"
    assert err.context["dict_version"] == "2026-v1"


def test_check_template_health_grouper_empty_dir_also_raises(tmp_path: Path) -> None:
    """grouper 目录存在但无可解析 frontmatter → raise_on_missing=True 抛错。"""
    (tmp_path / "groupers").mkdir()
    _write_md(tmp_path / "templates" / "t1.md", "2026-v1")
    _write_md(tmp_path / "dictionaries" / "d1.md", "2026-v1")

    with pytest.raises(ConfigMissingError):
        check_template_health(
            templates_dir=tmp_path / "templates",
            dict_dir=tmp_path / "dictionaries",
            groupers_dir=tmp_path / "groupers",
            raise_on_missing=True,
        )


# ---------------------------------------------------------------------------
# (d) write_report 输出 JSON 可被 json.loads 解析且字段齐
# ---------------------------------------------------------------------------


def test_write_report_json_loads_and_has_required_fields(tmp_path: Path) -> None:
    """write_report 落盘 JSON 可被 json.loads 解析且必含五字段。"""
    _write_md(tmp_path / "templates" / "t1.md", "2026-v1")
    _write_md(tmp_path / "dictionaries" / "d1.md", "2026-v1")
    _write_md(tmp_path / "groupers" / "g1.md", "2026-v1")

    health = check_template_health(
        templates_dir=tmp_path / "templates",
        dict_dir=tmp_path / "dictionaries",
        groupers_dir=tmp_path / "groupers",
    )
    out_path = tmp_path / "reports" / "template_health.json"
    written = write_report(health, out_path)
    assert written == out_path
    assert out_path.exists()

    # 必含五字段
    text = out_path.read_text(encoding="utf-8")
    payload = json.loads(text)  # 若 JSON 非法此处抛 json.JSONDecodeError
    for key in (
        "current_dict_version",
        "current_template_version",
        "current_grouper_version",
        "is_in_sync",
        "diffs",
    ):
        assert key in payload
    assert payload["is_in_sync"] is True
    assert payload["diffs"] == []


# ---------------------------------------------------------------------------
# 端到端：python -m med_policy_parser.cli doctor
# ---------------------------------------------------------------------------


def test_cli_doctor_writes_template_health_json_endtoend(tmp_path: Path) -> None:
    """``python -m med_policy_parser.cli doctor`` 在临时目录上写
    template_health.json，可被 json.loads 解析。
    """
    # 构造最小三方资源
    _write_md(tmp_path / "templates" / "t1.md", "2026-v1")
    _write_md(tmp_path / "dictionaries" / "d1.md", "2026-v1")
    _write_md(tmp_path / "groupers" / "g1.md", "2026-v1")

    reports_dir = tmp_path / "reports"

    # 跑 CLI 子进程（避免污染当前进程状态；也让 argv 流真实）
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "med_policy_parser.cli",
            "doctor",
            "--project-root",
            str(tmp_path),
            "--dict-dir",
            str(tmp_path / "dictionaries"),
            "--groupers-dir",
            str(tmp_path / "groupers"),
            "--reports-dir",
            str(reports_dir),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, f"doctor 退出码 {result.returncode}，stderr: {result.stderr}"
    out = reports_dir / "template_health.json"
    assert out.exists(), "doctor 退出 0 但未生成 template_health.json"
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["is_in_sync"] is True
    assert payload["current_template_version"] == "2026-v1"


# ---------------------------------------------------------------------------
# parse_frontmatter 容错
# ---------------------------------------------------------------------------


def test_parse_frontmatter_returns_empty_on_non_md(tmp_path: Path) -> None:
    """缺 ``---`` 包裹、缺字段、空文件均返回 ``{}``，不抛异常。"""
    plain = tmp_path / "plain.md"
    plain.write_text("# no frontmatter\n", encoding="utf-8")
    assert parse_frontmatter(plain) == {}

    empty = tmp_path / "empty.md"
    empty.write_text("", encoding="utf-8")
    assert parse_frontmatter(empty) == {}


def test_scan_resource_versions_returns_empty_when_root_missing(tmp_path: Path) -> None:
    """目录不存在时返回 ``(None, [])``，不抛异常。"""
    declared, scanned = scan_resource_versions(tmp_path / "no_such_dir")
    assert declared is None
    assert scanned == []
