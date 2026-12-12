"""PDF × 模板 × 版本 幂等键与本地缓存。

设计要点
--------

- **幂等键 = SHA-256(pdf_bytes ‖ 0x00 ‖ template_id ‖ 0x00 ‖ template_version)**
  - 拼接用 ``\\x00`` 分隔，避免 ``"ab" + "c"`` 与 ``"a" + "bc"`` 撞键。
  - 与 docling ``create_pipeline_options_hash`` 思路一致——以稳定序列化结果作
    哈希输入；本项目不存 PipelineOptions dict，直接对三段原始入参做哈希。
- **缓存表** ``extractions(key TEXT PRIMARY KEY, result_json TEXT,
  created_at TEXT, hit_count INTEGER DEFAULT 0)``
  - ``result_json`` 存 ``json.dumps(..., ensure_ascii=False, default=str)`` 的产物；
    load 端 ``json.loads`` 反序列化。
  - ``hit_count`` 命中一次 +1，用于审计/排查（同一键被读了多少次）。
- **线程安全**
  - 模块级 ``threading.Lock`` 串行化「读 → 算 → 写」整段；并发同 key 不会
    出现「两个线程都判未命中、各自 compute 一次」的竞态。
  - SQLite 连接 ``check_same_thread=False``，但所有访问都在同一把锁内。
- **可注入 db_path**
  - 默认 ``.cache/extractions.sqlite``（项目根），便于生产长跑时落盘。
  - 测试场景走 ``tmp_path``，避免污染生产缓存。
- **纯本地**：不调 LLM、不连 HIS；compute_fn 由调用方注入。

参考：``github_ref/docling/docling/utils/pipeline_cache.py`` 中
``create_pipeline_options_hash`` 的「稳定序列化 + hashlib」骨架；本项目把
PipelineOptions 替换为「PDF 字节 + 模板标识 + 模板版本」三元组。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Tuple

# ---------------------------------------------------------------------------
# 路径与锁
# ---------------------------------------------------------------------------

DEFAULT_CACHE_DB = Path(".cache/extractions.sqlite")
_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# 哈希
# ---------------------------------------------------------------------------


def compute_idempotency_key(
    pdf_bytes: bytes,
    template_id: str,
    template_version: str,
) -> str:
    """计算 (PDF 字节 × 模板 × 版本) 的 SHA-256 十六进制键。

    拼接用 ``\\x00`` 分隔：避免 ``(b"ab", "c", "v1")`` 与 ``(b"a", "bc", "v1")``
    这种边界碰撞。
    """
    if not isinstance(pdf_bytes, (bytes, bytearray, memoryview)):
        raise TypeError("pdf_bytes must be bytes-like, got %r" % type(pdf_bytes).__name__)
    if not isinstance(template_id, str) or not template_id:
        raise ValueError("template_id must be a non-empty string")
    if not isinstance(template_version, str) or not template_version:
        raise ValueError("template_version must be a non-empty string")

    h = hashlib.sha256()
    h.update(bytes(pdf_bytes))
    h.update(b"\x00")
    h.update(template_id.encode("utf-8"))
    h.update(b"\x00")
    h.update(template_version.encode("utf-8"))
    return h.hexdigest()


# ---------------------------------------------------------------------------
# SQLite schema
# ---------------------------------------------------------------------------


_SCHEMA = """
CREATE TABLE IF NOT EXISTS extractions (
    key         TEXT PRIMARY KEY,
    result_json TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    hit_count   INTEGER NOT NULL DEFAULT 0
)
"""


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(_SCHEMA)
    conn.commit()


def _open_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    _ensure_schema(conn)
    return conn


# ---------------------------------------------------------------------------
# load_or_compute
# ---------------------------------------------------------------------------


def load_or_compute(
    key: str,
    compute_fn: Callable[[], Any],
    *,
    db_path: Path | None = None,
) -> Tuple[Any, bool]:
    """读缓存；命中返回 ``(result, True)``，未命中调 ``compute_fn()`` 写库后
    返回 ``(result, False)``。

    Parameters
    ----------
    key : str
        由 :func:`compute_idempotency_key` 生成的 SHA-256 十六进制串。
    compute_fn : Callable[[], Any]
        仅在缓存未命中时调用；返回值必须可被 ``json.dumps`` 序列化。
    db_path : Path | None
        SQLite 文件路径，默认 :data:`DEFAULT_CACHE_DB`（项目根 ``.cache/``）。
        测试场景建议传 ``tmp_path``，避免污染生产缓存。

    Returns
    -------
    (result, hit) : Tuple[Any, bool]
        ``hit=True`` 表示本次走的是缓存（``compute_fn`` 未被调用），
        ``hit=False`` 表示 ``compute_fn`` 被调用了一次并写入缓存。
    """
    if not isinstance(key, str) or not key:
        raise ValueError("key must be a non-empty string")
    if not callable(compute_fn):
        raise TypeError("compute_fn must be callable")

    path = Path(db_path) if db_path is not None else DEFAULT_CACHE_DB

    with _LOCK:
        conn = _open_db(path)
        try:
            row = conn.execute(
                "SELECT result_json, hit_count FROM extractions WHERE key = ?",
                (key,),
            ).fetchone()
            if row is not None:
                result_json, hit_count = row
                conn.execute(
                    "UPDATE extractions SET hit_count = ? WHERE key = ?",
                    (int(hit_count) + 1, key),
                )
                conn.commit()
                return json.loads(result_json), True

            result = compute_fn()
            payload = json.dumps(result, ensure_ascii=False, default=str)
            conn.execute(
                "INSERT INTO extractions (key, result_json, created_at, hit_count) "
                "VALUES (?, ?, ?, 0)",
                (
                    key,
                    payload,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            conn.commit()
            return result, False
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 测试辅助（公开，方便白盒测试与运维）
# ---------------------------------------------------------------------------


def reset_cache(db_path: Path | None = None) -> None:
    """清空缓存表。默认清生产库；测试请显式传 ``db_path=tmp_path``。"""
    path = Path(db_path) if db_path is not None else DEFAULT_CACHE_DB
    with _LOCK:
        conn = _open_db(path)
        try:
            conn.execute("DELETE FROM extractions")
            conn.commit()
        finally:
            conn.close()


def get_hit_count(key: str, db_path: Path | None = None) -> int:
    """查询某 key 当前 ``hit_count``；未命中返回 ``0``。"""
    path = Path(db_path) if db_path is not None else DEFAULT_CACHE_DB
    with _LOCK:
        conn = _open_db(path)
        try:
            row = conn.execute(
                "SELECT hit_count FROM extractions WHERE key = ?", (key,),
            ).fetchone()
            return int(row[0]) if row is not None else 0
        finally:
            conn.close()
