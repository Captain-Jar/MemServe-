# MemServe

智能记忆服务：服务端内置 LLM 调用，负责记忆提取、重要性打分、冲突裁决；差异化价值在可治理的长期记忆——冲突裁决、遗忘、来源追溯。

> 状态：设计已评审通过，实现阶段进行中。`Dockerfile` / `docker-compose.yml` / `memserve.toml.example` 等骨架文件在 MS1 创建；本文描述已定死的运行方式（设计依据：`docs/02-design/02-整体架构设计.md` §1.1-13 / §5 D9，2026-12-04 二次修订）。

## 运行形态（三档）

| 档 | 运行方式 | 口径 |
|---|---|---|
| 日常开发 | **裸机**：uv venv + `memserve serve`（服务本体约 200~400 MB） | Docker Desktop 用时启动、用完 `wsl --shutdown` 释放内存 |
| 技术验证 | **容器内实测**（V2/V4/V5/V6/V7，统一镜像 python:3.13-slim） | 性能与兼容性数字以容器为准，不维护两套数字 |
| 部署 | **容器**：`docker compose up`（单服务单容器，单进程单 worker，无依赖服务） | 不愿装 Docker 的部署者可走裸机 pip install + `memserve serve`（AC-016-1 独立证明） |

修订理由：开发机内存 15.7 GB（实测可用仅 2.3 GB），Docker Desktop 常驻需 1.5~3 GB，统一容器开发必然大量换页。双环境漂移由两条纪律约束：依赖统一经 `pyproject.toml` 声明（uv 锁定）；判定只认容器内数字。

外部依赖：OpenAI 兼容 LLM API 与 embedding API（部署者配置 Key），属网络依赖，不计入本地进程。

## 环境准备（开发机，Windows）

1. **`.wslconfig`（必须，已创建于 `C:\Users\21167\.wslconfig`）**：

   ```ini
   [wsl2]
   memory=4GB
   processors=4
   swap=2GB
   ```

   理由：不配置时 WSL2 默认按宿主机 50%（约 7.8 GB）分配内存，在 15.7 GB 开发机上等于必然 OOM。修改后需 `wsl --shutdown` 再启动 Docker Desktop 才生效。

2. **uv**（已装 0.13.0）：裸机开发环境 `uv venv` + `uv sync --extra dev`（依赖以 `pyproject.toml` 为唯一声明，`uv.lock` 入库锁定）。
3. **PyPI 国内索引（优化项，已配置）**：PyPI 官方实测 986ms 能通但慢，阿里云 109ms、清华 TUNA 136ms。索引配置在 `pyproject.toml` 的 `[[tool.uv.index]]`（阿里云，default）——比在 Dockerfile 里塞 `-i` 干净，且不影响锁文件 hash。裸机 uv 与镜像内 uv 均自动读取；部署者若用 pip，可 `pip install -i https://mirrors.aliyun.com/pypi/simple/ .[server]`。
4. **Docker 镜像加速器（必需项，中国大陆网络）**：直连 registry-1.docker.io 实测 12 秒超时基本不可用；`docker.m.daocloud.io` 实测 89ms 可用（HTTP 401 属正常鉴权要求）。配置方法：**Docker Desktop → Settings → Docker Engine**，加入（或替换既有未实测条目）后 **Apply & Restart**：

   ```json
   {
     "registry-mirrors": ["https://docker.m.daocloud.io"]
   }
   ```

   **build 前提醒**：`docker compose build` 前先 `docker images` 确认 python:3.13-slim 仍在本地（本机已有 178 MB，正常无需拉取）；若被清理，需靠加速器拉取。
5. **Docker Desktop 按需启停**：技术验证/部署时启动（首次可能有向导）；用完 `wsl --shutdown` 释放内存。
6. **裸机内存看门狗（必须）**：裸机没有容器 OOM 保护，开发期服务经看门狗启动：

   ```bash
   python scripts/dev_watchdog.py -- memserve serve
   ```

   每 30 秒检查服务进程 RSS，超过 1.5 GB 记录日志并重启；意外退出自动重启（最小间隔 5 秒）。阈值/周期可调（`--threshold-mb` / `--interval`），日志可落文件（`--log-file`）。

