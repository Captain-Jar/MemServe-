"""M02 鉴权与隔离单测（T2.2）。

AC 覆盖（主责 11 条，M02 层面；全读路径收口归 T3.8）：
- 017-2 / 013-4：401 三类（缺失/伪造/停用）+ 控制台三分支；
- 017-1：caller 治理面 403 / admin 放行；
- 018-1/2/3：namespace 不一致 403 零副作用 / 省略落位 / admin 跨已声明；
- 010-5：state 三分支（admin 显式 / caller 省略 / caller 显式 403 + 文案）；
- 019-1：user_id 任意受理 / 超长与空 400；
- 014-3 / 019-2 / 016-4：上下文被 M17 原语消费的隔离示范（跨 user / 跨 namespace）。
判定顺序反例、G9 日志分级（caplog）、指纹脱敏、上下文契约不变量。
"""

from __future__ import annotations

import logging

import pytest

from memserve.adapters.auth import (
    STATE_FORBIDDEN_MESSAGE,
    AuthError,
    authenticate,
    build_context,
    extract_bearer_key,
    key_fingerprint,
    resolve_key,
)
from memserve.adapters.context import AccessContext
from memserve.runtime.clock import FakeClock
from memserve.runtime.config import Config
from memserve.runtime.repositories import MemoryRepo, TaskRepo, new_ulid


@pytest.fixture
def cfg() -> Config:
    return Config(
        namespaces={"declared": ["ns-a", "ns-b", "ns-c"]},
        keys=[
            {"key": "admin-key", "role": "admin"},
            {"key": "caller-a", "role": "caller", "namespace": "ns-a"},
            {"key": "caller-b", "role": "caller", "namespace": "ns-b"},
            {"key": "revoked-key", "role": "caller", "namespace": "ns-a", "disabled": True},
        ],
    )


def _auth_error(exc_info, status: int, code: str) -> AuthError:
    err = exc_info.value
    assert err.status_code == status
    assert err.code == code
    assert err.retryable is False  # api_rules §6.7
    return err


# ---------- 401：缺失 / 伪造 / 停用（AC-017-2 / 013-4） ----------


def test_missing_key_401(cfg):
    with pytest.raises(AuthError) as ei:
        resolve_key(None, cfg)
    _auth_error(ei, 401, "unauthorized")
    with pytest.raises(AuthError) as ei2:
        authenticate(None, cfg, user_id="u")
    _auth_error(ei2, 401, "unauthorized")


@pytest.mark.parametrize("raw", ["", "   "])
def test_empty_key_401(cfg, raw):
    with pytest.raises(AuthError) as ei:
        resolve_key(raw, cfg)
    _auth_error(ei, 401, "unauthorized")


def test_forged_key_401(cfg):
    with pytest.raises(AuthError) as ei:
        resolve_key("no-such-key", cfg)
    err = _auth_error(ei, 401, "unauthorized")
    assert err.message == "API Key 无效"


def test_disabled_key_401_indistinguishable(cfg):
    # G9：停用与伪造对外完全同文案（不泄露「存在但停用」）
    with pytest.raises(AuthError) as ei_disabled:
        resolve_key("revoked-key", cfg)
    with pytest.raises(AuthError) as ei_forged:
        resolve_key("no-such-key", cfg)
    d, f = ei_disabled.value, ei_forged.value
    assert (d.status_code, d.code, d.message) == (f.status_code, f.code, f.message) == (401, "unauthorized", "API Key 无效")


def test_disabled_vs_unknown_log_distinction(cfg, caplog):
    # 对内可诊断：日志 reason 区分 disabled / unknown / missing；全程不回显完整 Key
    caplog.set_level(logging.WARNING, logger="memserve.auth")
    for raw in ("revoked-key", "no-such-key", None):
        with pytest.raises(AuthError):
            resolve_key(raw, cfg)
    reasons = [r.fields["reason"] for r in caplog.records]
    assert reasons == ["disabled", "unknown", "missing"]
    disabled_rec = caplog.records[0]
    assert disabled_rec.fields["key_fingerprint"] == key_fingerprint("revoked-key")
    assert "revoked-key" not in caplog.text  # api_rules §6.9 脱敏
    assert "no-such-key" not in caplog.text


@pytest.mark.parametrize("header", [None, "", "Basic caller-a", "Bearer", "Bearer   ", "bearer"])
def test_malformed_authorization_401(cfg, header):
    with pytest.raises(AuthError) as ei:
        authenticate(header, cfg, user_id="u")
    _auth_error(ei, 401, "unauthorized")


def test_console_auth_three_branches(cfg):
    # AC-013-4：无 Key 401 / 错误管理员 Key 401 / 正确管理员 Key 放行
    with pytest.raises(AuthError):
        authenticate(None, cfg, admin_only=True)
    with pytest.raises(AuthError):
        authenticate("Bearer wrong-admin", cfg, admin_only=True)
    ctx = authenticate("Bearer admin-key", cfg, admin_only=True)
    assert ctx.role == "admin"


