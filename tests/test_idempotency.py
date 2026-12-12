"""``pipeline.idempotency`` 单元测试。

覆盖 5 个场景：

  a) 同 (PDF, template_id, template_version) 重传 10 次 → compute_fn 只调 1 次
  b) 同 PDF、不同 template_id → 视为不同键，两次都重算
  c) 同 PDF + 同 template_id、不同 template_version → 视为不同键
  d) 缓存命中后 hit_count 自增（每次 +1）
  e) 10 个线程并发同 key → compute_fn 只算 1 次（无重复写库）

所有测试走 ``tmp_path`` 缓存库，不污染生产 ``.cache/extractions.sqlite``。
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from med_policy_parser.pipeline.idempotency import (
    compute_idempotency_key,
    get_hit_count,
    load_or_compute,
    reset_cache,
)


# ---------------------------------------------------------------------------
# 共享样例（脱敏占位 PDF 字节，<EXAMPLE_PDF> 风格）
# ---------------------------------------------------------------------------


SAMPLE_PDF_A = b"%PDF-1.4\n%EXAMPLE_PDF_A: settlement field sample\n%%EOF\n"
SAMPLE_PDF_B = b"%PDF-1.4\n%EXAMPLE_PDF_B: catalog adjustment sample\n%%EOF\n"

TEMPLATE_SETTLEMENT = ("settlement_field", "v1")
TEMPLATE_CATALOG = ("catalog_adjustment", "v1")
TEMPLATE_VIOLATION = ("violation_negative", "v1")
TEMPLATE_SETTLEMENT_V2 = ("settlement_field", "v2")


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def cache_db(tmp_path: Path) -> Path:
    """每个测试独占一个 SQLite 缓存库（tmp_path 下）。"""
    db = tmp_path / "extractions.sqlite"
    reset_cache(db)
    return db


# ---------------------------------------------------------------------------
# a) 同 PDF × 模板 × 版本 重传 10 次 → compute_fn 只算 1 次
# ---------------------------------------------------------------------------


def test_load_or_compute_same_key_only_computes_once(cache_db: Path) -> None:
    """10 次同键调用 → counter == 1；返回结果一致。"""
    counter = {"n": 0}

    def compute_fn() -> dict:
        counter["n"] += 1
        return {"extracted_clauses": 3, "policy_no": "<EXAMPLE_POLICY>"}

    key = compute_idempotency_key(SAMPLE_PDF_A, *TEMPLATE_SETTLEMENT)
    results = []
    for _ in range(10):
        result, hit = load_or_compute(key, compute_fn, db_path=cache_db)
        results.append((result, hit))

    assert counter["n"] == 1, "compute_fn 应只被调用 1 次，实际 %d 次" % counter["n"]
    # 第一次命中标志 = False；后 9 次 = True
    assert results[0][1] is False
    assert all(r[1] is True for r in results[1:])
    # 每次返回值都一致
    assert all(r[0] == results[0][0] for r in results)


# ---------------------------------------------------------------------------
# b) 不同 template_id → 不同键
# ---------------------------------------------------------------------------


def test_different_template_id_different_key(cache_db: Path) -> None:
    """同 PDF，但 template_id 不同时 → 两条独立缓存记录。"""
    counter = {"n": 0}

    def compute_fn() -> dict:
        counter["n"] += 1
        return {"template": "<EXAMPLE>", "n": counter["n"]}

    key_set = compute_idempotency_key(SAMPLE_PDF_A, *TEMPLATE_SETTLEMENT)
    key_cat = compute_idempotency_key(SAMPLE_PDF_A, *TEMPLATE_CATALOG)
    key_vio = compute_idempotency_key(SAMPLE_PDF_A, *TEMPLATE_VIOLATION)

    # 三个键必须两两不等
    assert key_set != key_cat
    assert key_set != key_vio
    assert key_cat != key_vio
    # 三个键都应是 64 字符 SHA-256 hex
    assert len(key_set) == 64 and all(c in "0123456789abcdef" for c in key_set)

    # 各算一次 → 全部 hit=False
    _, hit_set = load_or_compute(key_set, compute_fn, db_path=cache_db)
    _, hit_cat = load_or_compute(key_cat, compute_fn, db_path=cache_db)
    _, hit_vio = load_or_compute(key_vio, compute_fn, db_path=cache_db)
    assert hit_set is False and hit_cat is False and hit_vio is False
    assert counter["n"] == 3

    # 再算一次任何一个 → 命中、compute_fn 不再涨
    _, hit_set_again = load_or_compute(key_set, compute_fn, db_path=cache_db)
    assert hit_set_again is True
    assert counter["n"] == 3


# ---------------------------------------------------------------------------
# c) 不同 template_version → 不同键
# ---------------------------------------------------------------------------


def test_different_template_version_different_key(cache_db: Path) -> None:
    """同 PDF + 同 template_id，但 template_version 不同时 → 视为不同键。"""
    counter = {"n": 0}

    def compute_fn() -> dict:
        counter["n"] += 1
        return {"v": counter["n"]}

    key_v1 = compute_idempotency_key(SAMPLE_PDF_A, *TEMPLATE_SETTLEMENT)
    key_v2 = compute_idempotency_key(SAMPLE_PDF_A, *TEMPLATE_SETTLEMENT_V2)
    assert key_v1 != key_v2, "同 PDF + 同 template_id 但不同 version 必须撞出不同键"

    _, hit_v1 = load_or_compute(key_v1, compute_fn, db_path=cache_db)
    _, hit_v2 = load_or_compute(key_v2, compute_fn, db_path=cache_db)
    assert hit_v1 is False and hit_v2 is False
    assert counter["n"] == 2


# ---------------------------------------------------------------------------
# d) 缓存命中后 hit_count 自增
# ---------------------------------------------------------------------------


def test_hit_count_increments_on_cache_hit(cache_db: Path) -> None:
    """首次未命中后，5 次命中 → hit_count == 5。"""
    compute_calls = {"n": 0}

    def compute_fn() -> dict:
        compute_calls["n"] += 1
        return {"clauses": 7}

    key = compute_idempotency_key(SAMPLE_PDF_A, *TEMPLATE_SETTLEMENT)
    assert get_hit_count(key, db_path=cache_db) == 0

    _, hit_first = load_or_compute(key, compute_fn, db_path=cache_db)
    assert hit_first is False
    assert get_hit_count(key, db_path=cache_db) == 0  # 写入时 hit_count = 0
    assert compute_calls["n"] == 1

    for expected in (1, 2, 3, 4, 5):
        _, hit = load_or_compute(key, compute_fn, db_path=cache_db)
        assert hit is True
        assert get_hit_count(key, db_path=cache_db) == expected
        assert compute_calls["n"] == 1, "命中路径不应再调 compute_fn"


# ---------------------------------------------------------------------------
# e) 10 线程并发同 key → compute_fn 只算 1 次
# ---------------------------------------------------------------------------


def test_concurrent_threads_same_key_only_compute_once(cache_db: Path) -> None:
    """10 个线程同时调 load_or_compute 同 key → compute_fn 只算 1 次（无重复写）。"""
    compute_calls = {"n": 0}
    call_lock = threading.Lock()

    def compute_fn() -> dict:
        # 在锁内递增，确保不会出现「两个线程都进入 compute_fn 主体」
        with call_lock:
            compute_calls["n"] += 1
        return {"clauses": 1, "n": compute_calls["n"]}

    key = compute_idempotency_key(SAMPLE_PDF_A, *TEMPLATE_SETTLEMENT)

    results: list[tuple[dict, bool]] = []
    results_lock = threading.Lock()
    barrier = threading.Barrier(10)

    def worker() -> None:
        barrier.wait()  # 10 个线程同时起跑
        result, hit = load_or_compute(key, compute_fn, db_path=cache_db)
        with results_lock:
            results.append((result, hit))

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive(), "线程超时未结束"

    assert compute_calls["n"] == 1, (
        "并发同 key 不应重复算，实际 compute_fn 被调 %d 次" % compute_calls["n"]
    )
    # 10 个结果中，恰好 1 个 hit=False（写库那一次），其余 9 个 hit=True
    hit_flags = [hit for _, hit in results]
    assert hit_flags.count(False) == 1
    assert hit_flags.count(True) == 9
    # 所有结果的值必须一致
    first_value = results[0][0]
    assert all(r[0] == first_value for r in results)
    # 最终 hit_count == 9
    assert get_hit_count(key, db_path=cache_db) == 9


# ---------------------------------------------------------------------------
# 边界：入参校验
# ---------------------------------------------------------------------------


def test_compute_idempotency_key_rejects_bad_inputs() -> None:
    """入参类型/空值校验。"""
    with pytest.raises(TypeError):
        compute_idempotency_key("not bytes", "settlement_field", "v1")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        compute_idempotency_key(b"x", "", "v1")
    with pytest.raises(ValueError):
        compute_idempotency_key(b"x", "settlement_field", "")


def test_load_or_compute_rejects_bad_inputs(cache_db: Path) -> None:
    """key 空 / compute_fn 非 callable。"""
    with pytest.raises(ValueError):
        load_or_compute("", lambda: {}, db_path=cache_db)
    with pytest.raises(TypeError):
        load_or_compute("abc", "not-callable", db_path=cache_db)  # type: ignore[arg-type]
