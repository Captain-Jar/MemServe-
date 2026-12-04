"""MemServe Python SDK（T3.7，04-API接口设计.md:221-243 三端对照表）。

**仅依赖 httpx**（pyproject 基座依赖）——不得 import 服务端任何内部模块
（runtime/memory/retrieval/ingest/llm 等），可独立分发：`pip install memserve[sdk]`
只装 httpx，不装 fastapi/mcp/numpy（静态检查测试固化该约束）。

20 方法与 HTTP 端点一一对应（MCP 独有 forget(fragment=...) 无 SDK 对应方法，04:227）：
核心 5：add / search / get_core / delete / task_status；
用户维度 4：list_user_memories / get_user_memory / edit_user_memory / delete_user_memory；
管理端 11：whoami / list_namespaces / list_memories / get_memory / edit_memory /
delete_memory / restore_memory / get_memory_source / get_memory_conflicts /
list_tasks / rerun_task。

响应约定：成功返回业务 data（dict，字段契约与 HTTP/MCP 对等，AC-001-3/8）；
HTTP 错误包络 → SDKError（保留 code/message/retryable/request_id/status_code）。
网络/传输异常按 httpx 原样抛出（调用方自行重试决策）。
"""

from __future__ import annotations

import httpx

__all__ = ["MemServeClient", "SDKError"]


class SDKError(Exception):
    """服务端错误包络的 SDK 异常形态（字段与 HTTP error 包络一一对应）。"""

    def __init__(self, status_code: int, code: str, message: str,
                 retryable: bool, request_id: str | None = None):
        super().__init__(f"[{status_code} {code}] {message}")
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retryable = retryable
        self.request_id = request_id


