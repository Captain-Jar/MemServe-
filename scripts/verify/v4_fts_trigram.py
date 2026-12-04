"""V4 验证：容器内 FTS5 trigram 中文关键词命中 + <3 字符兜底路径（02 §1.2 / D6）。

方法：
1. 硬断言：sqlite3.sqlite_version >= 3.34 且 trigram 建表成功
   （Store 迁移建 memories_fts 外部内容表本身即依赖 trigram，另做显式探针表）；
2. 注入 10000 条中文样本：20 个目标短语各嵌入 500 条（期望集确定性可算），
   其余为不含任何目标短语的填充文本；
3. 逐短语 keyword_search（>=3 字符走 FTS5 MATCH），比对期望集：无漏、无误报；
4. <3 字符短语（"缓存"、"卷"）走 instr 兜底：命中集正确 + 兜底路径耗时。

判定：硬断言通过 且 精确关键词命中无漏（召回 100%、精确 100%）。
兜底耗时为记录项（对照 02 §2.6 关键词段 ≤20ms 设计预算，非 V4 门禁）。
不达标回退：LIKE/INSTR 子串全扫（D6 首选 b；T1.5 关键词原语换实现，T3.3 不变）。

用法（容器内）：python /app/scripts/verify/v4_fts_trigram.py [--rows N]
数据路径：临时库默认落验收卷 /app/verify-data（禁写生产数据卷 /app/data，2026-12-04 规范修订）；
结果 JSON 容器内落 /tmp/verify-results（docker cp 取出），裸机落 scripts/verify/results/。
"""

from __future__ import annotations

import argparse
import sqlite3
import time
from pathlib import Path

from memserve.runtime.clock import FakeClock
from memserve.runtime.repositories import MemoryRepo, TaskRepo, new_ulid
from memserve.runtime.store import Store

from _common import fresh_db, pctl, write_result

SCOPE = {"namespace": "bench", "user_id": "u", "agent_id": "a"}

# 20 个目标短语（>=3 字符）：中文 / 中英混合 / 带标点，互不为子串
PHRASES = [
    "向量数据库", "知识图谱", "检索增强生成", "命名卷", "半衰期",
    "幂等键", "冲突链", "降级路径", "流式传输", "薄代理",
    "时钟注入", "全量重建", "外部内容表", "分词器", "余弦相似度",
    "任务队列", "保留期", "作用域", "SQLite WAL", "mcp 双传输",
]
# <3 字符兜底短语（trigram 无法命中，必须走 instr）
SHORT_PHRASES = ["缓存", "卷"]
FILLER = "样本条目编号{i}，用于中文关键词命中验证的填充文本，不含目标短语。"


def hard_assert(store: Store) -> dict:
    ver = sqlite3.sqlite_version_info
    assert ver >= (3, 34), f"SQLite 版本 {sqlite3.sqlite_version} < 3.34，trigram 不可用"
    conn = store.connection()
    conn.execute("CREATE VIRTUAL TABLE _v4_probe USING fts5(x, tokenize='trigram')")
    conn.execute("INSERT INTO _v4_probe (x) VALUES ('中文探针样本')")
    hit = conn.execute("SELECT count(*) FROM _v4_probe WHERE _v4_probe MATCH '\"中文探针\"'").fetchone()[0]
    conn.execute("DROP TABLE _v4_probe")
    assert hit == 1, "trigram 探针 MATCH 未命中"
    # memories_fts 外部内容表 + trigram（Store 迁移已建，失败则上面已抛错）
    row = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'memories_fts'").fetchone()
    assert row and "trigram" in row["sql"] and "content='memories'" in row["sql"].replace(" ", "")
    return {"sqlite_version": sqlite3.sqlite_version, "trigram_probe": "ok",
            "memories_fts_external_content": True}


