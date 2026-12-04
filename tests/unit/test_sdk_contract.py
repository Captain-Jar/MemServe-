"""SDK 契约单测（T3.7 任务 §二）：依赖静态检查 / 20 方法 / 错误包络转换 / extras 声明。

SDK 仅依赖 httpx（pyproject 基座），不得 import 服务端内部模块——AST 扫描固化；
独立分发：`pip install memserve[sdk]` 只装 httpx（extras 声明断言）。
"""

from __future__ import annotations

import ast
import sys
import tomllib
from pathlib import Path

import httpx
import pytest

from memserve.adapters.sdk import MemServeClient, SDKError

REPO_ROOT = Path(__file__).resolve().parents[2]

# 20 方法（04-API接口设计.md:221-243 对照表；MCP 独有 forget(fragment) 无 SDK 方法）
SDK_METHODS = {
    "add", "search", "get_core", "delete", "task_status",
    "list_user_memories", "get_user_memory", "edit_user_memory", "delete_user_memory",
    "whoami", "list_namespaces", "list_memories", "get_memory", "edit_memory",
    "delete_memory", "restore_memory", "get_memory_source", "get_memory_conflicts",
    "list_tasks", "rerun_task",
}


def test_sdk_imports_httpx_and_stdlib_only():
    """AST 静态检查：import 只允许 httpx / 标准库 / memserve.adapters.serialize。"""
    src = (REPO_ROOT / "memserve" / "adapters" / "sdk.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    allowed = {"httpx", "memserve.adapters.serialize"} | sys.stdlib_module_names
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root in allowed, f"sdk.py 禁止 import：{alias.name}"
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            root = mod.split(".")[0]
            ok = root in allowed or mod == "memserve.adapters.serialize"
            assert ok, f"sdk.py 禁止 from-import：{mod}"
    # 服务端内部模块零出现（双保险：仅扫 import 语句行，docstring 提及不算依赖）
    import_lines = [ln for ln in src.splitlines()
                    if ln.strip().startswith(("import ", "from "))]
    for forbidden in ("memserve.runtime", "memserve.memory", "memserve.retrieval",
                      "memserve.ingest", "memserve.llm", "fastapi", "numpy", "mcp"):
        assert not any(forbidden in ln for ln in import_lines), \
            f"sdk.py 含服务端依赖：{forbidden}"


def test_sdk_exactly_twenty_methods():
    public = {n for n in dir(MemServeClient)
              if not n.startswith("_") and callable(getattr(MemServeClient, n))}
    public -= {"close"}  # 生命周期管理，非业务方法
    assert public == SDK_METHODS  # 恰 20，不多不少


def test_sdk_error_envelope_conversion():
    """HTTP 错误包络 → SDKError（保留 code/message/retryable/request_id/status_code）。"""
    def handler(request):
        return httpx.Response(404, json={
            "error": {"code": "not_found", "message": "任务不存在", "retryable": False},
            "request_id": "rid-123"})

    client = MemServeClient("http://test", "k")
    client._http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://test")
    with pytest.raises(SDKError) as ei:
        client.task_status("X" * 26)
    err = ei.value
    assert (err.status_code, err.code, err.message, err.retryable, err.request_id) == \
        (404, "not_found", "任务不存在", False, "rid-123")


def test_sdk_success_returns_data():
    def handler(request):
        return httpx.Response(200, json={"data": {"task_id": "T" * 26, "status": "accepted"},
                                         "request_id": "rid-456"})

    client = MemServeClient("http://test", "k")
    client._http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://test")
    out = client.add([{"role": "user", "text": "hi"}], user_id="u", agent_id="a")
    assert out == {"task_id": "T" * 26, "status": "accepted"}  # 业务 data 原样


def test_sdk_none_params_stripped():
    """可选参数 None 不进 query（服务端默认值生效）。"""
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"data": {}, "request_id": "r"})

    client = MemServeClient("http://test", "k")
    client._http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://test")
    client.search("q", user_id="u", agent_id="a")
    assert "top_k" not in seen["url"] and "state" not in seen["url"]
    assert "query=q" in seen["url"]


def test_pyproject_sdk_extra_declared():
    """extras 声明：sdk 存在且轻量（基座 httpx）；server 全量不混入 sdk。"""
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    extras = data["project"]["optional-dependencies"]
    assert "sdk" in extras  # T3.7：pip install memserve[sdk]
    base = data["project"]["dependencies"]
    assert any(d.startswith("httpx") for d in base)  # SDK 唯一依赖在基座
    for dep in extras["sdk"]:
        assert dep.startswith("httpx")  # sdk extra 不得引入服务端重依赖
    assert any(d.startswith("fastapi") for d in extras["server"])  # 全量在 server extra