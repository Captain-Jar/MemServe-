# MemServe

智能记忆服务：服务端内置 LLM 调用，负责记忆提取、重要性打分、冲突裁决；差异化价值在可治理的长期记忆——冲突裁决、遗忘、来源追溯。

> 状态：设计已评审通过，实施进行中。`Dockerfile` / `docker-compose.yml` / `memserve.toml.example` 等骨架文件在骨架阶段创建；本文描述的是已定死的目标运行方式（设计依据：`docs/02-design/02-整体架构设计.md` §1.1-13 / §5 D9）。

## 运行形态

- **主形态：Docker + docker compose**。开发、验证、生产统一同一个镜像（基准 `python:3.13-slim`）；容器内单进程单 worker，compose 仅本服务一个容器，不引入任何依赖服务（无 Postgres/Redis 等）。
- **可选形态：裸机 pip install + `memserve serve`**。给不愿装 Docker 的部署者，同时作为 AC-016-1「单命令启动」的独立证明。

外部依赖：OpenAI 兼容 LLM API 与 embedding API（部署者配置 Key），属网络依赖，不计入本地进程。

## 开发期运行方式（定死，见 02 §5 D9）

- `docker compose up` 为**唯一启动方式**；**.venv 不用于本项目开发**（避免容器/裸机双环境依赖漂移）。
- PyCharm 连接到容器内解释器，或用 `docker compose exec` 方式调试；pytest 等开发命令同样在容器内执行。
- 改代码只重启进程（`docker compose restart`），不重建镜像；只有 `pyproject.toml`（依赖）变更才重建（`docker compose up --build`）。

## 挂载策略（compose 定死）

| 内容 | 挂载方式 | 映射 |
|---|---|---|
| 源码 | bind mount | `./memserve:/app/memserve` |
| 前端 | bind mount | `./console:/app/console` |
| 配置 | bind mount（只读） | `./memserve.toml:/app/memserve.toml:ro` |
| 数据 | **named volume** | `memserve_data:/app/data` |

**理由**：Windows 上 bind mount 跨文件系统（NTFS → WSL2/VM），SQLite 的小 IO 会明显变慢且 WAL 可能异常；因此数据目录必须用命名卷（Docker 管理的本地文件系统），源码才用 bind mount。容器内 WAL 与命名卷行为由验证项 V7 实测确认（02 §1.2）。

## 资源限制

compose 中内存上限 **2g**（`mem_limit` / `deploy.resources.limits.memory`）。理由：开发机 16 GB 需同时运行 PyCharm、浏览器、Claude Code；服务内存泄漏时容器被 OOM kill 而非拖垮 Windows。

## 裸机可选形态

```bash
pip install .          # server 全量依赖
memserve serve         # 单命令启动：先回收 running 任务，后开始监听
```

`memserve mcp-stdio` 由 MCP 客户端拉起（薄代理，要求主服务已在运行，否则明确报错退出）。OS 级服务注册（Windows NSSM/WinSW、Linux systemd）仅文档级可选。

## 文档

- 需求与设计：`docs/02-design/`（00- 前缀为冻结的需求输入；01~05 为设计产出与评审记录）
- API 契约真相源：`docs/04-api/openapi.yaml`（OpenAPI 3.1.0）
- 项目规则：`docs/rules/`（database_rules.md / api_rules.md）