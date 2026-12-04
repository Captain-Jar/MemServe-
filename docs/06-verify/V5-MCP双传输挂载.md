# V5 验证结论：官方 mcp SDK 双传输与 FastAPI 同进程挂载（通过）

| 项 | 值 |
|---|---|
| 日期 | 2026-12-04 |
| 判定 | **通过**（两传输各 5/5 工具、列表一致、调用连通；零额外服务进程） |
| 环境 | 容器 `memserve:dev`（python:3.13-slim）：Python 3.13.18 / **mcp 2.3.0**（uv.lock 锁定）/ FastAPI 0.165.1 / uvicorn 0.55.0 |
| 脚本 | `scripts/verify/v5_mcp_dual.py` + `scripts/verify/v5_stdio_server.py`（stdio 端，由客户端拉起） |
| 原始数据 | `scripts/verify/results/V5.json` |
| 依据 | 02-整体架构设计.md §1.2 V5 / 选型 2 / D3；AC-001-7 / AC-016-1 |

## 验证方法

1. `MCPServer`（mcp 2.x API）注册五工具桩：add / search / get_core / forget / task_status
   （仅传输验证，不含业务逻辑；真实实现归 T3.6）。
2. `server.streamable_http_app(streamable_http_path="/")` 挂载进 FastAPI `/mcp`，
   **lifespan 传播**：`FastAPI(lifespan=http_app.router.lifespan_context)` 把
   `session_manager.run()` 带入父应用（挂载子应用的 lifespan 不会自动执行，此为关键点）。
3. uvicorn 在**主进程线程内**启动（127.0.0.1:8000）；streamable HTTP 客户端经
   `http://127.0.0.1:8000/mcp` initialize → list_tools → call_tool。
4. stdio 客户端经 `stdio_client(StdioServerParameters)` 拉起 `v5_stdio_server.py` 子进程
   （D3 薄代理模式：由 MCP 客户端拉起，非独立部署服务），同样枚举 + 调用。
5. 比对两传输工具列表（含顺序）与调用结果文本。

## 实测数据（容器内）

| 传输 | 工具列表 | call_tool(task_status) |
|---|---|---|
| streamable HTTP（同进程挂载） | add / search / get_core / forget / task_status（5/5） | `stub:task_status` ✓ |
| stdio（客户端拉起子进程） | add / search / get_core / forget / task_status（5/5，顺序一致） | `stub:task_status` ✓ |

进程口径：服务本体 = 主进程内 uvicorn 线程，零额外独立服务进程（AC-016-1）；
stdio 子进程属客户端拉起的薄代理，与 D3 生产形态一致。

## 关键发现：mcp 2.x API 改名（T3.6 必须按新 API 实现）

uv.lock 锁定 mcp 2.3.0，与设计期参考的 1.x API 有三处不兼容：

| 1.x（设计文档原表述） | 2.3.0 实测 |
|---|---|
| `from mcp.server.fastmcp import FastMCP` | `from mcp.server.mcpserver import MCPServer`（FastMCP 改名） |
| `streamablehttp_client(url)` 返回三元组 | `streamable_http_client(url)` 返回**二元组** (read, write) |
| `FastMCP(...)` 构造参数 | `MCPServer(...)`；`streamable_http_app(streamable_http_path=...)` 为关键字参数 |

另：2.x 对 localhost 默认启用 DNS rebinding 防护（allowed_hosts 含 `127.0.0.1:*`），
容器内回环访问不受影响；跨机访问需显式配置 transport_security（部署文档届时注明）。
02 §1.1 选型 2 与 T3.6 交付物表述已同步。

## 判定结论

**通过**。AC-001-7（双传输 5/5）与 AC-016-1（零额外进程）的挂载方案在锁定 SDK 版本上成立，
T3.6 按 MCPServer API + lifespan 传播模式实现即可，无需回退。

## 不通过时的回退与影响面（本次未触发）

- 回退：升级 SDK 版本；或 streamable HTTP 作独立 ASGI 子应用挂载（仍同进程）。
- 影响面：仅 T3.6（adapters/mcp_server.py / mcp_stdio.py）；业务模块与工具契约不受影响。
