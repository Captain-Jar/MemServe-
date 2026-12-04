# V6 验证结论：外部 embedding API 连通性 + 时延 + 计费核算（通过）

| 项 | 值 |
|---|---|
| 日期 | 2026-12-04 |
| 判定 | **通过**（连通可用；单次 P95 212ms ≤ 300ms；维度 = 512；全项目费用估算 ≤ 10 元） |
| 环境 | 容器 `memserve:dev`（python:3.13-slim）：Python 3.13.18 / openai SDK（uv.lock 锁定）/ WSL2 / compose 2g |
| 配置 | embedding：阿里云百炼 OpenAI 兼容端点 `https://dashscope.aliyuncs.com/compatible-mode/v1` + `qwen3.7-text-embedding` + dim=512；LLM：DeepSeek 官方 `deepseek-chat` |
| 脚本 | `scripts/verify/v6_embedding_api.py`（check-config / smoke-embedding / smoke-llm / bench 四步顺序执行） |
| 原始数据 | `scripts/verify/results/V6.json`、`V6-smoke-embedding.json`、`V6-smoke-llm.json` |
| 依据 | 02-整体架构设计.md §1.2 V6 / §5 D4 / §2.5-2.6 预算分解；Q1 二次裁决选 B |

脱敏纪律：本文档与结果 JSON 不含任何 key 片段；脚本所有输出经 redact() 过滤，
错误回显 Authorization 一律替换 `<redacted>`。

## 验证方法（按用户指定顺序，每步通过才进下一步）

0. **配置自检**（不调 API）：打印生效配置（key 脱敏 sk-***后4位，仅终端）；
   校验 base_url 以 `/compatible-mode/v1` 结尾、dim=512、双 Key 非空 —— 7 项全 PASS。
1. **embedding smoke**（≤3 次）：确认 model 名 / dimensions 参数 / 返回结构。
2. **LLM smoke**（1 次）：deepseek-chat 最小请求。
3. **正式基准**：单条（30 字中文，实测 32 token）×20 + 批量（10 条，实测 300 token）×20，
   统计单次 P95；判定连通 / P95 ≤ 300ms / 维度 = 512。

## 实测数据（容器内）

### 三个不确定性的实测结论（第 1 步）

| 不确定性 | 实测结论 |
|---|---|
| model 名（页面标题 vs 卡片「-flash」） | **`qwen3.7-text-embedding` 第 1 次调用即成功**，无需 -flash 回退，无错误码产生（共 1 次调用） |
| dimensions=512 是否生效 | **生效**：`data[0].embedding` 长度 = 512（基准 40 次调用全部 512 维，无一漂移） |
| 返回结构 / usage 口径 | `data[0].embedding` + `usage.prompt_tokens = total_tokens`（**按输入 token 计**，单条 32 / 批量 10 条 300） |

### LLM smoke（第 2 步）

deepseek-chat 回复「OK」，368.5ms；usage 12 输入 / 1 输出，含 `prompt_cache_hit_tokens` /
`prompt_cache_miss_tokens` 字段（DeepSeek 缓存分车道计费口径）。

### 正式基准（第 3 步，各 20 次，0 错误）

| 场景 | P50 | P95 | max |
|---|---|---|---|
| 单条（32 token） | 145.8ms | **212.0ms** ✓ ≤300ms | 437.9ms |
| 批量 10 条（300 token） | 239.8ms | 359.9ms | 362.8ms |

批量 P95 360ms 对 02 §2.5 写入链「候选向量化 ≤1s（批量折算）」预算余量充足。
smoke 首调 557ms 为冷连接（TLS 握手），判定以稳态基准为准。

## 费用核算（全项目：开发 + 评测 + 压测）

**embedding：百炼 qwen3.7-text-embedding 文本输入 ¥0.5/百万 token（用户提供单价）**

