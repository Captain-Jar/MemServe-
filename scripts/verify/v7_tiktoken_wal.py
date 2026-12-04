"""V7 验证：tiktoken 编码下载缓存 + 容器内 SQLite WAL 与命名卷（02 §1.2 / D9）。

子命令：
- tiktoken      清空验证专用缓存目录后首次 get_encoding + encode 计时（判定 ≤ 30s）
- wal           命名卷上 WAL 生效 / 多线程读写并发 / 自动与手动 checkpoint（判定全部正常）
- crash-write   崩溃演练写入端：关自动 checkpoint，提交 100 条后挂起等 SIGKILL（宿主机编排）
- crash-recover 崩溃演练恢复端：重启后 WAL 恢复，已提交数据一条不丢 + integrity_check
- io-compare    命名卷 vs bind mount 小 IO 时延对照（D9 决策依据，记录项非门禁）

用法（容器内）：python /app/scripts/verify/v7_tiktoken_wal.py <子命令> [--data-dir /app/verify-data]
崩溃演练宿主机编排见 docs/06-verify/V7 文档「验证方法」。
数据路径：临时库/缓存默认落验收卷 /app/verify-data（独立命名卷，与生产卷同驱动，
WAL 验证口径不变；禁写生产数据卷 /app/data，2026-12-04 规范修订）；
结果 JSON 容器内落 /tmp/verify-results（docker cp 取出），裸机落 scripts/verify/results/。
"""

from __future__ import annotations

import argparse
import os
import shutil
import threading
import time
from pathlib import Path

from _common import fresh_db, pctl, write_result


# ---------- tiktoken ----------


def cmd_tiktoken(args) -> int:
    cache = Path(args.data_dir) / "tiktoken_cache_v7"
    if cache.exists():
        shutil.rmtree(cache)  # 仅删除本验证自建缓存目录
    cache.mkdir(parents=True)
    os.environ["TIKTOKEN_CACHE_DIR"] = str(cache)  # 必须在 import tiktoken 前设置
    import tiktoken

    t0 = time.perf_counter()
    enc = tiktoken.get_encoding("cl100k_base")
    n = len(enc.encode("MemServe 中文编码验证：tiktoken 首次下载计时样本。"))
    first_s = time.perf_counter() - t0
    t0 = time.perf_counter()
    enc2 = tiktoken.get_encoding("cl100k_base")
    enc2.encode("缓存命中后的第二次调用。")
    cached_s = time.perf_counter() - t0
    files = [{"name": p.name, "bytes": p.stat().st_size} for p in cache.iterdir()]
    passed = first_s <= 30
    write_result("V7-tiktoken", {
        "cache_dir": str(cache), "encoding": "cl100k_base",
        "first_call_seconds": round(first_s, 2), "cached_call_seconds": round(cached_s, 4),
        "sample_tokens": n, "cache_files": files,
        "threshold_seconds": 30, "pass": passed,
    })
    return 0 if passed else 1


# ---------- WAL 命名卷 ----------


def cmd_wal(args) -> int:
    from memserve.runtime.clock import FakeClock
    from memserve.runtime.repositories import TaskRepo, new_ulid
    from memserve.runtime.store import Store

    db = fresh_db(Path(args.data_dir) / "v7_wal.db")
    store = Store(db)
    try:
        conn = store.connection()
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        sync = conn.execute("PRAGMA synchronous").fetchone()[0]
        autockpt = conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0]
        assert mode == "wal", f"journal_mode 期望 wal，实际 {mode}"

        clock = FakeClock(start_ms=1_700_000_000_000)
        errors: list[str] = []
        lock = threading.Lock()
        wal_sizes: list[int] = []
        stop = threading.Event()
        wal_path = Path(str(db) + "-wal")

        def writer(wid: int, n: int):
            repo = TaskRepo(store)  # 每线程独立连接（Store 线程局部）
            try:
                for i in range(n):
                    tid = new_ulid(clock)
                    repo.insert_task(
                        task_id=tid, namespace="bench", user_id="u", agent_id="a",
                        content_hash=f"{wid:064d}", created_at=clock.now_ms(),
                        messages=[{"role": "user", "content": "V7 并发写入样本" + "字" * 1000}],
                    )
            except Exception as exc:  # noqa: BLE001
                with lock:
                    errors.append(f"writer{wid}: {exc!r}")

        def reader(rid: int, n: int):
            try:
                c = store.connection()
                for _ in range(n):
                    c.execute("SELECT count(*) FROM tasks").fetchone()
                    time.sleep(0.001)
            except Exception as exc:  # noqa: BLE001
                with lock:
                    errors.append(f"reader{rid}: {exc!r}")

        def poll_wal():
            while not stop.is_set():
                if wal_path.exists():
                    wal_sizes.append(wal_path.stat().st_size)
                time.sleep(0.05)

        poller = threading.Thread(target=poll_wal, daemon=True)
        poller.start()
        threads = [threading.Thread(target=writer, args=(w, 750)) for w in range(2)]
        threads += [threading.Thread(target=reader, args=(r, 500)) for r in range(2)]
        t0 = time.perf_counter()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        elapsed = time.perf_counter() - t0
        stop.set()
        poller.join(timeout=2)

        count = store.connection().execute("SELECT count(*) FROM tasks").fetchone()[0]
        ckpt = store.connection().execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        wal_after = wal_path.stat().st_size if wal_path.exists() else 0
        integrity = store.connection().execute("PRAGMA integrity_check").fetchone()[0]
        passed = (mode == "wal" and not errors and count == 1500
                  and ckpt[0] == 0 and wal_after == 0 and integrity == "ok")
        write_result("V7-wal", {
            "db": str(db), "journal_mode": mode, "synchronous": sync,
            "wal_autocheckpoint_pages": autockpt,
            "writers": 2, "rows_per_writer": 750, "readers": 2,
            "concurrent_seconds": round(elapsed, 2), "rows_final": count,
            "errors": errors[:5], "error_count": len(errors),
            "wal_max_bytes_observed": max(wal_sizes) if wal_sizes else 0,
            "checkpoint_TRUNCATE": {"busy": ckpt[0], "log": ckpt[1], "checkpointed": ckpt[2]},
            "wal_bytes_after_checkpoint": wal_after, "integrity_check": integrity,
            "pass": passed,
        })
        return 0 if passed else 1
    finally:
        store.close()


