# MemServe 开发者控制台（T4.1 · 真实 API 版）

依据 `docs/02-design/00-需求文档.md` v1.6（冻结版）REQ-013 / AC-013-1~5 实现。
本目录由设计期交互原型迁移而来（原型 README 并入本文件）；**mock 数据层已删除**，
全部数据来自真实管理员 API（相对路径、同源、无 CORS）。

## 打开方式

服务启动后访问 `http://<host>:8000/`（FastAPI StaticFiles 伺服，`memserve serve` 或
`docker compose up`）。登录输入**部署配置的管理员 Key**（`memserve.toml [[keys]] role=admin`），
经 `GET /admin/whoami` 真实校验（AC-013-4：无 Key / 错 Key 401）。

## 技术约束（延续原型评审口径）

- 纯 HTML + CSS + JS，无 React / Vue / Tailwind / 打包工具 / 外部 CDN / 外部字体
- 普通 `<script src="...">` 加载，无 ES module
- API 调用一律相对路径（`/admin/...`、`/v1/...`），不硬编码任何域名/端口
- Key 仅存 `sessionStorage`（禁 localStorage）；每请求 `Authorization: Bearer`；
  Key 不出现在 URL 参数；401 → 清空并跳回登录页；侧栏 Key 脱敏展示
- 每页三态：加载态 / 空态 / 错误态（错误展示后端 `code` + `message`）

## 页面 ↔ AC ↔ 端点映射

| 页面 | 功能 | 端点（触发动作） | AC |
|---|---|---|---|
| index.html | 登录校验 | GET /admin/whoami（提交 Key） | 013-4 |
| memories.html | 六维筛选 + 分页 20 | GET /admin/namespaces（候选）；GET /admin/memories（筛选/翻页） | 013-1/2 |
| memory-detail.html | 16 字段详情 / 编辑 / 删除 / 恢复 | GET /admin/memories/{id}；PATCH（保存）；DELETE（软删）；POST .../restore | 013-1、014-2、009-3、007-3/4 |
| source.html | 溯源三分支 | GET /admin/memories/{id}/source + GET /admin/memories/{id}（content） | 013-3、024-3/4/6、003-4 |
| conflicts.html | 冲突链时间线 + 四要素 | GET /admin/memories?state=superseded（入口列表）；GET /admin/memories/{id}/conflicts；逐节点 GET 详情 | 013-5、006-2 |
| tasks-failed.html | 失败任务 + 重跑 | GET /admin/tasks?status=failed；POST /admin/tasks/{id}/rerun | 013-1、005-4/5 |
| task-query.html | 7 字段查询 / 404 | GET /v1/tasks/{id}；GET /admin/tasks（示例 chips） | 026-1/2/3 |

## 与原型的数据源差异（T4.1 改造记录，详见代码地图 §0）

- 时间戳：原型 ISO 字符串 → API Unix 毫秒（页面本地时间格式化）
- 冲突链左栏：原型全局链常量 → superseded 记忆真实入口（无全局链枚举端点）
- user/agent 筛选：原型下拉（mock 全集）→ 文本精确匹配（无 distinct 端点）
- tag 筛选：原型包含匹配 → 契约单标签精确匹配（04 §2.2）
- 任务查询页「隔离维度」具体值：7 字段响应不含 ns/user/agent → 移除具体值保留口径说明
- 示例 chips：mock 任务 ID → /admin/tasks 真实最近任务
- 编辑 / 删除 / 恢复 / 重跑：原型内存态演示 → 真实持久化操作

## 可点通的核心路径（与原型一致）

1. 登录 → 记忆列表 → 点击行 → 详情 → 溯源 / 冲突链时间线
2. 冲突链入口 → 时间线节点卡片 → 详情 → 溯源（裁决依据原文）
3. 失败任务 → 重跑（真实 requeue）；task_id 链接 → 任务查询
4. 任务查询 → 真实任务 chips 一键查询；不存在示例 → 404 错误态
5. 详情 → source_task_id 链接 → 任务查询（记忆 → 任务取文路径）