class MemServeClient:
    """MemServe HTTP API 薄封装（三端对等的 SDK 端）。

    用法：
        with MemServeClient("http://127.0.0.1:8000", key="caller-key") as client:
            task = client.add([{"role": "user", "text": "你好"}], user_id="u", agent_id="a")
    """

    def __init__(self, base_url: str, key: str, *, timeout: float = 30.0):
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {key}"},
            timeout=timeout,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "MemServeClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---------- 内部：请求与错误包络转换 ----------

    def _request(self, method: str, path: str, *, params: dict | None = None,
                 json_body: dict | None = None) -> dict:
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        resp = self._http.request(method, path, params=clean, json=json_body)
        body = resp.json()
        if "error" in body:
            err = body["error"]
            raise SDKError(resp.status_code, err["code"], err["message"],
                           err.get("retryable", False), body.get("request_id"))
        return body["data"]

    @staticmethod
    def _edit_body(content: str | None, importance: float | None,
                   tags: list[str] | None) -> dict:
        body: dict = {}
        if content is not None:
            body["content"] = content
        if importance is not None:
            body["importance"] = importance
        if tags is not None:
            body["tags"] = tags
        return body

    # ---------- 核心 5（AC-001-1） ----------

    def add(self, messages: list[dict], user_id: str, agent_id: str, *,
            namespace: str | None = None, idempotency_key: str | None = None) -> dict:
        """受理对话 → {task_id, status:"accepted"}（AC-001-3）。"""
        return self._request("POST", "/v1/add", json_body={
            "messages": messages, "user_id": user_id, "agent_id": agent_id,
            "namespace": namespace, "idempotency_key": idempotency_key})

    def search(self, query: str, user_id: str, agent_id: str, *,
               namespace: str | None = None, top_k: int | None = None,
               type: str | None = None, tag: str | None = None,
               state: str | None = None) -> dict:
        """混合检索 → {results:[6 字段], degraded}（AC-001-8）；state 仅管理员可传。"""
        return self._request("GET", "/v1/search", params={
            "query": query, "user_id": user_id, "agent_id": agent_id,
            "namespace": namespace, "top_k": top_k, "type": type, "tag": tag,
            "state": state})

    def get_core(self, user_id: str, agent_id: str, *,
                 namespace: str | None = None) -> dict:
        """核心记忆包 → {memories:[5 字段], token_count}（D-A1）。"""
        return self._request("GET", "/v1/get_core", params={
            "user_id": user_id, "agent_id": agent_id, "namespace": namespace})

    def delete(self, memory_id: str, user_id: str, agent_id: str, *,
               namespace: str | None = None) -> dict:
        """核心单条删除（软删）→ MemoryDetail（state=deleted）。"""
        return self._request("DELETE", f"/v1/memories/{memory_id}", params={
            "user_id": user_id, "agent_id": agent_id, "namespace": namespace})

    def task_status(self, task_id: str) -> dict:
        """任务状态 → 恰 7 字段（AC-026-1）。"""
        return self._request("GET", f"/v1/tasks/{task_id}")

    # ---------- 用户维度 4（REQ-014） ----------

    def list_user_memories(self, user_id: str, *, namespace: str | None = None,
                           agent_id: str | None = None, type: str | None = None,
                           tag: str | None = None, state: str | None = None,
                           page: int | None = None, page_size: int | None = None) -> dict:
        return self._request("GET", f"/v1/users/{user_id}/memories", params={
            "namespace": namespace, "agent_id": agent_id, "type": type, "tag": tag,
            "state": state, "page": page, "page_size": page_size})

    def get_user_memory(self, user_id: str, memory_id: str, *,
                        namespace: str | None = None) -> dict:
        return self._request("GET", f"/v1/users/{user_id}/memories/{memory_id}",
                             params={"namespace": namespace})

    def edit_user_memory(self, user_id: str, memory_id: str, *,
                         content: str | None = None, importance: float | None = None,
                         tags: list[str] | None = None,
                         namespace: str | None = None) -> dict:
        """编辑白名单 content/importance/tags（至少 1 个，服务端判定）。"""
        return self._request("PATCH", f"/v1/users/{user_id}/memories/{memory_id}",
                             params={"namespace": namespace},
                             json_body=self._edit_body(content, importance, tags))

    def delete_user_memory(self, user_id: str, memory_id: str, *,
                           namespace: str | None = None) -> dict:
        return self._request("DELETE", f"/v1/users/{user_id}/memories/{memory_id}",
                             params={"namespace": namespace})

    # ---------- 管理端 11（仅管理员 Key） ----------

    def whoami(self) -> dict:
        return self._request("GET", "/admin/whoami")

    def list_namespaces(self) -> dict:
        return self._request("GET", "/admin/namespaces")

    def list_memories(self, *, namespace: str | None = None, user_id: str | None = None,
                      agent_id: str | None = None, type: str | None = None,
                      tag: str | None = None, state: str | None = None,
                      page: int | None = None, page_size: int | None = None) -> dict:
        return self._request("GET", "/admin/memories", params={
            "namespace": namespace, "user_id": user_id, "agent_id": agent_id,
            "type": type, "tag": tag, "state": state, "page": page,
            "page_size": page_size})

    def get_memory(self, memory_id: str) -> dict:
        return self._request("GET", f"/admin/memories/{memory_id}")

    def edit_memory(self, memory_id: str, *, content: str | None = None,
                    importance: float | None = None, tags: list[str] | None = None) -> dict:
        return self._request("PATCH", f"/admin/memories/{memory_id}",
                             json_body=self._edit_body(content, importance, tags))

    def delete_memory(self, memory_id: str) -> dict:
        return self._request("DELETE", f"/admin/memories/{memory_id}")

    def restore_memory(self, memory_id: str) -> dict:
        return self._request("POST", f"/admin/memories/{memory_id}/restore")

    def get_memory_source(self, memory_id: str) -> dict:
        return self._request("GET", f"/admin/memories/{memory_id}/source")

    def get_memory_conflicts(self, memory_id: str) -> dict:
        return self._request("GET", f"/admin/memories/{memory_id}/conflicts")

    def list_tasks(self, *, status: str | None = None, namespace: str | None = None,
                   user_id: str | None = None, agent_id: str | None = None,
                   page: int | None = None, page_size: int | None = None) -> dict:
        return self._request("GET", "/admin/tasks", params={
            "status": status, "namespace": namespace, "user_id": user_id,
            "agent_id": agent_id, "page": page, "page_size": page_size})

    def rerun_task(self, task_id: str) -> dict:
        return self._request("POST", f"/admin/tasks/{task_id}/rerun")