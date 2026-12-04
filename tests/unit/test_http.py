"""T2.8 HTTP 最小端点单测：契约逐字对齐（jsonschema 校验 openapi schema）+ 行为覆盖。

契约真相源 docs/04-api/openapi.yaml：AddResponse / TaskStatusResponse / ErrorResponse
直接取 yaml schema 校验实际响应体（$ref 递归解析）；add 200（openapi:53，非 202）；
Message = role/text（openapi:920-931）。行为：≤500ms 真实计时 + 零模型调用、
鉴权 401/403、幂等重放、task_status 七字段与可见性、未注册端点 404。
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

import jsonschema
import pytest
import yaml
from fastapi.testclient import TestClient

from memserve.adapters.http_app import create_app
from memserve.ingest.intake import Intake
from memserve.ingest.queue import TaskQueue
from memserve.ingest.worker import ExtractWorker
from memserve.llm.errors import ErrorType
from memserve.llm.gateway import build_gateway
from memserve.llm.mock import Fault
from memserve.memory.router import Router
from memserve.runtime import bootstrap
from memserve.runtime.config import Config
from memserve.runtime.repositories import MemoryRepo, TaskRepo

REPO_ROOT = Path(__file__).resolve().parents[2]
OPENAPI = yaml.safe_load((REPO_ROOT / "docs" / "04-api" / "openapi.yaml").read_text(encoding="utf-8"))

ADD_BODY = {"messages": [{"role": "user", "text": "我喜欢 Vue"}], "user_id": "u", "agent_id": "a"}
CALLER = {"Authorization": "Bearer caller-a"}
ADMIN = {"Authorization": "Bearer admin-key"}


def schema(name: str) -> dict:
    """取 openapi components.schemas 并递归解析 $ref（契约真相源，非手抄）。"""
    def resolve(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return resolve(OPENAPI["components"]["schemas"][node["$ref"].split("/")[-1]])
            return {k: resolve(v) for k, v in node.items()}
        if isinstance(node, list):
            return [resolve(x) for x in node]
        return node
    return resolve(OPENAPI["components"]["schemas"][name])


@pytest.fixture
def hcfg() -> Config:
    return Config(
        internal={"mock": True}, embedding={"dim": 4},
        namespaces={"declared": ["ns-a", "ns-b"]},
        keys=[
            {"key": "admin-key", "role": "admin"},
            {"key": "caller-a", "role": "caller", "namespace": "ns-a"},
            {"key": "caller-b", "role": "caller", "namespace": "ns-b"},
            {"key": "revoked-key", "role": "caller", "namespace": "ns-a", "disabled": True},
        ],
    )


@pytest.fixture
def env(hcfg, clock, store):
    gw = build_gateway(hcfg, clock, store)
    intake = Intake(store, hcfg, clock)
    queue = TaskQueue(store, hcfg)
    state = bootstrap.StartupState()
    app = create_app(state, store, hcfg, clock, intake, queue)
    with TestClient(app) as client:
        yield client, gw, queue, intake


@pytest.fixture
def client(env):
    return env[0]


def _add(client, body=None, headers=None):
    return client.post("/v1/add", json=body if body is not None else ADD_BODY,
                       headers=headers if headers is not None else CALLER)


# ---------- add 成功契约 + 计时 ----------


def test_add_success_contract(client, store):
    r = _add(client)
    assert r.status_code == 200  # openapi:53（非 202）
    body = r.json()
    jsonschema.validate(body, schema("AddResponse"))
    assert body["data"]["status"] == "accepted"
    assert len(body["data"]["task_id"]) == 26
    assert isinstance(body["request_id"], str) and body["request_id"]
    assert TaskRepo(store).get_task_admin("ns-a", body["data"]["task_id"])["status"] == "pending"


def test_add_latency_and_zero_model_calls(env):
    client, gw, _, _ = env
    gw.provider.set_delay(5.0, "extract")  # 模型延迟 5s + 持续故障：受理不经过模型
    gw.provider.rule_extract(lambda m: True, Fault(ErrorType.SERVER_ERROR, persistent=True))
    for i in range(10):
        body = {**ADD_BODY, "messages": [{"role": "user", "text": f"计时样本 {i}"}]}
        t0 = time.perf_counter()
        r = _add(client, body)
        elapsed = time.perf_counter() - t0
        assert r.status_code == 200
        assert elapsed <= 0.5  # AC-002-1 真实计时，容差 0
    assert gw.call_count() == 0


def test_request_id_matches_log(client, caplog):
    caplog.set_level(logging.INFO, logger="memserve.http")
    r = _add(client)
    rid = r.json()["request_id"]
    assert any(getattr(rec, "fields", {}).get("request_id") == rid for rec in caplog.records)


# ---------- add 校验 400（错误包络 + 指错到条） ----------


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        ({**ADD_BODY, "messages": [{"role": "user", "text": f"m{i}"} for i in range(101)]}, "数量越界"),
        ({**ADD_BODY, "messages": [{"role": "user", "text": "ok"}, {"role": "system", "text": "x"}]}, "messages[1]"),
        ({**ADD_BODY, "messages": [{"role": "user", "content": "x"}]}, "缺少字段"),  # text 不是 content
        ({**ADD_BODY, "messages": [{"role": "user", "text": "x", "extra": 1}]}, "白名单外"),
        ({**ADD_BODY, "extra_field": 1}, "校验失败"),
        ({**ADD_BODY, "user_id": None}, "user_id"),
        ({**ADD_BODY, "messages": []}, "数量越界"),
    ],
)
def test_add_validation_400_envelope(client, body, fragment):
    r = _add(client, body)
    assert r.status_code == 400
    data = r.json()
    jsonschema.validate(data, schema("ErrorResponse"))
    assert data["error"]["code"] == "invalid_argument"
    assert data["error"]["retryable"] is False
    assert fragment in data["error"]["message"]


def test_add_admin_requires_user_id(client):
    r = _add(client, {**ADD_BODY, "user_id": None}, headers=ADMIN)
    assert r.status_code == 400
    assert "user_id" in r.json()["error"]["message"]


# ---------- 鉴权 401 / 403 ----------


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": "Bearer revoked-key"}])
def test_auth_401_envelope(client, headers):
    r = _add(client, headers=headers)
    assert r.status_code == 401
    data = r.json()
    jsonschema.validate(data, schema("ErrorResponse"))
    assert data["error"]["code"] == "unauthorized" and data["error"]["retryable"] is False


def test_namespace_mismatch_403_zero_side_effects(client, store):
    r = _add(client, {**ADD_BODY, "namespace": "ns-b"})
    assert r.status_code == 403
    data = r.json()
    jsonschema.validate(data, schema("ErrorResponse"))
    assert data["error"]["code"] == "forbidden"
    assert store.connection().execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


def test_caller_omitted_namespace_falls_back(client, store):
    r = _add(client)
    tid = r.json()["data"]["task_id"]
    assert TaskRepo(store).get_task_admin("ns-a", tid) is not None  # 落位绑定 ns-a


# ---------- 幂等重放（HTTP 面） ----------


def test_idempotent_replay_same_task(client, store):
    body = {**ADD_BODY, "idempotency_key": "K-http"}
    r1, r2 = _add(client, body), _add(client, body)
    assert r1.status_code == r2.status_code == 200
    assert r1.json()["data"] == r2.json()["data"]  # task_id + status 逐项一致
    assert store.connection().execute("SELECT count(*) FROM tasks").fetchone()[0] == 1


# ---------- task_status 契约与可见性 ----------


def test_task_status_seven_fields_contract(client):
    tid = _add(client).json()["data"]["task_id"]
    r = client.get(f"/v1/tasks/{tid}", headers=CALLER)
    assert r.status_code == 200
    data = r.json()
    jsonschema.validate(data, schema("TaskStatusResponse"))
    assert set(data["data"]) == {"status", "retry_count", "next_retry_at", "error_type",
                                 "created_at", "lease_expires_at", "last_error_at"}
    assert data["data"]["status"] == "pending"


def test_task_status_to_extracted_via_worker(env, store, clock, hcfg):
    client, gw, _, _ = env
    tid = _add(client).json()["data"]["task_id"]
    router = Router(store, hcfg, clock, gw, None)
    worker = ExtractWorker(store, hcfg, clock, gw, router)
    assert worker.run_once() is True
    r = client.get(f"/v1/tasks/{tid}", headers=CALLER)
    assert r.json()["data"]["status"] == "extracted"
    assert len(MemoryRepo(store).list_memories("ns-a", "u", "a")) == 1  # 兜底提取落库


def test_task_status_404_and_400(client):
    r = client.get(f"/v1/tasks/{'0' * 26}", headers=CALLER)
    assert r.status_code == 404
    jsonschema.validate(r.json(), schema("ErrorResponse"))
    assert r.json()["error"]["code"] == "not_found"
    r2 = client.get("/v1/tasks/short-id", headers=CALLER)
    assert r2.status_code == 400
    assert "26 字符 ULID" in r2.json()["error"]["message"]  # R5 指出期望格式


def test_task_status_cross_namespace_404_admin_ok(client):
    tid = _add(client).json()["data"]["task_id"]
    r = client.get(f"/v1/tasks/{tid}", headers={"Authorization": "Bearer caller-b"})
    assert r.status_code == 404  # AC-026-3 不泄露存在性
    r2 = client.get(f"/v1/tasks/{tid}", headers=ADMIN)
    assert r2.status_code == 200  # admin 不受 namespace 限制


# ---------- MS3 端点已注册（T3.7 补全 20/20；原 T2.8「未注册 404」断言随实现更新） ----------


@pytest.mark.parametrize("path,expected", [
    ("/v1/search", 400),      # 已注册：缺必填 query 参数 → 400（不再是 404）
    ("/v1/get_core", 400),    # 已注册：缺必填参数 → 400
    ("/admin/whoami", 403),   # 已注册：caller 访问 admin 端点 → 403（M02 守门）
    ("/admin/memories", 403),
])
def test_ms3_endpoints_registered(client, path, expected):
    r = client.get(path, headers=CALLER)
    assert r.status_code == expected  # 注册后的真实行为（T3.7；覆盖率见 test_http_endpoints）


def test_readyz_ok(client):
    assert client.get("/readyz").status_code == 200