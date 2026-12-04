"""provider/模型切换后的向量全量重建（D4）——先诊断、确认后重建、失败可续。

用法（离线执行，服务必须先停止）：
  python scripts/ops/rebuild_vectors.py --dry-run     # 只诊断不写（维度/模型/provider 一致性）
  python scripts/ops/rebuild_vectors.py --yes         # 确认后全量重建
  python scripts/ops/rebuild_vectors.py --yes         # 中断后重跑同一命令 = 从断点续做

口径出处（引用均已核对原文）：
  - D4 切换 provider 须离线全量重建：memserve.toml.example:26、docs/02-design/03-数据库设计.md:598（§11.4）
  - meta 三键与启动拒绝混用：memserve/runtime/bootstrap.py:160-179；provider 映射 bootstrap.py:127
  - 首次向量化写 meta / 其后维度比对：memserve/llm/gateway.py:158-176
  - 向量 BLOB = float32 小端：memserve/runtime/vectors.py:39-41
  - 有向量但 meta 缺失 = 异常态：memserve/runtime/bootstrap.py:200-207
  - DB 文件名 memserve.db：memserve/eval/bench.py:272

断点续做机制：每批提交后把「最后完成的 memory_vectors.id」写入状态文件
（默认 <data_dir>/rebuild_vectors.state.json，原子替换）；重跑时跳过 id <= 断点的行。
状态文件记录目标 provider/model/dim，与当前配置不一致即拒绝续做（防混用）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import tomllib
from pathlib import Path

import numpy as np

from memserve.runtime.bootstrap import _PROVIDER_META
from memserve.runtime.clock import SystemClock
from memserve.runtime.config import Config
from memserve.runtime.store import Store
from memserve.llm.gateway import build_gateway

META_KEYS = ("embedding_provider", "embedding_model", "embedding_dim")


def load_config(path: str) -> Config:
    with open(path, "rb") as f:
        return Config.parse_obj(tomllib.load(f))


def diagnose(store: Store, cfg: Config) -> dict:
    """只读诊断：meta vs 配置 vs BLOB 实际长度，输出不一致清单。"""
    conn = store.connection()
    meta = {r["meta_key"]: r["meta_value"] for r in conn.execute(
        "SELECT meta_key, meta_value FROM schema_meta WHERE meta_key IN "
        "('embedding_provider','embedding_model','embedding_dim')")}
    vec_count = conn.execute("SELECT count(*) FROM memory_vectors").fetchone()[0]
    mem_count = conn.execute("SELECT count(*) FROM memories").fetchone()[0]
    orphan = conn.execute(
        "SELECT count(*) FROM memory_vectors v LEFT JOIN memories m "
        "ON m.memory_id = v.memory_id WHERE m.memory_id IS NULL").fetchone()[0]
    lengths = [{"bytes": r[0], "count": r[1]} for r in conn.execute(
        "SELECT length(embedding), count(*) FROM memory_vectors GROUP BY 1 ORDER BY 1")]
    expect_provider = _PROVIDER_META.get(cfg.embedding.provider)
    problems: list[str] = []
    if vec_count > 0 and not meta:
        problems.append("存在向量但 schema_meta 向量键缺失（bootstrap.py:200-207 异常态）")
    if meta:
        if meta.get("embedding_provider") != expect_provider:
            problems.append(f"provider 不一致：配置 {cfg.embedding.provider}"
                            f"（映射 {expect_provider}）vs meta {meta.get('embedding_provider')}")
        if cfg.embedding.model and meta.get("embedding_model") != cfg.embedding.model:
            problems.append(f"model 不一致：配置 {cfg.embedding.model} vs meta {meta.get('embedding_model')}")
        if cfg.embedding.dim is not None and "embedding_dim" in meta \
                and int(meta["embedding_dim"]) != cfg.embedding.dim:
            problems.append(f"dim 不一致：配置 {cfg.embedding.dim} vs meta {meta['embedding_dim']}")
        if "embedding_dim" in meta:
            bad = conn.execute("SELECT count(*) FROM memory_vectors WHERE length(embedding) != ?",
                               (int(meta["embedding_dim"]) * 4,)).fetchone()[0]
            if bad:
                problems.append(f"BLOB 长度漂移：{bad} 条 != meta dim×4")
    return {
        "meta": meta,
        "config": {"provider": cfg.embedding.provider, "provider_meta": expect_provider,
                   "model": cfg.embedding.model, "dim": cfg.embedding.dim},
        "memories": mem_count, "vectors": vec_count, "orphan_vectors": orphan,
        "blob_lengths": lengths,
        "problems": problems,
        "needs_rebuild": bool(problems),
    }


def _write_state(path: Path, state: dict) -> None:
    """原子写状态文件（tmp + os.replace），中断不产生半截 JSON。"""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def rebuild(store: Store, cfg: Config, batch_size: int, state_path: Path) -> dict:
    """全量重建：清 meta → 分批 re-embed → 单事务写 BLOB → 批后记断点。"""
    conn = store.connection()
    target = {"provider_meta": _PROVIDER_META.get(cfg.embedding.provider),
              "model": cfg.embedding.model, "dim": cfg.embedding.dim}
    skip_id = 0
    done = 0
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if state.get("target") != target:
            raise SystemExit(f"状态文件目标 {state.get('target')} 与当前配置 {target} 不一致，"
                             "拒绝续做（防向量空间混用）；请确认配置或删除状态文件重新开始")
        skip_id = state["last_done_rowid"]
        done = state["done"]
        print(f"续做：跳过 id <= {skip_id}，已完成 {done} 条", flush=True)
    else:
        # 全新开始：清掉旧 meta 三键，首批 embed 由 gateway 按新配置重写（gateway.py:158-170）
        with store.transaction() as c:
            c.execute("DELETE FROM schema_meta WHERE meta_key IN "
                      "('embedding_provider','embedding_model','embedding_dim')")
    rows = conn.execute(
        "SELECT v.id, v.memory_id, m.content FROM memory_vectors v "
        "JOIN memories m ON m.memory_id = v.memory_id WHERE v.id > ? ORDER BY v.id",
        (skip_id,)).fetchall()
    total = len(rows)
    print(f"待重建 {total} 条（batch={batch_size}）", flush=True)
    gateway = build_gateway(cfg, SystemClock(), store)
    expected_dim = cfg.embedding.dim
    t0 = time.perf_counter()
    for start in range(0, total, batch_size):
        batch = rows[start:start + batch_size]
        vecs = gateway.embed([r["content"] for r in batch])
        if len(vecs) != len(batch):
            raise RuntimeError(f"embedding 返回数量不符：{len(vecs)} != {len(batch)}")
        blobs = []
        for r, v in zip(batch, vecs):
            arr = np.asarray(v, dtype="<f4")
            if expected_dim is None:
                expected_dim = arr.shape[0]
            if arr.shape != (expected_dim,):
                raise RuntimeError(f"{r['memory_id']} 输出维度 {arr.shape} != 期望 {expected_dim}")
            blobs.append((arr.tobytes(), r["memory_id"]))
        with store.transaction() as c:
            c.executemany("UPDATE memory_vectors SET embedding = ? WHERE memory_id = ?", blobs)
        done += len(batch)
        _write_state(state_path, {"target": target, "last_done_rowid": batch[-1]["id"],
                                  "done": done, "updated_at_ms": int(time.time() * 1000)})
        print(f"本次 {start + len(batch)}/{total}，累计完成 {done}", flush=True)
    # 终验：BLOB 长度全量一致 + meta 与配置一致
    if total == 0:
        vec_count = conn.execute("SELECT count(*) FROM memory_vectors").fetchone()[0]
        if vec_count == 0:
            state_path.unlink(missing_ok=True)
            return {"rebuilt": 0, "dim": None, "seconds": 0.0, "blob_length_bad": 0,
                    "note": "空库无向量，meta 保持缺失（与空库首启语义一致）"}
        raise RuntimeError("无可行重建（向量全部为孤儿行，memories 无对应内容），请人工排查")
    dim_row = conn.execute("SELECT meta_value FROM schema_meta WHERE meta_key='embedding_dim'").fetchone()
    if dim_row is None:
        raise RuntimeError("终验失败：meta embedding_dim 缺失（状态文件保留）")
    dim = int(dim_row[0])
    bad = conn.execute("SELECT count(*) FROM memory_vectors WHERE length(embedding) != ?",
                       (dim * 4,)).fetchone()[0]
    if bad:
        raise RuntimeError(f"终验失败：{bad} 条 BLOB 长度 != {dim * 4}（状态文件保留，可续做排查）")
    state_path.unlink(missing_ok=True)
    return {"rebuilt": done, "dim": dim, "seconds": round(time.perf_counter() - t0, 1),
            "blob_length_bad": bad}


def main() -> int:
    ap = argparse.ArgumentParser(description="provider 切换后向量全量重建（D4，先诊断后重建，失败可续）")
    ap.add_argument("--config", default="memserve.toml")
    ap.add_argument("--data-dir", default=None, help="默认取配置 server.data_dir")
    ap.add_argument("--batch-size", type=int, default=20, help="embedding 单批上限（百炼 API 为 20）")
    ap.add_argument("--state", default=None, help="断点状态文件路径（默认 <data_dir>/rebuild_vectors.state.json）")
    ap.add_argument("--dry-run", action="store_true", help="只诊断不写")
    ap.add_argument("--yes", action="store_true", help="确认执行破坏性重建（服务须已停止）")
    args = ap.parse_args()

    cfg = load_config(args.config)
    data_dir = Path(args.data_dir or cfg.server.data_dir)
    store = Store(data_dir / "memserve.db")
    try:
        report = diagnose(store, cfg)
        print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
        if args.dry_run:
            print("dry-run 结束（未写任何数据）；needs_rebuild =", report["needs_rebuild"])
            return 0
        if not report["needs_rebuild"]:
            print("诊断一致，无需重建。如仍要强制重建，请先修改配置或 meta（本脚本不做无差异重建）")
            return 0
        if not args.yes:
            print("重建会覆盖全部向量 BLOB 与 meta 三键（破坏性）。确认后加 --yes 重跑；"
                  "执行前必须停止服务（D4 离线重建）。")
            return 2
        print("警告：请确认服务已停止（离线重建，D4）；中断后重跑同一命令可续做。", flush=True)
        state_path = Path(args.state) if args.state else data_dir / "rebuild_vectors.state.json"
        stats = rebuild(store, cfg, args.batch_size, state_path)
        print("重建完成:", json.dumps(stats, ensure_ascii=False))
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())