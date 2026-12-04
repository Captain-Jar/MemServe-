"""V2 验证：10000×512 float32 向量 top-20 检索耗时（02 §1.2，容器内实测）。

方法：
1. 注入：Store + MemoryRepo 写 10000 条记忆（单事务/条，真实写入路径），
   VectorIndex.upsert 增量写 10000 条随机 float32 向量，schema_meta 落 embedding_dim；
2. 单次：200 个随机 query 测 top_n（含作用域 SQL + numpy 余弦 + argpartition 全路径）；
3. 并发：5 QPS 持续 10 分钟（3000 次），线程池执行，记录每次时延。

判定：单次与并发 P95 均 ≤ 50ms（为 embedding/关键词/打分留预算，总 P95 参考 500ms）。
不达标回退：sqlite-vec / FAISS Flat / 分页粗筛（T1.5 重做索引层，T2.7/T3.3 接口不变）。

用法（容器内）：python /app/scripts/verify/v2_vector_topn.py [--rows N] [--duration S]
冒烟（裸机，数字不作判定）：uv run python scripts/verify/v2_vector_topn.py --rows 200 --duration 5
数据路径：临时库默认落验收卷 /app/verify-data（禁写生产数据卷 /app/data，2026-12-04 规范修订）；
结果 JSON 容器内落 /tmp/verify-results（docker cp 取出），裸机落 scripts/verify/results/。
"""

from __future__ import annotations

import argparse
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from memserve.runtime.clock import FakeClock
from memserve.runtime.repositories import MemoryRepo, TaskRepo, new_ulid
from memserve.runtime.store import Store
from memserve.runtime.vectors import VectorIndex

from _common import fresh_db, pctl, write_result

SCOPE = {"namespace": "bench", "user_id": "u", "agent_id": "a"}


def inject(store: Store, rows: int, dim: int, seed: int) -> tuple[VectorIndex, float]:
    clock = FakeClock(start_ms=1_700_000_000_000)
    tasks, mems = TaskRepo(store), MemoryRepo(store)
    t0 = time.perf_counter()
    tid = new_ulid(clock)
    tasks.insert_task(task_id=tid, content_hash="0" * 64, created_at=clock.now_ms(), **SCOPE)
    rng = np.random.default_rng(seed)
    vecs = rng.standard_normal((rows, dim)).astype("<f4")
    for i in range(rows):
        mid = new_ulid(clock)
        mems.insert_memory(
            memory_id=mid, memory_type="project_context",
            content=f"基准记忆条目 {i}：MemServe 向量检索性能验证样本，编号 {i}。",
            importance=0.5,
            source_ref={"session_id": tid, "message_locator": f"msg[{i}]",
                        "snippet": None, "resolvable": True, "expired_at": None},
            source_task_id=tid, created_at=clock.now_ms(), last_seen_at=clock.now_ms(),
            **SCOPE,
        )
    with store.transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta (meta_key, meta_value) VALUES ('embedding_dim', ?)",
            (str(dim),),
        )
    index = VectorIndex(store, expected_dim=dim)
    ids = [r["memory_id"] for r in store.connection().execute(
        "SELECT memory_id FROM memories ORDER BY id").fetchall()]
    for mid, vec in zip(ids, vecs):
        index.upsert(mid, vec)
    return index, time.perf_counter() - t0


def measure_single(index: VectorIndex, dim: int, samples: int, seed: int) -> dict:
    rng = np.random.default_rng(seed + 1)
    queries = rng.standard_normal((samples + 10, dim)).astype("<f4")
    for q in queries[:10]:  # 预热，不计入
        index.top_n(q, 20, **SCOPE)
    lat = []
    for q in queries[10:]:
        t0 = time.perf_counter()
        index.top_n(q, 20, **SCOPE)
        lat.append((time.perf_counter() - t0) * 1000)
    return {"n": len(lat), "p50_ms": round(pctl(lat, 0.50), 3),
            "p95_ms": round(pctl(lat, 0.95), 3), "max_ms": round(max(lat), 3)}


def measure_sustained(index: VectorIndex, dim: int, qps: int, duration: int, seed: int) -> dict:
    rng = np.random.default_rng(seed + 2)
    total = qps * duration
    queries = rng.standard_normal((total, dim)).astype("<f4")
    lat: list[float] = []
    errors: list[str] = []
    lock = threading.Lock()

    def one(q):
        t0 = time.perf_counter()
        try:
            index.top_n(q, 20, **SCOPE)
            ms = (time.perf_counter() - t0) * 1000
            with lock:
                lat.append(ms)
        except Exception as exc:  # noqa: BLE001 —— 验证脚本记录一切异常
            with lock:
                errors.append(repr(exc))

    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=qps * 2) as pool:
        for i in range(total):
            # 按 1/qps 间隔的绝对时刻表派发，避免累计漂移
            target = start + i / qps
            delay = target - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            pool.submit(one, queries[i])
    elapsed = time.monotonic() - start
    return {"n": len(lat), "errors": len(errors), "error_samples": errors[:3],
            "duration_s": round(elapsed, 1), "target_qps": qps,
            "achieved_qps": round(len(lat) / elapsed, 2),
            "p50_ms": round(pctl(lat, 0.50), 3), "p95_ms": round(pctl(lat, 0.95), 3),
            "max_ms": round(max(lat), 3)}


def main() -> int:
    ap = argparse.ArgumentParser(description="V2 向量 top-N 基准（判定 P95 ≤ 50ms）")
    ap.add_argument("--data-dir", default="/app/verify-data")  # 验收专用卷，不落生产数据卷
    ap.add_argument("--rows", type=int, default=10000)
    ap.add_argument("--dim", type=int, default=512)
    ap.add_argument("--qps", type=int, default=5)
    ap.add_argument("--duration", type=int, default=600)
    ap.add_argument("--single-samples", type=int, default=200)
    ap.add_argument("--seed", type=int, default=20261204)
    args = ap.parse_args()

    db = fresh_db(Path(args.data_dir) / "v2_bench.db")
    store = Store(db)
    try:
        index, inject_s = inject(store, args.rows, args.dim, args.seed)
        single = measure_single(index, args.dim, args.single_samples, args.seed)
        sustained = measure_sustained(index, args.dim, args.qps, args.duration, args.seed)
        stats = index.stats()
        passed = single["p95_ms"] <= 50 and sustained["p95_ms"] <= 50 and sustained["errors"] == 0
        write_result("V2", {
            "params": {"rows": args.rows, "dim": args.dim, "top_n": 20,
                       "qps": args.qps, "duration_s": args.duration,
                       "single_samples": args.single_samples, "seed": args.seed},
            "inject_seconds": round(inject_s, 1),
            "single": single, "sustained": sustained, "index_stats": stats,
            "threshold_p95_ms": 50, "pass": passed,
        })
        return 0 if passed else 1
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
