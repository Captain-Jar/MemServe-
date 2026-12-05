# MemServe

可治理的长期记忆服务 —— MCP / HTTP / Python SDK 三端对等（pyproject.toml:6）。

服务端内置 LLM 调用，负责记忆提取、重要性打分、冲突裁决；差异化价值在**可治理**：
冲突裁决留痕、按半衰期遗忘、来源可追溯、软删可恢复。单服务单进程，SQLite 单文件
即完整事实源，**零额外本地服务进程**（AC-016-1，裸机实测见
`docs/06-verify/T6.1-裸机验证.md`）；外部 LLM / embedding API 属网络依赖，不计入本地进程。

## 关于开发方式

**代码由 Claude Code 生成，我负责判断与验收。**

具体分工：

- **方向** —— 先否掉「个人笔记问答」「招聘 JD 情报流」两个方向，最后定在「AI 应用的记忆层」。
  理由：前两个是具体应用，做完只能证明会解决一个问题；记忆层是所有 Agent 项目都会遇到的通用模块。
- **边界** —— 102 条验收标准逐条确认，不接受「测试通过就算完」。
- **裁决** —— 15 次技术分歧：降级公式选型、四开关归属、评测口径、要不要重跑等。
- **复核** —— 用例集 5 批 + 标注集 4 批 + 抽查 6 格，逐条看、逐条确认/修改/删除。

决策过程记录在 `docs/07-code-map/` 的 27 份代码地图里 —— 每份写清了这个任务为什么这么做、
踩了什么坑、依据是哪条需求。那是比代码更值得读的部分。

**这个项目同时验证了一件事：AI 能写代码，但「判断什么算做完」「判断结果可不可信」仍然需要人。**

证据是项目里 4 个真实缺陷的发现路径：

| 缺陷 | 发现方式 |
|---|---|
| `conflict_enabled` 开关从未被任何业务代码消费（配置写了、评测传了，但 router 不读） | 外部 AI 评审 grep 出来的 |
| AC 总账 92 条的「通过」是生成器硬编码的字面量，不读测试结果 | 外部 AI 评审读源码发现的 |
| `judge` 违反自己的 prompt 明文（否定豁免条款写得很清楚，仍判违反） | 重跑时逐字比对四份相同回答发现的 |
| 裁决误报：把「技术总监面试」判成被「HR 面试」替换（两者不矛盾） | 关合并对照实验暴露的 |

**前两个，是参与实现的 AI 在 788 个测试里都没发现的。**

原因不复杂：测试和实现由同一个 AI 写，同一个假设既写测试又写实现，永远不会互相质疑。

## 快速开始

```bash
cp memserve.toml.example memserve.toml   # 必须先填 admin 与 caller 的 key，否则启动 fail-fast
docker compose up --build -d           # 容器路径（单服务单容器，端口 8000）
curl http://127.0.0.1:8000/readyz      # → 200 {"status":"ready",...}
```

裸机路径（不想装 Docker）：

```bash
pip install .[server]    # 国内可加 -i https://mirrors.aliyun.com/pypi/simple/
memserve serve           # 单命令启动：先回收 running 任务，后开始监听
```

敏感项支持环境变量覆盖（优先级 env > toml > 默认值，机制见 memserve/runtime/config.py:7-10）：
`MEMSERVE_LLM_API_KEY` / `MEMSERVE_EMBEDDING_API_KEY` / `MEMSERVE_ADMIN_KEY` /
`MEMSERVE_CALLER_KEY`（后者仅在 toml 恰有 1 个 caller Key 时生效，多 caller 场景设置它会拒绝启动）。

两条部署路径的完整步骤、挂载策略、资源限制与配置项表见
**[docs/09-release/部署说明.md](docs/09-release/部署说明.md)**；
配置逐项说明见 **[docs/09-release/配置参考.md](docs/09-release/配置参考.md)**（从 memserve.toml.example 生成）；
备份 / 向量重建 / 镜像 tag 规范见 **[docs/09-release/运维手册.md](docs/09-release/运维手册.md)**。

## 三端接入示例

### HTTP（Bearer Key 鉴权）

```bash
# 受理对话（异步提取，返回 task_id）
curl -X POST http://127.0.0.1:8000/v1/add \
  -H "Authorization: Bearer <caller-key>" -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","text":"我以后喝咖啡只喝耶加雪菲"}],"user_id":"u1","agent_id":"a1"}'

# 混合检索（向量 + 关键词双通道）
curl "http://127.0.0.1:8000/v1/search?query=咖啡偏好&user_id=u1&agent_id=a1&top_k=10" \
  -H "Authorization: Bearer <caller-key>"
```

