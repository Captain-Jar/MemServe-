"""T5.6 压测：10000 条真实注入 + search HTTP 5 QPS × 10 分钟（AC-016-3）。

口径（00-需求文档.md:304）：
- 压的是 GET /v1/search，不调 LLM 提取；
- 失败条件只有两条：10 分钟内跑不完、进程崩溃或 5xx 比例 > 1%；
- P95 只记录实测值，不判失败（参考值 500ms）。

注入：独立 namespace `bench`，真实调用 embedding（每批 100 条），
经 MemoryRepo.insert_memory 写 memories + memories_fts，再经 VectorIndex.upsert 写 memory_vectors。
注入耗时不计入压测时长。脚本可重复执行：按已有 active 条数补齐到目标行数。

用法（容器内）：
  python -m memserve.eval.bench --rows 1000 --duration 10        # 小规模试跑
  python -m memserve.eval.bench --rows 10000 --duration 600      # 全量
结果默认落容器 /tmp/T5.6-bench.json（docker cp 取出），裸机落 scripts/verify/results/。
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from memserve.runtime.clock import SystemClock
from memserve.runtime.config import Config
from memserve.runtime.repositories import MemoryRepo, TaskRepo, new_ulid
from memserve.runtime.store import Store
from memserve.runtime.vectors import VectorIndex

NAMESPACE = "bench"
USER_ID = "bench-user"
AGENT_ID = "bench-agent"
TOPICS = [
    "部署方式", "接口鉴权", "检索排序", "向量维度", "记忆去重", "冲突合并",
    "过期归档", "多租户隔离", "失败重试", "日志排查", "性能调优", "数据备份",
    "配置覆盖", "错误码处理", "缓存策略", "分页读取", "关键词检索", "语义检索",
    "打分权重", "时间衰减", "任务队列", "并发控制", "限流策略", "监控指标",
    "容器启动", "健康检查", "数据库迁移", "索引构建", "批量写入", "增量更新",
]


def load_config(path: str) -> Config:
    with open(path, "rb") as f:
        return Config.parse_obj(tomllib.load(f))


def _result_default() -> Path:
    if Path("/.dockerenv").exists():
        return Path("/tmp/T5.6-bench.json")
    return Path(__file__).resolve().parents[2] / "scripts" / "verify" / "results" / "T5.6.json"


def pctl(values: list[float], q: float) -> float:
    """百分位（线性插值）；调用方保证 values 非空。"""
    s = sorted(values)
    pos = (len(s) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def _count(store: Store, sql: str, args: tuple = ()) -> int:
    return int(store.connection().execute(sql, args).fetchone()[0])


def _content(i: int) -> str:
    """模板生成但保证文本有区分度，避免 embedding 全同。"""
    a, b = TOPICS[i % len(TOPICS)], TOPICS[(i * 7 + 3) % len(TOPICS)]
    return (
        f"压测样本 {i}：关于{a}与{b}的操作记录。"
        f"编号 {i}，用户关注{a}的具体步骤，同时提到{b}的注意事项和排查方法。"
        f"这是第 {i} 条独立记忆，用于验证检索排序在 10000 条规模下的稳定性。"
    )


def inject(cfg: Config, db_path: Path, rows: int, batch_size: int, seed: int) -> dict:
    """按目标行数补齐 active 记忆；返回注入统计。"""
    clock = SystemClock()
    store = Store(db_path)
    try:
        mems, tasks = MemoryRepo(store), TaskRepo(store)
        existing = _count(
            store,
            "SELECT count(*) FROM memories WHERE namespace=? AND state='active'",
            (NAMESPACE,),
        )
        need = max(0, rows - existing)
        if need == 0:
            return {"target_rows": rows, "existing": existing, "inserted": 0,
                    "embedding_batches": 0, "inject_seconds": 0.0,
                    "fts_delta": 0, "vector_delta": 0}

        t0 = time.perf_counter()
        tid = new_ulid(clock)
        if existing == 0:
            tasks.insert_task(task_id=tid, namespace=NAMESPACE, user_id=USER_ID,
                              agent_id=AGENT_ID, content_hash="0" * 64,
                              created_at=clock.now_ms())
        else:
            row = store.connection().execute(
                "SELECT source_task_id FROM memories WHERE namespace=? ORDER BY id LIMIT 1",
                (NAMESPACE,),
            ).fetchone()
            tid = row[0]

        fts_before = _count(store, "SELECT count(*) FROM memories_fts")
        vec_before = _count(store, "SELECT count(*) FROM memory_vectors")

        gateway = __import__("memserve.llm.gateway", fromlist=["build_gateway"]).build_gateway(
            cfg, clock, store)
        rng = random.Random(seed)
        indices = list(range(rows - need, rows))
        rng.shuffle(indices)
        texts = [_content(i) for i in indices]

        vectors = []
        batches = 0
        for start in range(0, len(texts), batch_size):
            vectors.extend(gateway.embed(texts[start:start + batch_size]))
            batches += 1
        if len(vectors) != len(texts):
            raise RuntimeError(f"embedding 返回数量不符：{len(vectors)} != {len(texts)}")

        index = VectorIndex(store, expected_dim=cfg.embedding.dim)
        now = clock.now_ms()
        for i, text, vec in zip(indices, texts, vectors):
            mid = new_ulid(clock)
            mems.insert_memory(
                memory_id=mid, namespace=NAMESPACE, user_id=USER_ID, agent_id=AGENT_ID,
                memory_type="project_context", content=text, importance=0.5,
                source_ref={"session_id": tid, "message_locator": f"msg[{i}]",
                            "snippet": None, "resolvable": True, "expired_at": None},
                source_task_id=tid, created_at=now, last_seen_at=now,
            )
            index.upsert(mid, vec)
        store.connection().commit()

        fts_after = _count(store, "SELECT count(*) FROM memories_fts")
        vec_after = _count(store, "SELECT count(*) FROM memory_vectors")
        return {
            "target_rows": rows, "existing": existing, "inserted": need,
            "embedding_batches": batches,
            "inject_seconds": round(time.perf_counter() - t0, 1),
            "fts_delta": fts_after - fts_before,
            "vector_delta": vec_after - vec_before,
        }
    finally:
        store.close()


def _admin_key(cfg: Config) -> str:
    for entry in cfg.keys:
        if getattr(entry, "role", None) == "admin":
            return entry.key
    raise RuntimeError("memserve.toml 中没有 admin key，无法压测 bench namespace")


def _get_search(base_url: str, key: str, query: str, timeout: float) -> tuple[int, dict | None, str]:
    qs = urllib.parse.urlencode({
        "query": query, "user_id": USER_ID, "agent_id": AGENT_ID,
        "namespace": NAMESPACE, "top_k": 10,
    })
    req = urllib.request.Request(
        f"{base_url}/v1/search?{qs}",
        headers={"Authorization": f"Bearer {key}"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            return resp.status, body, ""
    except urllib.error.HTTPError as exc:
        return exc.code, None, f"HTTPError {exc.code}"
    except Exception as exc:  # noqa: BLE001 —— 压测记录一切异常
        return 0, None, repr(exc)


def _proc_start_time() -> str | None:
    """/proc/1/stat 第 22 字段（starttime），用于判定容器主进程是否重启。"""
    try:
        fields = Path("/proc/1/stat").read_text().split()
        return fields[21]
    except OSError:
        return None


def load(cfg: Config, base_url: str, qps: int, duration: int, seed: int,
         timeout: float) -> dict:
    key = _admin_key(cfg)
    total = qps * duration
    rng = random.Random(seed)
    queries = [
        f"{TOPICS[rng.randrange(len(TOPICS))]} 第 {rng.randrange(10000)} 条记录"
        for _ in range(total)
    ]
    lat: list[float] = []
    statuses: dict[str, int] = {}
    failures: list[str] = []
    lock = threading.Lock()
    start_proc = _proc_start_time()

    def one(query: str) -> None:
        t0 = time.perf_counter()
        status, body, err = _get_search(base_url, key, query, timeout)
        ms = (time.perf_counter() - t0) * 1000
        ok = status == 200 and isinstance(body, dict) and "data" in body and "request_id" in body
        cls = "success" if ok else ("5xx" if status >= 500 else ("conn" if status == 0 else "other"))
        with lock:
            lat.append(ms)
            statuses[cls] = statuses.get(cls, 0) + 1
            if cls != "success" and len(failures) < 20:
                failures.append(f"{cls}:{status}:{err or (body or {}).get('error', '')}")

    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=max(4, qps * 2)) as pool:
        for i in range(total):
            target = start + i / qps
            delay = target - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            pool.submit(one, queries[i])
    elapsed = time.monotonic() - start
    end_proc = _proc_start_time()

    n5 = statuses.get("5xx", 0)
    conn = statuses.get("conn", 0)
    other = statuses.get("other", 0)
    success = statuses.get("success", 0)
    crashed = (start_proc is not None and end_proc is not None and start_proc != end_proc) or conn > 0
    return {
        "requests": total, "success": success,
        "5xx": n5, "5xx_ratio": round(n5 / total, 6) if total else 0.0,
        "conn_errors": conn, "other_errors": other,
        "duration_s": round(elapsed, 1), "target_qps": qps,
        "achieved_qps": round(success / elapsed, 2) if elapsed else 0.0,
        "p50_ms": round(pctl(lat, 0.50), 2) if lat else None,
        "p95_ms": round(pctl(lat, 0.95), 2) if lat else None,
        "p99_ms": round(pctl(lat, 0.99), 2) if lat else None,
        "max_ms": round(max(lat), 2) if lat else None,
        "crashed": crashed,
        "failure_samples": failures,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="T5.6 search 压测（AC-016-3）")
    ap.add_argument("--config", default="memserve.toml")
    ap.add_argument("--data-dir", default=None, help="默认取配置 server.data_dir")
    ap.add_argument("--rows", type=int, default=10000)
    ap.add_argument("--qps", type=int, default=5)
    ap.add_argument("--duration", type=int, default=600)
    ap.add_argument("--batch-size", type=int, default=100)
    ap.add_argument("--timeout", type=float, default=10.0)
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    ap.add_argument("--seed", type=int, default=20261205)
    ap.add_argument("--out", default=None)
    ap.add_argument("--skip-inject", action="store_true")
    args = ap.parse_args()

    cfg = load_config(args.config)
    data_dir = Path(args.data_dir or cfg.server.data_dir)
    db_path = data_dir / "memserve.db"
    inject_stats = ({"skipped": True} if args.skip_inject
                    else inject(cfg, db_path, args.rows, args.batch_size, args.seed))
    print("inject:", json.dumps(inject_stats, ensure_ascii=False), flush=True)

    load_stats = load(cfg, args.base_url, args.qps, args.duration, args.seed, args.timeout)
    print("load:", json.dumps(load_stats, ensure_ascii=False), flush=True)

    failures = []
    if load_stats["duration_s"] > args.duration:
        failures.append(f"压测耗时 {load_stats['duration_s']}s > {args.duration}s（10 分钟条件）")
    if load_stats["crashed"]:
        failures.append("进程崩溃或连接失败")
    if load_stats["5xx_ratio"] > 0.01:
        failures.append(f"5xx 比例 {load_stats['5xx_ratio']:.4%} > 1%")

    payload = {
        "task": "T5.6",
        "ac": "AC-016-3",
        "env": {"in_container": Path("/.dockerenv").exists(), "base_url": args.base_url},
        "params": {"rows": args.rows, "qps": args.qps, "duration_s": args.duration,
                   "batch_size": args.batch_size, "seed": args.seed},
        "inject": inject_stats,
        "load": load_stats,
        "p95_reference_ms": 500,
        "p95_judged": False,
        "failures": failures,
        "pass": not failures,
    }
    out = Path(args.out or _result_default())
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("result:", out, flush=True)
    print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())