**磁盘事实（记录，暂不迁移）**：Docker 数据在 C 盘 `C:\Users\21167\AppData\Local\Docker\wsl\disk\docker_data.vhdx`（实测已 2.64 GB）；**vhdx 只增不减**，删镜像不归还宿主磁盘，需手动压缩回收。C 盘空闲 374.8 GB、D 盘空闲 252.1 GB（2026-12-04 实测）。

**MS1 环境准备顺序（定死）**：写 `.wslconfig` → 启动 Docker Desktop → 查已有镜像（vhdx 已有 2.64 GB，可能可复用 python:3.13-slim）→ 验证容器能起且限制生效 → 再跑五项验证。

## 容器档挂载策略（compose 定死）

| 内容 | 挂载方式 | 映射 |
|---|---|---|
| 源码 | bind mount | `./memserve:/app/memserve` |
| 前端 | bind mount | `./console:/app/console` |
| 配置 | bind mount（只读） | `./memserve.toml:/app/memserve.toml:ro` |
| 数据 | **named volume** | `memserve_data:/app/data` |

**理由**：Windows 上 bind mount 跨文件系统（NTFS → WSL2/VM），SQLite 的小 IO 会明显变慢且 WAL 可能异常；因此数据目录必须用命名卷（Docker 管理的本地文件系统），源码才用 bind mount。容器内 WAL 与命名卷行为由验证项 V7 实测确认（02 §1.2）。

改代码只重启进程（`docker compose restart`），不重建镜像；只有 `pyproject.toml`（依赖）变更才重建（`docker compose up --build`）。

## 资源限制（两层）

- compose 内存上限 **2g**（`mem_limit` / `deploy.resources.limits.memory`）：服务内存泄漏时容器被 OOM kill 而非拖垮 Windows。
- `.wslconfig` 封顶 WSL2 整体 **4GB / 4 核 / swap 2GB**：开发机 15.7 GB 需同时运行 PyCharm、浏览器、Claude Code。

## 配置（memserve.toml）

复制 `memserve.toml.example` 为 `memserve.toml` 后**必须先填写 admin 与 caller[*] 的 key**，否则启动 fail-fast；模板中的空字符串是有意为之，用于阻止未配置就启动。

敏感项支持环境变量覆盖（优先级 env > toml > 默认值）：`MEMSERVE_LLM_API_KEY` / `MEMSERVE_EMBEDDING_API_KEY` / `MEMSERVE_ADMIN_KEY` / `MEMSERVE_CALLER_KEY`。其中 `MEMSERVE_CALLER_KEY` 仅在 toml 恰有 1 个 caller Key 时覆盖（快速试跑）；**声明了多个 caller Key 时设置该环境变量会拒绝启动**——环境变量无法确定覆盖哪一个，多 Key 场景请仅使用 toml。

## 裸机部署形态（可选交付）

```bash
pip install .[server]  # server 全量依赖（国内可加 -i https://mirrors.aliyun.com/pypi/simple/）
memserve serve         # 单命令启动：先回收 running 任务，后开始监听
```

日常开发（裸机档）：`uv venv` → `uv sync --extra dev` → `python scripts/dev_watchdog.py -- memserve serve`。

`memserve mcp-stdio` 由 MCP 客户端拉起（薄代理，要求主服务已在运行，否则明确报错退出）。OS 级服务注册（Windows NSSM/WinSW、Linux systemd）仅文档级可选。

## 文档

- 需求与设计：`docs/02-design/`（00- 前缀为冻结的需求输入；01~05 为设计产出与评审记录）
- 计划：`docs/05-plan/01-任务拆解与里程碑.md`（6 里程碑 / 35 任务 / 43.5 人天）
- API 契约真相源：`docs/04-api/openapi.yaml`（OpenAPI 3.1.0）
- 项目规则：`docs/rules/`（database_rules.md / api_rules.md）