### Python SDK（仅依赖 httpx，`pip install memserve[sdk]`）

```python
from memserve.adapters.sdk import MemServeClient

client = MemServeClient("http://127.0.0.1:8000", "<caller-key>")
task = client.add([{"role": "user", "text": "我以后喝咖啡只喝耶加雪菲"}],
                  user_id="u1", agent_id="a1")          # → {task_id, status:"accepted"}
hits = client.search("咖啡偏好", user_id="u1", agent_id="a1", top_k=10)
core = client.get_core(user_id="u1", agent_id="a1")     # 核心记忆包（token 预算内）
```

### MCP（双传输，5 工具：add / search / get_core / forget / task_status）

- streamable HTTP：`http://127.0.0.1:8000/mcp`（与 FastAPI 同进程挂载，V5 验证 5/5 工具）；
  跨机访问需显式配置 transport_security（mcp 2.x 默认 DNS rebinding 防护，见 V5 报告）。
- stdio：`memserve mcp-stdio` 由 MCP 客户端拉起（薄代理，要求主服务已运行）。

管理控制台：`http://127.0.0.1:8000/`（admin Key 登录；记忆六维筛选 / 冲突四要素 /
来源追溯 / 失败任务重跑，T4.1 容器实测 7/7 页面可操作）。

## 测试与评测（真实数字，出处可查）

| 项 | 结果 | 出处 |
|---|---|---|
| AC 总账 | T5.6 时点 **102/102 通过**（需说明 2 项）；**T7.1 后 AC-022-1 据实未通过**（C−B=0 触发强制归因，关合并对照证伪归因假设，见下） | docs/06-verify/T5.6-AC总账.md（快照）/ docs/eval/report.md（现态） |
| 全量 pytest | **772 passed / 0 failed**（78.03s） | docs/06-verify/T6.3-发布验收.md |
| 三组评测（55 用例 × 3 组 = 165 格，rubric 统一 v3，RC-15 校准 3） | A 无记忆基线 **11/55 = 20.00%**；B 有记忆无治理 **54/55 = 98.18%**；C 有记忆+治理 **54/55 = 98.18%**；B−A **+0.7818**，**C−B = 0.0000**（B 经 T7.1 死开关修复后重跑、A/C judge-only 重判统一 v3、RC-15 人工核定；旧 C−B=+0.0182 作废。**AC-022-1 据实未通过**：关合并对照证伪「合并致 C−B≤0」假设（C′ 52/55 < C 54/55），并发现裁决误报新缺陷，见 report.md OBS-11~15） | docs/eval/report.md:8,14-16 |
| 压测（AC-016-3，容器内同源执行） | 10000 条 / 600s / 5 QPS：3000 请求全成功，**5xx = 0**，P50 147.17ms / **P95 218.11ms** / P99 284.76ms，无崩溃 | scripts/verify/results/T5.6.json |
| 真实链复验（AC-002-2） | add → 可检索 **1.305s**（阈值 30s），真实 LLM | scripts/verify/results/T5.6-ac002-2-recheck.json |
| 提取门禁（AC-027-1，双口径） | 机器判定 13/20 = 65.00%（未过）；人工确认 19/20 = 95.00%（达标，最终通过口径） | docs/eval/report.md:50,55 |

解读注意：B−A 中含 A 组回答风格差异的成分（OBS-1），不应全部解读为记忆能力差异
（docs/eval/report.md:25）。

**为什么 C−B = 0.0000（治理净收益测不出）**：两条独立证据指向同一结论——
其一（OBS-12），回答模型能从检索到的原文自行推理出事实更新，不依赖系统的裁决结果：
12 条冲突用例里，关闭裁决的 B 组对了 11 条，治理机制只在 CU-05（原文无显式否定标记）
这一边缘用例上显形；其二（OBS-15），为归因跑的关合并对照（C′，merge_threshold=1.0）
得 52/55，反而低于 C 的 54/55（关闭机制后 C−B = −0.0364 < 0），**证伪了「合并吞事实
导致 C−B≤0」的归因假设**，并暴露出裁决误报新缺陷（OBS-14）。因此 C−B=0 不是「治理
恰好无用」的干净结论，而是「当前用例集对治理不敏感 + 单次运行噪声主导」的叠加；
AC-022-1 要求的「关闭某机制可改善 C−B」的归因无法诚实给出，**门禁据实保持未通过**。
详见 docs/eval/report.md OBS-12/14/15 与 docs/eval/observations.md。