# ---------- 崩溃演练（宿主机编排 kill） ----------

CRASH_ROWS = 100
CRASH_MARKER = "V7-CRASH-MARKER"


def cmd_crash_write(args) -> int:
    from memserve.runtime.clock import FakeClock
    from memserve.runtime.repositories import TaskRepo, new_ulid
    from memserve.runtime.store import Store

    db = fresh_db(Path(args.data_dir) / "v7_crash.db")
    store = Store(db)
    conn = store.connection()
    # 关自动 checkpoint：让已提交数据留在 WAL 中，模拟最坏崩溃时机
    conn.execute("PRAGMA wal_autocheckpoint=0")
    clock = FakeClock(start_ms=1_700_000_000_000)
    repo = TaskRepo(store)
    for _ in range(CRASH_ROWS):
        repo.insert_task(
            task_id=new_ulid(clock), namespace="bench", user_id="u", agent_id="a",
            content_hash="c" * 64, created_at=clock.now_ms(),
            messages=[{"role": "user", "content": CRASH_MARKER}],
        )
    # 不做任何 checkpoint：已提交数据必须留在 WAL 中，才是最坏崩溃时机
    wal = Path(str(db) + "-wal")
    wal_bytes = wal.stat().st_size if wal.exists() else 0
    print(f"READY rows={CRASH_ROWS} wal_bytes={wal_bytes}", flush=True)
    # 挂起等待宿主机 docker kill --signal KILL（不 close、不 checkpoint）
    while True:
        time.sleep(3600)


def cmd_crash_recover(args) -> int:
    from memserve.runtime.store import Store

    db = Path(args.data_dir) / "v7_crash.db"
    store = Store(db)  # 打开即触发 WAL 恢复
    try:
        conn = store.connection()
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        count = conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
        markers = conn.execute(
            "SELECT count(*) FROM tasks WHERE instr(messages, ?) > 0", (CRASH_MARKER,)
        ).fetchone()[0]
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        ckpt = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        passed = (mode == "wal" and count == CRASH_ROWS and markers == CRASH_ROWS
                  and integrity == "ok" and ckpt[0] == 0)
        write_result("V7-crash", {
            "db": str(db), "journal_mode": mode,
            "rows_expected": CRASH_ROWS, "rows_recovered": count,
            "marker_rows": markers, "integrity_check": integrity,
            "checkpoint_after_recovery": {"busy": ckpt[0], "log": ckpt[1], "checkpointed": ckpt[2]},
            "pass": passed,
        })
        return 0 if passed else 1
    finally:
        store.close()


# ---------- 命名卷 vs bind mount 小 IO 对照 ----------


def cmd_io_compare(args) -> int:
    from memserve.runtime.clock import FakeClock
    from memserve.runtime.repositories import TaskRepo, new_ulid
    from memserve.runtime.store import Store

    results = []
    for d in args.dirs:
        base = Path(d)
        if not base.is_dir():
            raise SystemExit(f"目录不存在：{base}（bind mount 对照目录需先挂载）")
        db = fresh_db(base / "v7_ioprobe.db")
        store = Store(db)
        try:
            clock = FakeClock(start_ms=1_700_000_000_000)
            repo = TaskRepo(store)
            ids = []
            write_lat = []
            for _ in range(args.ops):
                tid = new_ulid(clock)
                t0 = time.perf_counter()
                repo.insert_task(
                    task_id=tid, namespace="bench", user_id="u", agent_id="a",
                    content_hash="d" * 64, created_at=clock.now_ms(),
                    messages=[{"role": "user", "content": "小 IO 对照样本"}],
                )
                write_lat.append((time.perf_counter() - t0) * 1000)
                ids.append(tid)
            read_lat = []
            for tid in ids:
                t0 = time.perf_counter()
                repo.get_task_admin("bench", tid)
                read_lat.append((time.perf_counter() - t0) * 1000)
            results.append({
                "dir": str(base), "ops": args.ops,
                "write_ms_per_op": round(sum(write_lat) / len(write_lat), 3),
                "write_p95_ms": round(pctl(write_lat, 0.95), 3),
                "read_ms_per_op": round(sum(read_lat) / len(read_lat), 3),
                "read_p95_ms": round(pctl(read_lat, 0.95), 3),
            })
        finally:
            store.close()
    write_result("V7-io", {"dirs": results, "note": "D9 决策依据记录项，非门禁"})
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="V7 tiktoken + WAL 命名卷验证")
    ap.add_argument("command", choices=["tiktoken", "wal", "crash-write", "crash-recover", "io-compare"])
    ap.add_argument("--data-dir", default="/app/verify-data")  # 验收专用命名卷，不落生产数据卷
    ap.add_argument("--dirs", nargs="*", default=["/app/verify-data", "/app/bindprobe"])
    ap.add_argument("--ops", type=int, default=500)
    args = ap.parse_args()
    return {
        "tiktoken": cmd_tiktoken, "wal": cmd_wal,
        "crash-write": cmd_crash_write, "crash-recover": cmd_crash_recover,
        "io-compare": cmd_io_compare,
    }[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