def inject(store: Store, rows: int) -> dict[str, set[str]]:
    """注入样本，返回 短语 → 期望 memory_id 集。"""
    clock = FakeClock(start_ms=1_700_000_000_000)
    tasks, mems = TaskRepo(store), MemoryRepo(store)
    tid = new_ulid(clock)
    tasks.insert_task(task_id=tid, content_hash="0" * 64, created_at=clock.now_ms(), **SCOPE)
    expected: dict[str, set[str]] = {p: set() for p in PHRASES + SHORT_PHRASES}
    per = rows // len(PHRASES)
    for i in range(rows):
        mid = new_ulid(clock)
        content = FILLER.format(i=i)
        k = i % len(PHRASES)
        if i < per * len(PHRASES):
            content += PHRASES[k] + "。"
        # 短短语嵌入另一批确定文档（与长短语文档可重叠）
        for j, sp in enumerate(SHORT_PHRASES):
            if i % 100 == j * 7:
                content += sp + "。"
        # 期望集 = Python 子串包含（独立 oracle）：短短语可能作为长短语子串
        # 出现在其他文档（如「卷」⊂「命名卷」），必须按实际 content 计算
        for p in PHRASES + SHORT_PHRASES:
            if p in content:
                expected[p].add(mid)
        mems.insert_memory(
            memory_id=mid, memory_type="project_context", content=content,
            importance=0.5,
            source_ref={"session_id": tid, "message_locator": f"msg[{i}]",
                        "snippet": None, "resolvable": True, "expired_at": None},
            source_task_id=tid, created_at=clock.now_ms(), last_seen_at=clock.now_ms(),
            **SCOPE,
        )
    return expected


def main() -> int:
    ap = argparse.ArgumentParser(description="V4 FTS5 trigram 中文命中验证")
    ap.add_argument("--data-dir", default="/app/verify-data")  # 验收专用卷，不落生产数据卷
    ap.add_argument("--rows", type=int, default=10000)
    ap.add_argument("--repeat", type=int, default=10, help="每短语时延采样次数")
    args = ap.parse_args()

    db = fresh_db(Path(args.data_dir) / "v4_bench.db")
    store = Store(db)
    try:
        assertions = hard_assert(store)
        t0 = time.perf_counter()
        expected = inject(store, args.rows)
        inject_s = time.perf_counter() - t0
        mems = MemoryRepo(store)

        phrase_results, match_lat = [], []
        for p in PHRASES:
            found: set[str] = set()
            for _ in range(args.repeat):
                t0 = time.perf_counter()
                rows = mems.keyword_search(query=p, **SCOPE)
                match_lat.append((time.perf_counter() - t0) * 1000)
                found = {r["memory_id"] for r in rows}
            exp = expected[p]
            phrase_results.append({
                "phrase": p, "expected": len(exp), "found": len(found),
                "missing": len(exp - found), "false_positive": len(found - exp),
            })
        short_results, instr_lat = [], []
        for p in SHORT_PHRASES:
            found = set()
            for _ in range(args.repeat):
                t0 = time.perf_counter()
                rows = mems.keyword_search(query=p, **SCOPE)
                instr_lat.append((time.perf_counter() - t0) * 1000)
                found = {r["memory_id"] for r in rows}
            exp = expected[p]
            short_results.append({
                "phrase": p, "expected": len(exp), "found": len(found),
                "missing": len(exp - found), "false_positive": len(found - exp),
            })

        no_miss = all(r["missing"] == 0 and r["false_positive"] == 0
                      for r in phrase_results + short_results)
        write_result("V4", {
            "params": {"rows": args.rows, "repeat": args.repeat,
                       "phrases": len(PHRASES), "short_phrases": SHORT_PHRASES},
            "hard_assert": assertions, "inject_seconds": round(inject_s, 1),
            "phrase_results": phrase_results, "short_results": short_results,
            "match_latency_ms": {"p50": round(pctl(match_lat, 0.5), 3),
                                 "p95": round(pctl(match_lat, 0.95), 3),
                                 "max": round(max(match_lat), 3)},
            "instr_fallback_latency_ms": {"p50": round(pctl(instr_lat, 0.5), 3),
                                          "p95": round(pctl(instr_lat, 0.95), 3),
                                          "max": round(max(instr_lat), 3)},
            "pass": no_miss,
        })
        return 0 if no_miss else 1
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