## 已知局限（如实列出，不藏缺陷）

1. **裁决门禁零余量**（L-1，report.md:92）：AC-027-2 裁决 8/10 = 0.80，阈值恰为 0.80，
   余量 +0.00；跨次运行可能因 LLM 输出波动翻转。
2. **程序判定上限受制约**（L-2，report.md:94）：提取门禁程序判定 13/20 = 0.65，
   uncertain 6/20 为同义改写致要点词不连续；达标依赖人工确认口径（19/20 = 0.95），
   判定方式待重设计。
3. **合并吞事实**（OBS-2，report.md:68-69）：高相似记忆合并后 content 只保留一方，
   另一方进 content_history，search 只返回 content，回答模型看不到被合并的事实而答
   「无记录」。属真实系统缺陷，非 judge 缺陷；当前失分格 XR-10/C（T7.1 重跑前还有
   XR-06/B、XR-10/B，重跑后因提取非确定性转对，机制未修复）。
4. **空泛通过风险**（L-3，report.md:96）：setup 步骤失败会让「不应答出」类用例无记忆
   可答而被判对；已用 setup_flags 标记控制（本次 0/165 格带标记），需持续监控。
5. **统计效力不足**（L-7，report.md:104）：165 格单次运行、无置信区间，个位数格差与 0
   统计不可区分；用户裁决不补重复运行，提升分辨力需扩充 CU-05 型冲突用例（另议）。
   rubric 已统一 v3（原 L-5 混用经 judge-only 重判关闭，审计留痕）。
6. **治理价值在当前用例集上测不出**（OBS-12）：回答模型能从原文自行推理更新，
   12 条冲突用例无裁决的 B 组对 11 条；C−B=0 触发 AC-022-1 强制归因。
7. **AC-022-1 据实未通过**（OBS-15）：关合并对照 C′（merge_threshold=1.0）52/55 < C 54/55，
   关闭合并未改善 C−B（without=−0.0364 < with=0），「合并致 C−B≤0」假设被证伪；
   无法诚实指向「关闭某机制改善 C−B」的归因，门禁保持未通过（用户裁决据实呈现）。
8. **裁决误报**（OBS-14，关合并对照库直读实锤）：非矛盾记忆被 judge 误判矛盾而 superseded
   （「技术总监面试」被「HR 面试」替换、「中文 commit」被「开源英文」替换），事实丢失。
   与 OBS-4（漏报）镜像的精度缺陷，另立任务。
9. **judge 否定豁免误用**（OBS-13）：RC-15 四份回答逐字相同，v3 judge 两格误判；
   已经校准 3 人工核定为 correct（用户裁决，manual_override 审计留痕，B/C 各 54/55）。

## 目录结构

```
memserve/            服务本体
  adapters/          三端适配：http_app/http_routes、mcp_server/mcp_stdio、sdk、auth
  ingest/            受理与幂等（M03）
  llm/               模型网关：OpenAI 兼容单接入面 + mock（M05）
  memory/            提取/路由/打分/清理等记忆流水线
  retrieval/         混合检索（M12）
  runtime/           配置/存储/迁移/队列/时钟/bootstrap
  eval/              离线评测与压测工具链（bench/ac_summary 等）
console/             管理控制台静态页面
scripts/             ops（向量重建）/ verify（验收脚本与结果）/ sql（schema 导出）
tests/               unit / integration / ac（AC 映射元测试）
docs/                02-design 设计 / 04-api 契约 / 05-plan 计划 / 06-verify 验收
                     07-code-map 代码地图 / 08-tasks 任务 / 09-release 发布文档 / eval 评测
```

## 文档索引

- 需求与设计：`docs/02-design/`（00- 前缀为冻结需求输入）
- API 契约真相源：`docs/04-api/openapi.yaml`（OpenAPI 3.1.0）
- 发布文档：`docs/09-release/`（部署说明 / 配置参考 / 运维手册）
- 验收与评测证据：`docs/06-verify/`、`docs/eval/`、`scripts/verify/results/`
- 项目规则：`docs/rules/`（database_rules.md / api_rules.md）