# ---------- 403：角色 / namespace / state（AC-017-1 / 018-1 / 010-5） ----------


@pytest.mark.parametrize("operation", ["编辑", "批量治理", "冲突审查", "溯源", "恢复", "任务重跑", "控制台治理入口"])
def test_caller_admin_only_403(cfg, operation):
    # AC-017-1：治理面（/admin/*，admin_only=True）调用方一律 403
    principal = resolve_key("caller-a", cfg)
    with pytest.raises(AuthError) as ei:
        build_context(principal, cfg, user_id="u", admin_only=True)
    _auth_error(ei, 403, "forbidden")


def test_admin_admin_only_passes(cfg):
    ctx = authenticate("Bearer admin-key", cfg, admin_only=True)
    assert ctx.role == "admin" and ctx.can_filter_state is True


def test_namespace_mismatch_403_zero_side_effects(cfg, store, gateway):
    # AC-018-1：403 且零读/写副作用（存储计数与模型调用计数均不变）
    clock = FakeClock(start_ms=1_700_000_000_000)
    tasks, mems = TaskRepo(store), MemoryRepo(store)
    tid = new_ulid(clock)
    tasks.insert_task(task_id=tid, namespace="ns-b", user_id="u", agent_id="a",
                      content_hash="0" * 64, created_at=clock.now_ms())
    mid = new_ulid(clock)
    mems.insert_memory(memory_id=mid, memory_type="project_context", content="ns-b 样本",
                       importance=0.5, source_ref={"session_id": tid, "message_locator": "msg[0]",
                                                   "snippet": None, "resolvable": True, "expired_at": None},
                       source_task_id=tid, created_at=clock.now_ms(), last_seen_at=clock.now_ms(),
                       namespace="ns-b", user_id="u", agent_id="a")
    before = store.connection().execute("SELECT count(*) FROM memories").fetchone()[0]
    with pytest.raises(AuthError) as ei:
        authenticate("Bearer caller-a", cfg, namespace="ns-b", user_id="u")
    _auth_error(ei, 403, "forbidden")
    after = store.connection().execute("SELECT count(*) FROM memories").fetchone()[0]
    assert after == before  # 零写副作用
    assert gateway.call_count() == 0  # 零模型调用（写副作用行为判据）


def test_caller_explicit_state_403_message(cfg):
    # AC-010-5 子用例 3：403 + 判定子串
    with pytest.raises(AuthError) as ei:
        authenticate("Bearer caller-a", cfg, user_id="u", state_requested=True)
    err = _auth_error(ei, 403, "forbidden")
    assert "state 过滤仅管理员 Key 可用" in err.message
    assert err.message == STATE_FORBIDDEN_MESSAGE


def test_state_three_branches(cfg):
    # AC-010-5：admin 显式 state 许可 / caller 省略默认无许可（数据面默认 active 归 M12）
    admin = authenticate("Bearer admin-key", cfg, namespace="ns-a", user_id="u", state_requested=True)
    assert admin.can_filter_state is True
    caller = authenticate("Bearer caller-a", cfg, user_id="u")
    assert caller.can_filter_state is False


# ---------- 400：user_id 格式 / admin 未声明 namespace（AC-019-1） ----------


def test_user_id_129_chars_400(cfg):
    with pytest.raises(AuthError) as ei:
        authenticate("Bearer caller-a", cfg, user_id="x" * 129)
    err = _auth_error(ei, 400, "invalid_argument")
    assert "128" in err.message  # 指出期望上限


@pytest.mark.parametrize("bad", ["", None, 123])
def test_user_id_empty_or_missing_400(cfg, bad):
    with pytest.raises(AuthError) as ei:
        authenticate("Bearer caller-a", cfg, user_id=bad)
    _auth_error(ei, 400, "invalid_argument")


@pytest.mark.parametrize("uid", ["随机字符串abc", "u_test_123", "x" * 128])
def test_user_id_valid_accepted(cfg, uid):
    # AC-019-1：任意 user_id 受理（不校验真实性），128 字符边界含等号
    ctx = authenticate("Bearer caller-a", cfg, user_id=uid)
    assert ctx.user_id == uid


def test_admin_user_id_optional_but_validated(cfg):
    ctx = authenticate("Bearer admin-key", cfg, namespace="ns-a")
    assert ctx.user_id is None
    with pytest.raises(AuthError) as ei:
        authenticate("Bearer admin-key", cfg, namespace="ns-a", user_id="x" * 129)
    _auth_error(ei, 400, "invalid_argument")


def test_admin_undeclared_namespace_400(cfg):
    with pytest.raises(AuthError) as ei:
        authenticate("Bearer admin-key", cfg, namespace="ghost")
    _auth_error(ei, 400, "invalid_argument")


# ---------- namespace 语义（AC-018-2/3，D-A11） ----------


