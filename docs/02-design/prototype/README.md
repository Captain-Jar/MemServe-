# MemServe 开发者控制台 · 交互原型

依据 `docs/02-design/00-需求文档.md` v1.6（冻结版）制作，**只做交互设计，不含服务端逻辑**。
范围：开发者 Web 控制台（管理员视角）一套界面；终端用户界面由接入方自建，不在本原型内（REQ-013 / 1.3）。

## 打开方式

双击 `index.html` 即可（file:// 协议，完全离线）。
登录演示 Key：`ms-admin-demo-2026`（无 Key / 错误 Key 提示 401）。

## 技术约束（已遵守）

- 纯 HTML + CSS + JS，无 React / Vue / Tailwind / 打包工具 / 外部 CDN / 外部字体
- 普通 `<script src="...">` 加载，无 ES module（无 `type="module"` / `import` / `export`）
- mock 数据全部为 JS 常量（`assets/mock-data.js`），无 fetch、无任何网络请求
- 编辑 / 删除 / 重跑不持久化：点击后给出提示（重跑为内存态变更，刷新还原）

## 页面 ↔ AC 映射

| 页面文件 | 功能 | 对应 AC / REQ |
|---|---|---|
| `index.html` | 登录页：管理员 Key 校验，错误/缺失提示 401 | AC-013-4（无 Key/错 Key 401，正确 Key 进入）；REQ-017 管理员 Key 鉴权 |
| `memories.html` | 记忆列表：namespace / user_id / agent_id / type / tag / state 六维筛选，分页 20 条/页 | AC-013-1（列表筛选）、AC-013-2（6 维筛选 + 默认分页 20） |
| `memory-detail.html` | 记忆详情：2.1 全字段展示；content / importance / tags 编辑（白名单）；删除（软删提示）、恢复动作提示 | AC-013-1（单条编辑/删除/恢复）、AC-014-2（编辑仅 3 类字段、不改 state）、AC-009-3（软删口径提示）、AC-007-3/4（恢复范围提示）；字段定义见 2.1 |
| `source.html` | 溯源视图：保留期内展示原文片段 + 会话原文高亮；resolvable=false 时仅展示「原文已过期」标记，不展示任何原文 | AC-013-3（溯源分保留期展示）、AC-024-3（过期保留引用信息）、AC-024-4（过期标记且不返回原文）、AC-003-4（取文路径） |
| `conflicts.html` | 冲突链审查：时间线展示「新替换旧」先后关系（含三跳链 Vue 2 → Svelte → Vue 3），裁决节点展示依据原文与裁决时间；下方附四要素明细表 | AC-013-5（冲突链审查 4 要素展示）、AC-006-2（四要素完整性）、REQ-006（全自动裁决） |
| `tasks-failed.html` | 失败任务列表：task_id / status / retry_count / last_error_at（+error_type / retain_until），重跑按钮 | AC-013-1（失败任务重跑）、AC-005-4（重跑入口与 requeue）、AC-005-5（原文保留 7 天供重跑，retain_until 列） |
| `task-query.html` | 任务状态查询：按 task_id 查询，展示 status / retry_count / next_retry_at / error_type / created_at / lease_expires_at / last_error_at 共 7 字段；不存在提示 404 | AC-026-1（7 字段）、AC-026-2（404）、REQ-026；AC-026-3（namespace 隔离）为服务端行为，页面仅展示隔离维度说明 |

共享导航：所有控制台页面左侧导航一致，当前页高亮；详情页 / 溯源页归属「记忆列表」高亮。

## 可点通的核心路径

1. 登录 → 记忆列表 → 点击行 → 记忆详情 → 「查看溯源视图」/「查看冲突链时间线」
2. 冲突链审查 → 时间线节点卡片 → 记忆详情 → 溯源（裁决依据原文）
3. 失败任务 → 「重跑」（内存态回退 pending + 提示）；task_id 链接 → 任务查询页
4. 任务查询 → 示例 chips 一键查询各状态任务（extracted / failed / running / pending / 404）
5. 记忆详情 → source_task_id 链接 → 任务查询页（记忆 → 任务的取文路径演示）

## mock 数据说明（`assets/mock-data.js`）

- 28 条记忆：覆盖 2 namespace × 2 user × 2 agent × 3 type × 4 state，含 content_history（合并历史）、conflict_ref、过期 source_ref（M-008）
- 2 条冲突链：CH-01 三跳（M-001 → M-014 → M-022）、CH-02 两跳（M-005 → M-018），共 3 条四要素冲突记录
- 任务：T-1001~T-1007 覆盖 extracted / failed（400、5xx 超限、内容违规）/ running（持租约）/ pending（退避中、待领取）；记忆来源任务自动补全为 extracted
- 登录 Key、namespace 列表均为常量；无任何运行时外部依赖

## 与真实实现的边界

原型中的 401/404/409、状态流转、重跑 requeue 均为**前端演示行为**；真实判定口径以需求文档 v1.6 的 AC 原文为准（如 AC-007-2 的动作×状态矩阵、AC-026 的接口 7 字段）。服务端逻辑、存储、LLM 调用不在本原型范围。
