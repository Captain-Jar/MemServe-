# V4 验证结论：FTS5 trigram 中文关键词命中（通过）

| 项 | 值 |
|---|---|
| 日期 | 2026-12-04 |
| 判定 | **通过**（硬断言通过 且 精确关键词命中无漏） |
| 环境 | 容器 `memserve:dev`（python:3.13-slim）：Python 3.13.18 / **SQLite 3.46.1** / WSL2 Linux 6.18.58.1 / compose 内存上限 2g / 数据落 named volume `memserve_data:/app/data` |
| 脚本 | `scripts/verify/v4_fts_trigram.py` |
| 原始数据 | `scripts/verify/results/V4.json` |
| 依据 | 02-整体架构设计.md §1.2 V4 / §5 D6；03-数据库设计.md §5.2 |

## 数据路径（2026-12-04 规范修订）

- 临时基准库 `v4_bench.db` 默认落**验收专用命名卷** `memserve_verify_data:/app/verify-data`
  （脚本 `--data-dir` 默认值），**禁止写生产数据卷 `/app/data`**。
- 结果 JSON：容器内落 `/tmp/verify-results/V4.json`（`docker cp` 取出后归档 `scripts/verify/results/`）；
  裸机直接落 `scripts/verify/results/`。
- 本文环境行与 `results/V4.json` 中的 `/app/data` 为**首次执行时**的历史路径；
  修订后验收卷与生产卷同为 named volume（同存储驱动），判定口径与数字有效性不变。

## 验证方法

1. **镜像内硬断言**（2026-12-04 裁决）：`sqlite3.sqlite_version >= 3.34`；显式探针表
   `CREATE VIRTUAL TABLE ... USING fts5(x, tokenize='trigram')` 建表 + 中文 MATCH 命中；
   `memories_fts` 为外部内容表（`content='memories'`）+ trigram（Store 迁移建表成功本身即依赖 trigram）。
2. 注入 10000 条中文样本：20 个目标短语（中文 / 中英混合 / 带空格，≥3 字符）各嵌入 500 条，
   其余为不含目标短语的填充文本；期望集用 Python 子串包含作独立 oracle
   （覆盖子串重叠：「卷」⊂「命名卷」）。
3. 逐短语走 `MemoryRepo.keyword_search`（FTS5 trigram MATCH 路径），比对期望集：无漏、无误报；每短语重复 10 次计时。
4. <3 字符短语（「缓存」「卷」）走 instr 兜底路径：命中集正确性 + 耗时。

## 实测数据（容器内）

硬断言：SQLite 3.46.1 ≥ 3.34 ✓；trigram 探针建表 + MATCH ✓；外部内容表 ✓。注入 10000 条耗时 2.3s。

| 路径 | 样本 | 命中 | P50 | P95 | max |
|---|---|---|---|---|---|
| FTS5 MATCH（≥3 字符） | 20 短语 × 500 期望条 × 10 次 | **20/20 短语全命中，0 漏报 0 误报** | 4.20ms | 4.54ms | 6.29ms |
| instr 兜底（<3 字符） | 「缓存」100 条、「卷」600 条（含「命名卷」子串重叠） | **2/2 全命中，0 漏报 0 误报** | 4.59ms | 6.71ms | 6.78ms |

两路径 P95 均在 02 §2.6 关键词段 ≤20ms 设计预算内（该预算为记录对照，非 V4 门禁）。

## 判定结论

**通过**。trigram 在部署镜像内可用，中文精确关键词（含中英混合、子串重叠）命中无漏，
<3 字符兜底路径正确且毫秒级。D6 方案维持，无需回退。T1.5 关键词原语实现已被容器内验证覆盖。

## 不通过时的回退与影响面（本次未触发）

- 回退：**LIKE/INSTR 子串全扫**（D6 首选 b；instr 兜底路径本次已验证正确，扩展为全长度路径即可）。
- 影响面：T1.5 关键词原语换实现；T3.3 检索服务接口不变；AC-010-3 为硬性要求，任何分支下关键词通道必须实现。
- 触发条件：镜像 SQLite < 3.34 或 trigram 建表失败，或精确命中出现漏报。