| 阶段 | 调用量假设 | token 口径（实测） | 小计 |
|---|---|---|---|
| 开发 smoke + AC-002-2 真实链复验 | 500 次单条 | 32/次 | 16k |
| MS5 评测（用户口径 ~5000 次） | 5000 次单条 | 32/次 | 160k |
| 压测语料向量化（10000 条，10 条/批） | 1000 次批量 | 300/次 | 300k |
| 压测 search query（5 QPS × 600s） | 3000 次单条 | 32/次 | 96k |
| **合计** | ~9500 次 | | **~572k ≈ 0.57M → ¥0.29** |

保守上界：评测 5000 次全按批量 300 token 计 → 1.5M → ¥0.75。**embedding 全项目 < ¥1**。

**LLM：DeepSeek 官方单价（2026-08-17 起峰谷定价；官方页被本机网络策略拦截无法直核，
数字取自转述官方页的搜索结果，第三方数字互有出入——结算前须复核官方页。保守按高峰价计）**

deepseek-chat 高峰：输入缓存未命中 ¥2/M、输出 ¥8/M（缓存命中 ¥0.04/M，保守不计命中）。

| 阶段 | 调用量假设 | 单次 in/out（假设） |
|---|---|---|
| T5.4 质量门禁（≥50 用例 × 提取 1 + 裁决 ~2） | 150 次 | 1500 / 300 |
| T5.3 judge（A/B/C × 50 用例 + 校准抽查） | 300 次 | 1500 / 300（保守统一） |
| 真实链复验 + 开发 smoke | 150 次 | 1500 / 300 |
| **合计** | ~600 次 | 输入 0.9M → ¥1.8；输出 0.18M → ¥1.44 |

**LLM ≈ ¥3.2（高峰上界）/ ≈ ¥1.6（空闲时段）**。

**全项目合计 ≈ ¥2~4 ≤ 10 元门禁** ✓。与 Q1 裁决预估 1~2 元同量级偏高，
主因 DeepSeek 2026-08 涨价（输出 ¥8/M 高峰）；embedding 侧与裁决预估一致（<¥1）。

**前提假设（T5.6 必须守住）**：压测写入侧用 mock / 预构建语料，不走真实 LLM 提取链。
若 10000 条压测写入全走真实链（提取 + 裁决），高峰价将新增 ~¥40+，超出 10 元门禁。
该假设与计划「mock 先行」原则一致：AC-016-3 门禁 = 跑完 / 不崩溃 / 5xx≤1%（P95 仅记录），
真实模型质量由 T5.4 小样本（≥50 用例）承担。

## 判定结论

**通过**。D4 外部 API 默认方案成立：百炼端点连通、dimensions=512 生效、
单次 P95 212ms 不挤占 search P95 参考预算（02 §2.6 embedding 段 ≤300ms），
费用量级在门禁内。T2.1（M05 网关）按此 provider 配置实现，无需回退。
dim=512 与当前 embedding 配置一致，V2 基准数字维持有效（不重跑）。

## 不通过时的回退与影响面（本次未触发）

- 回退顺序：换另一 OpenAI 兼容 provider（同协议，零业务代价）→ 外部均不达标 →
  触发 D4 切回本地评估（执行 V1/V3，30 分钟时限纪律）。
- 影响面：T2.1 provider 配置；**切换 provider（任一方向）须离线全量重建向量**（T6.2 脚本）；
  若实际维度 ≠ 512，V2 须按实际维度重跑（`--dim`）。

## 来源

- [DeepSeek 官方定价页（中文，网络策略拦截未能直核）](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)
- [DeepSeek API 涨价报道（2026-08-17 峰谷定价，腾讯云开发者社区）](https://developer.cloud.tencent.com/article/2726216)
- [DeepSeek V4 正式版定价讨论（llm-master）](https://github.com/youngyangyang04/llm-master/blob/main/docs/llm/news/deepseek-v4-official-api-pricing.md)
