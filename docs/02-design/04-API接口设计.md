# 04 · API 接口设计

| 项 | 内容 |
|---|---|
| 阶段 | 项目设计第四阶段：接口契约设计（不写实现代码） |
| 依据 | docs/02-design/00-需求文档.md v1.6（冻结）REQ-001/002/005~019/023/024/026；docs/02-design/01-功能模块梳理.md §3；02-整体架构设计.md（FastAPI / MCP 双传输 / 三端对等）；03-数据库设计.md（冻结字段字典）；docs/rules/api_rules.md（§6 项目特异性约束优先，§6.11 锁定 OpenAPI 3.1.0）；prototype/（7 页面） |
| 契约真相源 | `docs/04-api/openapi.yaml`（OpenAPI 3.1.0，JSON Schema 2020-12）；本文为说明与映射，契约细节以 yaml 为准；实施期 FastAPI 导出与 yaml 一致性比对，禁止只改其一 |
| 硬约束 | 时间一律 integer（Unix 毫秒 UTC）；业务 ID 一律 ULID（26 字符）；成功 `{data, request_id}` / 失败 `{error:{code,message,retryable}, request_id}`；权限按 `/admin/*` 与 `/v1/*` 前缀划分；三端业务字段对等；可空用 `type: [<type>, "null"]`，禁 nullable / 布尔 exclusive* / 单数 example |
| 状态 | **已评审通过 · 2026-12-04**：D-A 系列 10 项设计决定全部同意，D-A6/D-A11/D-A12 按审核意见锐化；Q-A1/Q-A2 裁决见 §5.2；2026-12-04 设计评审修正：§1.3 规则引用更正为 database_rules §6.4、§2.17 task_status 别名标注、§1.2 rate_limited 预留码澄清；R4/R5 裁决落地：可配置上限移出契约硬校验（§6）、path ID 格式非法 400 且 message 指出期望格式（§1.2，openapi 10 端点补 400 声明）（见 docs/02-design/05-设计方案评审.md §5.2） |
| 验证记录 | openapi-spec-validator（3.1）校验通过；§6.11 禁用法扫描 0 处；20 operations 全部有 operationId（2026-12-04） |

---

## 1. 全局约定

### 1.1 路径前缀与角色

| 前缀 | 角色 | 说明 |
|---|---|---|
| `/v1/*` | 调用方 Key + 管理员 Key | 核心操作、用户维度 API、任务查询。调用方受 namespace 绑定 / user 作用域 / state 过滤限制；管理员 Key 全接口可用（AC-017-1） |
| `/admin/*` | 仅管理员 Key | 管理端治理面（编辑/删除/恢复/冲突链/溯源/任务列表/重跑）。调用方 Key 访问一律 403（AC-017-1；api_rules §6.3 范围澄清：核心单条删除与用户维度 API 不在此列） |

鉴权：`Authorization: Bearer <key>`；无 Key / 伪造 / 已停用 → 401（AC-017-2）。任何响应不回显完整 Key，日志脱敏（api_rules §6.9）。

### 1.2 响应体与错误码

成功：`{ "data": <业务数据>, "request_id": "..." }`；失败：`{ "error": { "code", "message", "retryable" }, "request_id": "..." }`。request_id 与日志一致（api_rules §6.2）。