def test_caller_omitted_namespace_falls_back(cfg):
    ctx = authenticate("Bearer caller-a", cfg, user_id="u")
    assert ctx.namespace == "ns-a"  # 省略落位绑定值
    ctx_explicit = authenticate("Bearer caller-a", cfg, namespace="ns-a", user_id="u")
    assert ctx_explicit.namespace == "ns-a"


@pytest.mark.parametrize("ns", ["ns-a", "ns-b", "ns-c"])
def test_admin_cross_declared_namespaces(cfg, ns):
    # AC-018-3：admin 对每个已声明 namespace 均可产出上下文（读+写路径消费）
    ctx = authenticate("Bearer admin-key", cfg, namespace=ns, user_id="u")
    assert ctx.namespace == ns


def test_admin_omitted_namespace_means_all(cfg):
    ctx = authenticate("Bearer admin-key", cfg)
    assert ctx.namespace is None  # D-A11：治理列表省略 = 全部已声明


# ---------- 上下文契约与指纹 ----------


def test_context_invariants_enforced():
    with pytest.raises(ValueError):
        AccessContext(role="caller", namespace=None, user_id="u",
                      can_filter_state=False, key_fingerprint="f")
    with pytest.raises(ValueError):
        AccessContext(role="caller", namespace="ns-a", user_id=None,
                      can_filter_state=False, key_fingerprint="f")
    with pytest.raises(ValueError):
        AccessContext(role="caller", namespace="ns-a", user_id="u",
                      can_filter_state=True, key_fingerprint="f")  # state 许可与角色不一致
    with pytest.raises(ValueError):
        AccessContext(role="root", namespace=None, user_id=None,
                      can_filter_state=False, key_fingerprint="f")


def test_fingerprint_stable_and_not_raw_key(cfg):
    fp = key_fingerprint("caller-a")
    assert fp != "caller-a"
    assert len(fp) == 16 and all(c in "0123456789abcdef" for c in fp)
    assert fp == key_fingerprint("caller-a")
    principal = resolve_key("caller-a", cfg)
    assert principal.key_fingerprint == fp


def test_bearer_extraction_case_insensitive():
    assert extract_bearer_key("Bearer caller-a") == "caller-a"
    assert extract_bearer_key("bearer caller-a") == "caller-a"
    assert extract_bearer_key("Basic caller-a") is None


# ---------- 下游消费示范：M02 约束 → M17 原语数据面隔离 ----------
# （AC-014-3 / 019-2 / 016-4 的 M02 层面示范；全读路径收口归 T3.8）


@pytest.fixture
def seeded(store):
    """ns-a 下 user A/B 各 1 条 + ns-b 下 1 条，均含关键词「向量数据库」。"""
    clock = FakeClock(start_ms=1_700_000_000_000)
    tasks, mems = TaskRepo(store), MemoryRepo(store)
    ids = {}
    for label, ns, uid in (("a", "ns-a", "user-a"), ("b", "ns-a", "user-b"), ("x", "ns-b", "user-b")):
        tid = new_ulid(clock)
        tasks.insert_task(task_id=tid, namespace=ns, user_id=uid, agent_id="agent",
                          content_hash=label * 64, created_at=clock.now_ms())
        mid = new_ulid(clock)
        mems.insert_memory(memory_id=mid, memory_type="project_context",
                           content=f"{label} 号样本：向量数据库选型结论。", importance=0.5,
                           source_ref={"session_id": tid, "message_locator": "msg[0]",
                                       "snippet": None, "resolvable": True, "expired_at": None},
                           source_task_id=tid, created_at=clock.now_ms(), last_seen_at=clock.now_ms(),
                           namespace=ns, user_id=uid, agent_id="agent")
        ids[label] = mid
    return ids


def test_context_consumed_cross_user_isolation(cfg, store, seeded):
    # AC-014-3 / 019-2 示范：caller 以 user-a 代调，keyword_search 消费 ctx 约束 → B 不可见
    ctx = authenticate("Bearer caller-a", cfg, user_id="user-a")
    rows = MemoryRepo(store).keyword_search(
        query="向量数据库", namespace=ctx.namespace, user_id=ctx.user_id, agent_id="agent")
    found = {r["memory_id"] for r in rows}
    assert seeded["a"] in found
    assert seeded["b"] not in found  # 同 namespace 跨 user 不漏出
    assert seeded["x"] not in found


def test_context_consumed_cross_namespace_isolation(cfg, store, seeded):
    # AC-016-4 示范：caller-a 上下文消费到原语 → ns-b 数据不可见
    ctx = authenticate("Bearer caller-a", cfg, user_id="user-b")
    rows = MemoryRepo(store).keyword_search(
        query="向量数据库", namespace=ctx.namespace, user_id=ctx.user_id, agent_id="agent")
    found = {r["memory_id"] for r in rows}
    assert seeded["x"] not in found  # 跨 namespace 不漏出
    assert seeded["b"] in found      # 同 ns 同 user 正常命中