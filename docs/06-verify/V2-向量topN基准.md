# V2 验证结论：10000×512 向量 top-20 检索耗时（通过）

| 项 | 值 |
|---|---|
| 日期 | 2026-12-04 |
| 判定 | **通过**（单次与 5 QPS × 10min 并发 P95 均 ≤ 50ms） |
| 环境 | 容器 `memserve:dev`（python:3.13-slim）：Python 3.13.18 / numpy 2.5.5 / SQLite 3.46.1 / WSL2 Linux 6.18.58.1（.wslconfig 4GB/4 核）/ compose 内存上限 2g / 数据落 named volume `memserve_data:/app/data`（D9） |
| 脚本 | `scripts/verify/v2_vector_topn.py` |
| 原始数据 | `scripts/verify/results/V2.json` |
| 依据 | 02-整体架构设计.md §1.2 V2 / §2.6 预算分解 / §5 D1；AC-016-3 规模假设（10000 条 / 5 QPS） |

## 数据路径（2026-12-04 规范修订）

- 临时基准库 `v2_bench.db` 默认落**验收专用命名卷** `memserve_verify_data:/app/verify-data`
  （脚本 `--data-dir` 默认值），**禁止写生产数据卷 `/app/data`**。
- 结果 JSON：容器内落 `/tmp/verify-results/V2.json`（`docker cp` 取出后归档 `scripts/verify/results/`）；
  裸机冒烟直接落 `scripts/verify/results/`。
- 本文环境行与 `results/V2.json` 中的 `/app/data` 为**首次执行时**的历史路径；
  修订后验收卷与生产卷同为 named volume（同存储驱动），判定口径与数字有效性不变。

## 验证方法

1. **注入**：Store + MemoryRepo 真实写入路径写 10000 条记忆（单事务/条），
   `VectorIndex.upsert` 增量写 10000 条随机 float32（512 维，seed=20261204），
   schema_meta 落 embedding_dim=512；矩阵 20MB（10000×512×4B）。
2. **单次**：预热 10 次后，200 个随机 query 测 `top_n(q, 20, scope)` 全路径
   （作用域 SQL 召回 + numpy 余弦 + argpartition top-20，即 M17 原语整体）。
3. **并发**：5 QPS 按绝对时刻表派发（每 0.2s 一次），线程池执行，持续 600s 共 3000 次，
   记录每次时延与错误。
4. 计数器证据：`rebuild_count` 应恒为 1（启动重建），增量写入只增 `incremental_update_count`。

## 实测数据（容器内）

注入 10000 记忆 + 10000 向量耗时 3.1s。

| 场景 | 样本 | P50 | P95 | max | 错误 |
|---|---|---|---|---|---|
| 单次 top-20 | 200 | 9.32ms | **10.27ms** | 18.86ms | 0 |
| 5 QPS 持续 600s | 3000（实际 5.0 QPS / 599.8s） | 16.16ms | **21.56ms** | 38.68ms | **0** |

计数器：rebuild_count=1，incremental_update_count=10000（增量路径未误触发全量重建）。

## 判定结论

**通过**，且余量充足：并发 P95 21.6ms 对 50ms 门禁余量 ≥ 28ms。
对 02 §2.6 search P95 预算分解的意义：向量段实测显著低于 50ms 预算，
embedding（V6 待验，预算 ≤300ms）成为最大段；总预算 ≤400ms 对 500ms 参考值的
余量结构不变。D1（numpy 进程内暴力 top-N）维持，无需回退。

口径说明：
- 测的是 M17 原语全路径（含作用域 SQL），比纯 numpy 矩阵乘更保守、更贴近生产消费面；
- 并发段 P50 高于单次（16ms vs 9ms）为线程池 + GIL 竞争的正常开销，已含在判定内；
- 外部 provider 若实际维度为 1024/1536，矩阵 40~60MB 仍在可行域，**须按实际维度重跑本脚本**
  （`--dim` 参数；03 §10.2 口径）。
- dim=512 对应当前 embedding 配置（百炼 qwen3.7-text-embedding，V6 实测 dimensions=512
  生效，2026-12-04，见 docs/06-verify/V6-外部embedding API.md）；V2 不重跑。

## 不通过时的回退与影响面（本次未触发）

- 回退顺序：sqlite-vec 扩展（仍同进程）→ FAISS Flat → 分页粗筛。
- 影响面：T1.5 重做索引层；T2.7（M07 候选检索）/ T3.3（M12）消费接口不变。
- 触发条件：单次或并发 P95 > 50ms，或规模增长（active ≫ 10000）后重跑不达标（D1 重新评估条件）。