| code | HTTP | retryable | 触发场景 |
|---|---|---|---|
| invalid_argument | 400 | false | 参数校验失败（messages 越界 / top_k 越界 / user_id 超长 / 白名单外字段 / 枚举外取值 / **path 业务 ID 格式非法（非 ULID）**——message 必须指出期望格式，如「memory_id 应为 26 字符 ULID」，R5 裁决 2026-12-04）；可配置上限超限由服务层按 M16 部署配置判定（R4 裁决） |
| unauthorized | 401 | false | 无 Key / 伪造 / 已停用（AC-017-2） |
| forbidden | 403 | false | 调用方访问 /admin/*（AC-017-1）；namespace 不一致（AC-018-1，无副作用）；调用方显式传 state（AC-010-5，message 含「state 过滤仅管理员 Key 可用」） |
| not_found | 404 | false | 资源不存在；不在调用方作用域内（跨 namespace 任务 AC-026-3、跨 user 记忆 AC-014-3 一律 404，不泄露存在性） |
| invalid_state | 409 | false | 动作×状态矩阵不允许（AC-007-2/4）；非 failed 重跑；非 active 编辑（设计默认 D-A3） |
| rate_limited | 429 | true | 限流（**预留码**：需求未定义限流功能，本版不实现限流中间件；429 仅在 add/search 声明为契约预留，其余端点不声明——2026-12-04 设计评审澄清） |
| internal | 500 | true | 服务端错误（5xx 口径，api_rules §6.7） |

retryable 口径与任务重试分流一致（超时/429/5xx → true；400/401/403/404/409 → false）。

### 1.3 字段与类型对齐（03-数据库设计字段字典）

- 时间字段全部 integer（Unix 毫秒 UTC）：created_at / last_seen_at / state_changed_at / decided_at / next_retry_at / lease_expires_at / last_error_at / retain_until / expired_at。禁止 ISO8601 文本（api_rules §6.1）。
- 业务 ID 全部 ULID string（26 字符，pattern `^[0-9A-HJKMNP-TV-Z]{26}$`）：memory_id / task_id / record_id / source_task_id / session_id / supersedes / superseded_by / new_memory_id / old_memory_id。内部自增 id 不出现在任何接口（规则 §4.6/4.7）。
- 枚举与 DB CHECK 完全一致：type 3 值 / state 4 值 / status 4 值 / error_type 5 存储码（中文展示映射由前端做，接口返回存储码）。
- 可空字段用 `type: [<type>, "null"]`：snippet / expired_at / conflict_ref / next_retry_at / lease_expires_at / last_error_at / error_type / retain_until / messages（溯源过期时）。
- importance / score：number，[0,1]（与 DB CHECK 一致）；禁止等值比较，测试用容差（database_rules §6.4）。score 语义分量 = (cos+1)/2 仿射归一（R2 裁决，见 01 M11；已知区分度压缩后果与「改映射属契约变更」约束同处记录）。
- messages 结构 `[{role: user|assistant, text: string}]`（03 §2.7 / D-10）；source_ref / conflict_ref JSON 结构与 03 §2.7 逐字段一致。

### 1.4 作用域与分页

- 调用方 Key：namespace 省略取绑定值（AC-018-2），传入不一致 → 403 且零副作用（AC-018-1）；user_id / agent_id 必填（作用域强制，AC-016-4 / AC-019-2）；user_id 不校验真实性，非空 ≤128（默认可配，AC-019-1）。
- 管理员 Key：可指定任一已声明 namespace（AC-018-3）；治理列表 namespace 省略 = 全部已声明（D-A11）。
- 分页：page（1 起，默认 1）+ page_size（默认 20 可配，上限 100 设计护栏 D-A5）；响应 pagination `{page, page_size, total}`。列表默认 created_at 降序。
- **state 参数非对称（D-A11 锐化）**：`/v1/*` 省略 = 默认仅 active，调用方显式传值 = 403（管理员显式传值 = 过滤）；`/admin/memories` 省略 = 不过滤（返回四态），显式传值 = 过滤。非对称已写入 openapi 两处参数 description，实现时不得统一成「都不过滤」或「都默认 active」。

---

## 2. 端点明细（20 个）

参数表列：名称 / 类型 / 必填 / 默认值 / 校验。完整 schema 见 openapi.yaml；本节列业务规则与 AC。

### 2.1 POST /v1/add — 提交对话（core）

角色：调用方 + 管理员。请求体（AddRequest）：

| 参数 | 类型 | 必填 | 默认 | 校验 |
|---|---|---|---|---|
| messages | array[Message] | 是 | — | 1..100 条（上限默认值，可配置；契约不硬校验，服务层按 M16 配置校验，R4）；role ∈ user/assistant |
| user_id | string | 是 | — | 非空，≤128（默认可配） |
| agent_id | string | 是 | — | 非空 |
| namespace | string | 否 | Key 绑定值 | 已声明值；调用方不一致 → 403 |
| idempotency_key | string | 否 | — | 非空；放请求体不放 URL |

响应 data：`{task_id: ULID, status: "accepted"}`。
业务规则：受理 ≤500ms（AC-002-1）；幂等键 7d 保留期内同 key 返回首次结果（AC-023-1/4）；content_hash 24h 窗口去重，作用域 ns+user+agent（AC-023-2/3）；同时命中以幂等键为准；namespace 403 零副作用（AC-018-1）。
AC：001-1、001-3、002-1、002-3、018-1、018-2、019-1、023-1~4。（002-2 ≤30s 可检索为整链集成性质，入口在本端点，验证归集成。）

### 2.2 GET /v1/search — 混合检索（core）

角色：调用方 + 管理员。查询参数：

| 参数 | 类型 | 必填 | 默认 | 校验 |
|---|---|---|---|---|
| query | string | 是 | — | 非空 |
| user_id / agent_id | string | 是 | — | 作用域强制 |
| namespace | string | 否 | Key 绑定值 | 同上 |
| top_k | integer | 否 | 10 | 1..50（默认范围，可配置），越界 400（服务层按 M16 配置校验，R4） |
| type | enum | 否 | — | 3 枚举 |
| tag | string | 否 | — | 单标签精确匹配 |
| state | enum | 否 | 仅 active | **仅管理员显式传参生效**；调用方显式传 → 403 + 说明文案 |

响应 data：`{results: [SearchResultItem×6字段], degraded: bool}`。
业务规则：综合分降序（AC-010-1）；6 字段三端对等（AC-010-2 / AC-001-8）；默认仅 active、superseded 不出现（AC-006-3）；精确关键词命中（AC-010-3）；五维过滤（AC-010-4）；降级标注不粘滞（AC-012-1~3）；软删立即不可见（AC-009-3）；跨 ns/user 可见数 0（AC-016-4 / AC-019-2）。
AC：001-1、001-8、006-3、009-3、010-1~5、012-1~3、015-2、016-4、019-2。

### 2.3 GET /v1/get_core — 核心记忆包（core）

角色：调用方 + 管理员。参数：user_id、agent_id 必填；namespace 可选。
响应 data：`{memories: [CoreMemoryItem], token_count: int}`；条目字段 memory_id/content/type/importance/source_ref（设计补充 D-A1）。
业务规则：active 身份/偏好全量 + importance≥0.7（默认可配）背景；conclusion 与非 active 不出现（AC-011-2）；实例 tokenizer ≤2000 token（默认可配），超预算 importance 降序截断（AC-011-1）；空库 200 空包（AC-011-3）。
AC：001-1、006-3、011-1~3、016-4、019-2。

### 2.4 DELETE /v1/memories/{memory_id} — 核心单条删除（core）

角色：调用方 + 管理员。参数：memory_id（path，ULID）；user_id、agent_id（query 必填）；namespace 可选。
响应 data：MemoryDetail（state=deleted）。
业务规则：软删，仅 active → deleted，其余状态 409（AC-007-2）；默认检索立即不可见（AC-009-3）；7d 期满物理删除（REQ-009，M14）；跨作用域 404。MCP forget 的 memory_id 分支映射本操作。
**三个删除端点并列（D-A6 锐化）**——行为走同一 M10 实现，权限边界不同，实现时不得合并：本端点 = **核心删除**（REQ-001 三端对等；调用方限 Key 绑定 namespace + 传入 user_id/agent_id 作用域，管理员可指定任一已声明作用域）；DELETE /v1/users/{user_id}/memories/{memory_id} = **用户维度删除**（REQ-014，代调 path user_id，见 §2.9）；DELETE /admin/memories/{memory_id} = **治理删除**（仅管理员，任意记忆，调用方 403，见 §2.15）。
AC：001-1、007-2、009-3、019-2。

### 2.5 GET /v1/tasks/{task_id} — 任务状态查询（task）

角色：调用方 + 管理员（MCP task_status 工具映射，三端可用）。参数：task_id（path，ULID）。
响应 data：**恰 7 字段** status / retry_count / next_retry_at / error_type / created_at / lease_expires_at / last_error_at（AC-026-1）。
业务规则：不存在 404（AC-026-2）；调用方跨 namespace 404（AC-026-3）；管理员不受 namespace 限制；重试期间始终可查（AC-002-4）；退避间隔经 last_error_at/next_retry_at 推算（AC-005-2 读取面）；租约经 lease_expires_at 判定（AC-005-6 读取面）。
AC：001-2（第 5 工具）、002-4、005-2（读取面）、005-6（读取面）、026-1~3。

### 2.6 GET /v1/users/{user_id}/memories — 用户维度列表（user）

角色：调用方（代调）+ 管理员。参数：user_id（path）；namespace / agent_id / type / tag / state（仅管理员）/ page / page_size 可选。
响应 data：`{items: [MemorySummary], pagination}`。
业务规则：默认仅 active；调用方显式 state → 403；跨 user 条数 0（AC-014-3 / AC-019-2）；标签修改后 ≤1 请求命中（AC-015-2）。
AC：014-1、014-3、015-2、016-4、019-2。

### 2.7 GET /v1/users/{user_id}/memories/{memory_id} — 用户维度单条获取（user）

角色：调用方 + 管理员。参数：user_id、memory_id（path）；namespace 可选。
响应 data：MemoryDetail（2.1 全字段，与管理员明细同构，D-A2）。跨 user / 不存在 404（AC-014-3）。
AC：014-1、014-3。

### 2.8 PATCH /v1/users/{user_id}/memories/{memory_id} — 用户维度编辑（user）

角色：调用方 + 管理员。请求体（EditRequest）：content（string 非空）/ importance（number [0,1]）/ tags（array[string]，整体替换），**至少 1 个、白名单外字段 400**（additionalProperties: false）。
响应 data：MemoryDetail（编辑后）。
业务规则：state 变化次数 0（AC-014-2）；默认仅 active 可编辑，其余 409（D-A3）；跨 user 404。
AC：014-1、014-2、015-2。

### 2.9 DELETE /v1/users/{user_id}/memories/{memory_id} — 用户维度删除（user）

角色：调用方 + 管理员。响应 data：MemoryDetail（state=deleted）。
业务规则：M10 矩阵仅 active → deleted，其余 409；软删立即不可见（AC-009-3）；跨 user 404。
**三个删除端点并列（D-A6 锐化）**：本端点 = **用户维度删除**（REQ-014，调用方 Key 代调传 path user_id，限 Key 绑定 namespace）；DELETE /v1/memories/{memory_id} = **核心删除**（REQ-001 三端对等，user_id/agent_id query 作用域强制，见 §2.4）；DELETE /admin/memories/{memory_id} = **治理删除**（仅管理员，任意记忆，调用方 403，见 §2.15）。三者行为同一 M10 实现，权限边界不同，不得合并。
AC：007-2、009-3、014-1、014-3。

### 2.10 GET /admin/whoami — 管理员 Key 校验（admin）

角色：仅管理员（调用方 403）。无参数。响应 data：`{role: "admin"}`。
业务规则：控制台登录页校验入口（AC-013-4：错误 Key 401 / 正确 200）；设计补充端点（D-A4）。
AC：013-4、017-2。

### 2.11 GET /admin/namespaces — 已声明 namespace 列表（admin）

角色：仅管理员。无参数。响应 data：`{namespaces: [string]}`（部署配置声明，REQ-018）。
业务规则：只读；无运行时创建/删除（本版不做 #11）；控制台筛选选项来源（设计补充 D-A4）。
AC：013-2（支撑）、018-3（声明面）。

### 2.12 GET /admin/memories — 治理列表（admin）

角色：仅管理员。参数：namespace / user_id / agent_id / type / tag / state（全可选）+ page / page_size。
响应 data：`{items: [MemorySummary], pagination}`。
业务规则：六维筛选违规条数 0、分页默认 20（AC-013-2）；namespace 省略 = 全部已声明、state 省略 = 不过滤（治理面可见 4 态，D-A11）。
AC：013-1、013-2、017-1。

### 2.13 GET /admin/memories/{memory_id} — 单条明细（admin）

角色：仅管理员。参数：memory_id（path）。
响应 data：MemoryDetail = 2.1 全字段（含 content_history / tags / last_seen_at / source_task_id / conflict_ref）+ state_changed_at（Q3 决议，G13 设计层关闭）。不存在 404。
AC：013-1；Q3/G13。

### 2.14 PATCH /admin/memories/{memory_id} — 治理编辑（admin）

角色：仅管理员。请求体：EditRequest（同 2.8 白名单）。响应 data：MemoryDetail。
业务规则：白名单 content/importance/tags；state 不经编辑变更（流转走 restore/delete，M10 唯一入口）；默认仅 active 可编辑（D-A3）。
AC：013-1、014-2（白名单语义）、017-1。

### 2.15 DELETE /admin/memories/{memory_id} — 治理删除（admin）

角色：仅管理员。响应 data：MemoryDetail（state=deleted）。
业务规则：矩阵仅 active → deleted，其余 409（AC-007-2）；软删立即不可见（AC-009-3）；7d 期满物理删除。
**三个删除端点并列（D-A6 锐化）**：本端点 = **治理删除**（仅管理员 Key，可删任意记忆，无 user/agent 作用域参数，调用方 403）；DELETE /v1/memories/{memory_id} = **核心删除**（REQ-001 三端对等，调用方作用域强制，见 §2.4）；DELETE /v1/users/{user_id}/memories/{memory_id} = **用户维度删除**（REQ-014 代调 path user_id，见 §2.9）。三者行为同一 M10 实现，权限边界不同，不得合并。
AC：007-2、009-3、013-1。

### 2.16 POST /admin/memories/{memory_id}/restore — 恢复（admin）

角色：仅管理员。无请求体。响应 data：MemoryDetail（state=active）。
业务规则：superseded/archived → active（200）；active/deleted → 409 且 deleted 保持（AC-007-2/4）；恢复后默认 search 可命中（AC-007-3）；向量/FTS 从未删除，零重建（03 §3.3）。
AC：007-2、007-3、007-4、013-1。

### 2.17 GET /admin/memories/{memory_id}/source — 来源追溯（admin）

角色：仅管理员。响应 data（SourceData）：`{memory_id, source_ref, source_task_id, task_status, retain_until, messages: [Message]|null, expired: bool}`。task_status 为来源任务 tasks.status 的溯源视图别名（枚举同 TaskState，避免与记忆字段混淆）。
业务规则：取文路径「记忆 → source_task_id → messages」（AC-003-4）；保留期内返回原文（AC-013-3）；过期 messages=null + expired=true + resolvable=false，已过期原文返回条数 0（AC-024-4）；任务记录永久保留，source_task_id 始终可解析（AC-024-6）。
AC：003-4、013-3、024-4、024-6。

### 2.18 GET /admin/memories/{memory_id}/conflicts — 冲突链审查（admin）

角色：仅管理员。响应 data（ConflictChainData）：`{memory_id, records: [ConflictRecord], related_memories: [RelatedMemory]}`。
业务规则：每条记录四要素齐全（AC-006-2）；records 按 decided_at 升序（时间线）；已物理清理节点 purged=true、state/content=null（冲突链永久保留，03 D-4）；无冲突返回空数组；合并不产生记录（AC-004-3）。
AC：006-2、013-5。

### 2.19 GET /admin/tasks — 任务列表（admin）

角色：仅管理员。参数：status / namespace / user_id / agent_id（可选）+ page / page_size。
响应 data：`{items: [TaskSummary], pagination}`（不含 messages 原文）。
业务规则：失败任务页传 status=failed（AC-005-4 前置列表）；created_at 降序；任务记录永久保留（REQ-024）。
AC：005-4（支撑）、013-1。

### 2.20 POST /admin/tasks/{task_id}/rerun — 失败任务重跑（admin）

角色：仅管理员。无请求体。响应 data：`{task_id, status: "pending"}`。
业务规则：仅 failed 可重跑，非 failed 409；requeue 后最终到达终态（AC-005-4）；重跑成功 retain_until 按 90d 重算（AC-024-5）；**原文已清理（保留期已过，messages=null）的 failed 任务重跑 → 409 invalid_state**，message 必须给可操作提示（Q-A2 已裁决）：「原文已清理（保留期已过），无法重跑；如需重新提交本次对话，请调用 POST /v1/add」。
AC：005-4、024-5。

---

## 3. 三端对照表（HTTP 端点 → MCP 工具 → SDK 方法）

MCP 五工具（REQ-001 / AC-001-2，双传输 stdio + streamable HTTP 各 5/5，AC-001-7）；MCP Key 来自环境变量/启动配置，namespace 固定绑定，工具入参不含 namespace / state。SDK 为 HTTP 的 httpx 薄封装（02 §3），方法与端点一一对应。**MCP 与 SDK 是映射层，业务字段不得增删（api_rules §6.8）。**

| HTTP 端点 | MCP 工具 | SDK 方法 | 对等说明 |
|---|---|---|---|
| POST /v1/add | add(messages, user_id, agent_id, idempotency_key?) | add(...) | 受理响应 task_id + status=accepted 三端一致（AC-001-3） |
| GET /v1/search | search(query, user_id, agent_id, top_k?, type?, tag?) | search(...) | 6 字段 + degraded 三端一致（AC-001-8）；MCP 无 state 入参（调用方边界） |
| GET /v1/get_core | get_core(user_id, agent_id) | get_core(...) | 核心包字段一致 |
| DELETE /v1/memories/{memory_id} | forget(memory_id=..., user_id, agent_id) | delete(memory_id, ...) | 核心单条删除对等（AC-001-1） |
| （无公共 HTTP 端点） | forget(fragment=..., user_id, agent_id) | —（无对应方法） | **MCP 独有**：原文片段字面子串匹配（Q1 决议），经 M10 编排 / M17 原语；0 命中 → not_found；1 命中 → 删除并返回被删记忆；≥2 命中 → 不删除，返回候选列表 `{action:"candidates", candidates:[{memory_id, content}]}`（AC-001-6，D-A7）。工具描述须写明三点（01 Q1）：不支持语义匹配 / 匹配不到 404 / 建议先 search 拿 memory_id |
| GET /v1/tasks/{task_id} | task_status(task_id) | task_status(task_id) | 7 字段三端一致（AC-026-1） |
| GET /v1/users/{user_id}/memories | —（治理/用户维度不暴露 MCP） | list_user_memories(...) | REQ-001 对等边界：仅 HTTP/SDK |
| GET /v1/users/{user_id}/memories/{memory_id} | — | get_user_memory(...) | 同上 |
| PATCH /v1/users/{user_id}/memories/{memory_id} | — | edit_user_memory(...) | 同上 |
| DELETE /v1/users/{user_id}/memories/{memory_id} | — | delete_user_memory(...) | 同上 |
| GET /admin/whoami | — | whoami() | 管理端仅 HTTP/SDK/控制台 |
| GET /admin/namespaces | — | list_namespaces() | 同上 |
| GET /admin/memories | — | list_memories(...) | 同上 |
| GET /admin/memories/{memory_id} | — | get_memory(memory_id) | 同上 |
| PATCH /admin/memories/{memory_id} | — | edit_memory(memory_id, ...) | 同上 |
| DELETE /admin/memories/{memory_id} | — | delete_memory(memory_id) | 同上 |
| POST /admin/memories/{memory_id}/restore | — | restore_memory(memory_id) | 同上 |
| GET /admin/memories/{memory_id}/source | — | get_memory_source(memory_id) | 同上 |
| GET /admin/memories/{memory_id}/conflicts | — | get_memory_conflicts(memory_id) | 同上 |
| GET /admin/tasks | — | list_tasks(...) | 同上 |
| POST /admin/tasks/{task_id}/rerun | — | rerun_task(task_id) | 同上 |

MCP 工具数自检：add / search / get_core / forget / task_status = 5，治理类 0（AC-001-2）。stdio 薄代理转发到同一服务内部调用面（02 D3），双传输工具集合一致（AC-001-7）。

**三个删除端点并列（D-A6 锐化）**——行为走同一 M10 实现，权限边界不同，实现时不得合并成一个：

| 端点 | 角色 | 权限边界 | 三端映射 |
|---|---|---|---|
| DELETE /v1/memories/{memory_id} | 调用方 + 管理员 | **核心删除**（REQ-001 三端对等）：调用方限 Key 绑定 namespace + 传入 user_id/agent_id 作用域（跨作用域 404）；管理员可指定任一已声明作用域 | MCP forget(memory_id) / SDK delete() |
| DELETE /v1/users/{user_id}/memories/{memory_id} | 调用方 + 管理员 | **用户维度删除**（REQ-014）：调用方代调传 path user_id，限 Key 绑定 namespace；跨 user 404 | 仅 SDK delete_user_memory()；MCP 不暴露 |
| DELETE /admin/memories/{memory_id} | 仅管理员 | **治理删除**（REQ-013/017）：任意记忆，无 user/agent 作用域参数；调用方 Key 403 | 仅 SDK delete_memory()；MCP 不暴露 |

---

## 4. 端点 → AC 映射汇总与覆盖率

### 4.1 映射表

| AC | 端点 / 覆盖面 |
|---|---|
| AC-001-1 | add / search / get_core / DELETE /v1/memories/{id} × 三端（§3） |
| AC-001-2 | §3 MCP 五工具自检（映射层） |
| AC-001-3 | POST /v1/add |
| AC-001-6 | MCP forget 片段分支（§3，MCP 独有） |
| AC-001-7 | MCP 双传输挂载（§3；架构 02 D3/V5） |
| AC-001-8 | GET /v1/search |
| AC-002-1 | POST /v1/add |
| AC-002-3 | POST /v1/add（messages 1..100） |
| AC-002-4 | GET /v1/tasks/{id}（重试期间可查） |
| AC-003-4 | GET /admin/memories/{id}/source |
| AC-005-2 | GET /v1/tasks/{id}（last_error_at / next_retry_at 读取面；行为主体 M04） |
| AC-005-4 | GET /admin/tasks + POST /admin/tasks/{id}/rerun |
| AC-005-6 | GET /v1/tasks/{id}（lease_expires_at 读取面；行为主体 M04） |
| AC-006-2 | GET /admin/memories/{id}/conflicts |
| AC-006-3 | GET /v1/search、GET /v1/get_core（默认过滤） |
| AC-007-2 | DELETE（core/admin/user 三面）+ POST restore |
| AC-007-3 | POST restore + GET /v1/search |
| AC-007-4 | POST restore（deleted → 409） |
| AC-009-3 | DELETE（三面）+ GET /v1/search（即时不可见） |
| AC-010-1~5 | GET /v1/search |
| AC-011-1~3 | GET /v1/get_core |
| AC-012-1~3 | GET /v1/search（degraded） |
| AC-013-1 | admin 端点集（2.10~2.20 覆盖 7 功能） |
| AC-013-2 | GET /admin/memories（+ /admin/namespaces 选项来源） |
| AC-013-3 | GET /admin/memories/{id}/source |
| AC-013-4 | GET /admin/whoami |
| AC-013-5 | GET /admin/memories/{id}/conflicts |
| AC-014-1 | 用户维度 4 端点（2.6~2.9） |
| AC-014-2 | PATCH 用户维度 / PATCH admin（白名单） |
| AC-014-3 | 用户维度 4 端点（跨 user 404/空） |
| AC-015-2 | PATCH（标签修改）+ search / 列表（tag 过滤） |
| AC-016-4 | 全部读端点（namespace 强制） |
| AC-017-1 | 前缀规则（/admin/* 调用方 403）+ 管理员全接口 |
| AC-017-2 | 全部端点（401） |
| AC-018-1~3 | namespace 参数规则（全部带 namespace 端点） |
| AC-019-1 | add / 用户维度（user_id 校验） |
| AC-019-2 | 全部读端点（user 作用域强制） |
| AC-023-1~4 | POST /v1/add（幂等/去重） |
| AC-024-4 | GET /admin/memories/{id}/source |
| AC-024-5 | POST /admin/tasks/{id}/rerun |
| AC-024-6 | GET /admin/memories/{id}/source（source_task_id 永久可解析） |
| AC-026-1~3 | GET /v1/tasks/{id} |

### 4.2 覆盖率自检

- 接口层可验证 AC 集合 = **57 条**（上表全部）；端点/映射覆盖 = **57/57 = 100%**。
- 其中 3 条由 MCP 映射层覆盖（001-2 / 001-6 / 001-7，无对应公共 HTTP 端点属 REQ-001 对等边界）；005-2 / 005-6 为读取面支撑（重试/租约行为主体在 M04，接口提供判据字段）。
- 其余 45 条（102 − 57）为非接口层 AC：写入流水线 / 打分衰减 / 清理保留 / 并发 / 评测 / 集成 / 文档审查，归 01 文档对应模块，不在本阶段范围。
- 集成项 AC-002-2（≤30s 可检索）与 AC-016-3（压测）跨端点整链性质，入口 add/search 已覆盖，验证归集成（01 §5.2）。

---

## 5. 设计决定与待确认问题

### 5.1 设计决定（2026-12-04 全部审核通过；D-A6 / D-A11 / D-A12 按审核意见锐化）

| # | 决定 | 理由 |
|---|---|---|
| D-A1 | get_core 条目字段 = memory_id/content/type/importance/source_ref，包级 token_count | 需求未定义核心包字段；与 search 6 字段相比去掉 score（无 query 语义分）；token_count 供调用方验证预算 |
| D-A2 | 用户维度单条获取返回 2.1 全字段（与管理员明细同构） | Q3 遗留「调用方与管理员字段差异」本阶段裁决：本人记忆无权限差异，不做裁剪 |
| D-A3 | 编辑（用户维度 + 治理）默认仅 active 可执行，其余状态 409 | 需求矩阵只定义 restore/delete/物理清理；编辑×状态未定义，取最保守口径 |
| D-A4 | 补充 GET /admin/whoami 与 GET /admin/namespaces 两个只读端点 | 原型登录页（AC-013-4）与六维筛选选项来源必需；不新增业务功能（namespace 只读声明面） |
| D-A5 | page_size 上限 100（设计护栏） | 默认 20 可配（AC-013-2）；上限防一次拉全库，需求未定义，实施期可配 |
| D-A6（**锐化**） | **三个**删除端点并列：核心 DELETE /v1/memories/{id}（REQ-001 三端对等，调用方作用域强制）/ 用户维度 DELETE /v1/users/{uid}/memories/{id}（REQ-014 代调 path user_id）/ 治理 DELETE /admin/memories/{id}（仅管理员，任意记忆，调用方 403）。行为走同一 M10 实现，**权限边界不同，实现时不得合并成一个端点** | REQ-001 / REQ-014 / REQ-013 各自要求覆盖面；行为单一实现不重复规则；并列表见 §2.4 / §2.9 / §2.15 与 §3 |
| D-A7 | MCP forget 片段分支无公共 HTTP 端点；≥2 命中返回工具结果候选列表（非错误），0 命中 not_found | REQ-001 对等边界（片段 forget 仅 MCP）；AC-001-6 三分支语义 |
| D-A8 | search / get_core 用 GET，add 用 POST | 读无副作用（api_rules §2.3）；幂等键放请求体（§6.6） |
| D-A11（**锐化**） | 治理列表 namespace 省略 = 全部已声明。**state 参数非对称**：/v1/* 省略 = 默认仅 active、调用方显式传值 = 403（管理员显式传值 = 过滤）；/admin/memories 省略 = 不过滤（返回 active/superseded/archived/deleted 四态）、显式传值 = 过滤。非对称已写入 openapi 两处参数 description，**实现时不得统一成「都不过滤」或「都默认 active」** | 管理员治理面与调用方默认检索语义区分；AC-016-4 约束的是调用方读路径；治理面必须可见非 active（否则 restore/清理审计无从下手） |
| D-A12（**锐化**） | score 值域 [0,1]；**降级公式已定稿（G6 已关闭，T3.2，2026-12-04 用户裁决公式 B）**：score = importance×w2' + freshness×w3'，w2'=w2/(w2+w3)、w3'=w3/(w2+w3)（默认 0.3/0.2 → 0.6/0.4，和=1）；语义完全不参与（AC-012-1 语义不变性），关键词仅为召回门禁不参与加权；实现于 M11 scoring.degraded_score。**降级模式下 score 分量构成不同（缺语义相似项），不可与正常模式跨模式比较**；调用方用 score 做阈值过滤时降级期间结果会显著偏移；degraded 布尔标记用于告知调用方当前处于哪种模式。已写入 openapi 的 score / degraded 字段 description | 权重和 = 1（AC-008-4）；降级加权公式见左（G6 已关闭，落档 T3.2 代码地图）；跨模式比较警示防止调用方误用 |

### 5.2 已裁决问题（2026-12-04）

| # | 问题 | 裁决 | 落地 |
|---|---|---|---|
| **Q-A1** | 批量治理：REQ-001 / AC-017-1 提及但无行为级定义（无 AC、无原型页面、无字段契约） | **本版不设计批量端点**。理由：需求无行为级定义、无 AC、无原型，做了无法验收；403 判据已由 /admin/* 前缀规则覆盖 | 端点集合不含批量操作；如未来需要，先补行为定义再进契约变更 |
| **Q-A2** | 原文已清理（超 7d 保留期，messages=null）的 failed 任务重跑 | **409 invalid_state**，且 message 必须给可操作提示：「原文已清理（保留期已过），无法重跑；如需重新提交本次对话，请调用 POST /v1/add」。理由：用户遇到 409 需要知道下一步做什么，只返回「状态不允许」没有价值 | openapi.yaml rerun description 与 InvalidState 响应说明已写入该 message 要求；§2.20 同步 |

编号说明：D-A9 / D-A10 未占用——原拟这两号的问题即 Q-A1 / Q-A2，已转裁决记录；§5.1 设计决定共 10 项（D-A1~D-A8、D-A11、D-A12）。

---

## 6. 契约文件与实施期比对

- `docs/04-api/openapi.yaml`：OpenAPI 3.1.0（JSON Schema 2020-12），20 operations / 16 paths / 44 schemas / 7 错误码 / 7 公共错误响应。
- 语法锁定（api_rules §6.11）：可空一律 `type: [<type>, "null"]`；无 nullable / 布尔 exclusiveMinimum/exclusiveMaximum / 单数 example（已扫描 0 处）。
- 实施期：FastAPI 导出 OpenAPI 后与 yaml 做一致性比对（测试用例后续加），禁止只改其一；**可配置上限不在契约硬校验（R4 裁决 2026-12-04）**：messages maxItems / user_id maxLength / top_k maximum 硬上限已移除，保留 default，description 标注「默认值，可配置；实际上限由部署配置（M16）决定，超限由服务层返回 400」——这些上限是 33 项可配置参数，契约写死等于第二处硬编码，违反 AC-016-2；固定下限护栏（minItems / minLength / minimum = 1）与 page_size 上限 100（D-A5 设计护栏，非 33 项可配置参数）保留。实施期一致性比对以默认快照为基准，配置相关的校验上限不在比对范围。
- 本文与 yaml 的关系：本文说明业务规则 / 三端映射 / AC 覆盖；字段级契约以 yaml 为准。两者不一致时先修 yaml 再同步本文（真相源唯一）。

## 7. 运维端点（非业务面，T1.7 新增 2026-12-04）

部署健康检查用，**不走业务响应包络（§1.2）、不鉴权、不计入 20 个业务端点与 AC 覆盖率**；
FastAPI 注册时 `include_in_schema=False`，不进业务 OpenAPI 导出，不参与 §6 契约比对。

| 端点 | 语义 | 响应 |
|---|---|---|
| `GET /healthz` | 进程活着（不证明启动序列完成） | 200 `{"status":"ok","version":"<ver>","schema_version":1}` |
| `GET /readyz` | 启动序列（02 §2.4 步 1~5）完成才 200；启动中 503 | 200 `{"status":"ready","version":"<ver>","schema_version":1}`；503 `{"status":"starting"}` |

**部署健康检查必须用 `/readyz`**（compose healthcheck 已按此配置）；`/healthz` 仅作进程存活探针。
两者区分的原因：进程可能活着但启动校验未完成 / 失败残留，readyz 才代表可服务。