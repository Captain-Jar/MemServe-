"""M03 受理与幂等单测（T2.3）。

AC 覆盖：002-1（≤500ms + call_count()==0 零模型调用证明 + 故障反例）/
002-3（1/100/101 边界）/ 023-1（同键重提）/ 023-2（不同键同内容去重，任务数=1）/
023-3（24h 期满可再提取，含 >= 边界）/ 023-4（7d 保留期，过期竞态删旧建新）。
五个定死口径：hash 规范化（键序/首尾空白/内部空白）、优先级与作用域、
messages 校验指错到条、对外同构对内日志三分、并发同键单任务。
"""

from __future__ import annotations

import dataclasses
import logging
import re
import threading
import time

import pytest

from memserve.adapters.context import AccessContext
from memserve.ingest.intake import AcceptResult, Intake, IntakeError, compute_content_hash, validate_messages
from memserve.llm.errors import ErrorType
from memserve.llm.mock import Fault
from memserve.runtime.config import Config
from memserve.runtime.repositories import TaskRepo
from memserve.runtime.store import Store

H = 3_600_000  # 1 小时毫秒数
D = 86_400_000  # 1 天毫秒数


@pytest.fixture
def cfg() -> Config:
    return Config()  # 默认：messages_max=100 / 窗口 24h / 幂等保留 7d


@pytest.fixture
def intake(store, cfg, clock) -> Intake:
    return Intake(store, cfg, clock)


@pytest.fixture
def ctx() -> AccessContext:
    return AccessContext(role="caller", namespace="ns-a", user_id="u",
                         can_filter_state=False, key_fingerprint="fp")


def msgs(text: str) -> list[dict]:
    return [{"role": "user", "text": text}]


def task_count(store) -> int:
    return store.connection().execute("SELECT count(*) FROM tasks").fetchone()[0]


def idem_count(store) -> int:
    return store.connection().execute("SELECT count(*) FROM idempotency_records").fetchone()[0]


# ---------- AC-002-1：≤500ms 且零模型调用（证明「根本没调」，非仅测速） ----------


def test_accept_latency_and_zero_model_calls(intake, ctx, gateway, mock):
    # mock LLM 延迟 5s + 持续故障（AC-002-1 前置的强化版）：受理路径不经过模型
    mock.set_delay(5.0, "extract")
    mock.rule_extract(lambda m: True, Fault(ErrorType.SERVER_ERROR, persistent=True))
    mock.inject_embed_fault(Fault(ErrorType.SERVER_ERROR, persistent=True))
    latencies = []
    for i in range(10):
        t0 = time.perf_counter()
        result = intake.accept(ctx, msgs(f"延迟样本 {i}"), agent_id="a")
        latencies.append(time.perf_counter() - t0)
        assert result.status == "accepted" and len(result.task_id) == 26
    assert max(latencies) <= 0.5  # 500ms 容差 0
    assert gateway.call_count() == 0  # 结构性证明：受理根本没调模型


def test_accept_succeeds_despite_model_faults(intake, ctx, gateway, mock):
    # 反例：模型必失败时受理仍成功（提取失败是 worker 的事，M04/T2.6 范畴）
    mock.inject_embed_fault(Fault(ErrorType.TIMEOUT, persistent=True))
    result = intake.accept(ctx, msgs("故障下受理"), agent_id="a")
    assert result.status == "accepted"
    assert gateway.call_count() == 0


# ---------- AC-002-3：messages 数量边界 ----------


def test_messages_count_boundaries(intake, ctx, store, gateway):
    r1 = intake.accept(ctx, msgs("一条"), agent_id="a")
    r100 = intake.accept(ctx, [{"role": "user", "text": f"第{i}条"} for i in range(100)], agent_id="a")
    assert r1.status == r100.status == "accepted"
    assert task_count(store) == 2
    with pytest.raises(IntakeError) as ei:
        intake.accept(ctx, [{"role": "user", "text": f"第{i}条"} for i in range(101)], agent_id="a")
    assert ei.value.status_code == 400 and ei.value.code == "invalid_argument"
    assert ei.value.retryable is False
    assert task_count(store) == 2  # 101 不产生任务
    assert gateway.call_count() == 0


@pytest.mark.parametrize(
    ("bad", "fragment"),
    [
        ([], "数量越界"),
        ("not-a-list", "必须为数组"),
        ([{"text": "x"}], "messages[0] 缺少字段"),
        ([{"role": "user"}], "messages[0] 缺少字段"),
        ([{"role": "user", "text": "x", "extra": 1}], "白名单外字段"),
        ([{"role": "system", "text": "x"}], "role 非法取值"),
        ([{"role": "user", "text": ""}], "text 必须为非空"),
        ([{"role": "user", "text": "   "}], "text 必须为非空"),
        ([{"role": "user", "text": 123}], "text 必须为非空"),
        (["not-dict"], "messages[0] 必须为对象"),
        ([{"role": "user", "text": "ok"}, {"role": "admin", "text": "x"}], "messages[1]"),
    ],
)
def test_messages_validation_points_to_index(intake, ctx, bad, fragment):
    with pytest.raises(IntakeError) as ei:
        intake.accept(ctx, bad, agent_id="a")
    assert fragment in ei.value.message
    assert ei.value.status_code == 400


def test_agent_id_and_key_validation(intake, ctx):
    with pytest.raises(IntakeError):
        intake.accept(ctx, msgs("x"), agent_id="")
    for bad_key in ("", "   ", 123):
        with pytest.raises(IntakeError):
            intake.accept(ctx, msgs("x"), agent_id="a", idempotency_key=bad_key)


# ---------- AC-023-1：同键重提受理一致 ----------


def test_idempotent_resubmit_same_task(intake, ctx, store, caplog):
    caplog.set_level(logging.INFO, logger="memserve.intake")
    r1 = intake.accept(ctx, msgs("幂等样本"), agent_id="a", idempotency_key="K")
    r2 = intake.accept(ctx, msgs("幂等样本"), agent_id="a", idempotency_key="K")
    assert (r2.task_id, r2.status) == (r1.task_id, r1.status)
    assert task_count(store) == 1 and idem_count(store) == 1
    reasons = [r.fields["reason"] for r in caplog.records]
    assert reasons == ["new", "idempotent_hit"]


# ---------- AC-023-2：窗口内内容去重（不同键 / 无键 / failed 拦截） ----------


def test_content_hash_dedup_different_keys(intake, ctx, store):
    r1 = intake.accept(ctx, msgs("相同内容"), agent_id="a", idempotency_key="K1")
    r2 = intake.accept(ctx, msgs("相同内容"), agent_id="a", idempotency_key="K2")
    assert r2.task_id == r1.task_id
    assert task_count(store) == 1  # 任务总数必须为 1


def test_content_hash_dedup_no_keys(intake, ctx, store):
    r1 = intake.accept(ctx, msgs("无键去重"), agent_id="a")
    r2 = intake.accept(ctx, msgs("无键去重"), agent_id="a")
    assert r2.task_id == r1.task_id and task_count(store) == 1


def test_failed_task_hash_hit_intercepted(intake, ctx, store):
    # D-7：failed 在窗口内同样拦截（恢复路径是控制台重跑，不是重新 add）
    r1 = intake.accept(ctx, msgs("失败拦截"), agent_id="a")
    TaskRepo(store).update_task(r1.task_id, {"status": "failed"})
    r2 = intake.accept(ctx, msgs("失败拦截"), agent_id="a", idempotency_key="K-other")
    assert r2.task_id == r1.task_id and task_count(store) == 1


# ---------- AC-023-3：24h 窗口期满可再提取（边界 >= 含等号） ----------


def test_window_expiry_allows_new_task(intake, ctx, clock, store):
    r1 = intake.accept(ctx, msgs("窗口样本"), agent_id="a")
    clock.advance(25 * H)
    r2 = intake.accept(ctx, msgs("窗口样本"), agent_id="a")
    assert r2.task_id != r1.task_id and task_count(store) == 2


def test_window_boundary_inclusive(intake, ctx, clock, store):
    # 03 §2.5 冻结口径 created_at >= now-24h：恰好 24h 仍命中
    r1 = intake.accept(ctx, msgs("边界样本"), agent_id="a")
    clock.advance(24 * H)
    r2 = intake.accept(ctx, msgs("边界样本"), agent_id="a")
    assert r2.task_id == r1.task_id and task_count(store) == 1
    clock.advance(1)  # 24h + 1ms → 出窗
    r3 = intake.accept(ctx, msgs("边界样本"), agent_id="a")
    assert r3.task_id != r1.task_id and task_count(store) == 2


# ---------- AC-023-4：键保留期 7d，过期竞态删旧建新（D-8） ----------


def test_key_retention_6d_hit_8d_new(intake, ctx, clock, store):
    r1 = intake.accept(ctx, msgs("保留期样本"), agent_id="a", idempotency_key="K")
    clock.advance(6 * D)
    r2 = intake.accept(ctx, msgs("保留期样本"), agent_id="a", idempotency_key="K")
    assert r2.task_id == r1.task_id and task_count(store) == 1
    clock.advance(2 * D)  # T0+8d，过 7d 保留期
    r3 = intake.accept(ctx, msgs("保留期样本"), agent_id="a", idempotency_key="K")
    assert r3.task_id != r1.task_id and task_count(store) == 2
    # 过期竞态：旧记录已删、新记录绑定新任务（同事务，D-8）
    assert idem_count(store) == 1
    rec = store.connection().execute(
        "SELECT task_id FROM idempotency_records WHERE idempotency_key = 'K'"
    ).fetchone()
    assert rec["task_id"] == r3.task_id


def test_restart_persistence(tmp_path, cfg, clock, ctx):
    # AC-023-4 存储前提：重启后幂等记录可重读（01 §9.2 项 6 的 M03 面）
    path = tmp_path / "restart.db"
    s1 = Store(path)
    r1 = Intake(s1, cfg, clock).accept(ctx, msgs("重启样本"), agent_id="a", idempotency_key="K")
    s1.close()
    s2 = Store(path)
    try:
        r2 = Intake(s2, cfg, clock).accept(ctx, msgs("重启样本"), agent_id="a", idempotency_key="K")
        assert r2.task_id == r1.task_id
    finally:
        s2.close()


# ---------- 优先级与作用域（口径②） ----------


def test_idempotency_priority_over_hash(intake, ctx, store):
    # 同时命中以幂等键为准：K1 命中返回首次任务，即使本次内容不同
    r1 = intake.accept(ctx, msgs("内容A"), agent_id="a", idempotency_key="K1")
    r2 = intake.accept(ctx, msgs("内容A"), agent_id="a", idempotency_key="K2")  # hash 命中
    r3 = intake.accept(ctx, msgs("内容B"), agent_id="a", idempotency_key="K1")  # 键命中优先
    assert r2.task_id == r3.task_id == r1.task_id
    assert task_count(store) == 1  # 内容B 未建任务


@pytest.mark.parametrize(
    "override",
    [{"user_id": "u2"}, {"agent_id": "a2"}, {"namespace": "ns-b"}],
)
def test_cross_scope_same_key_two_tasks(intake, ctx, store, override):
    # 作用域 = ns+user+agent：跨作用域同 key 不跨租户去重
    other = dataclasses.replace(ctx, **override) if "agent_id" not in override else ctx
    agent = override.get("agent_id", "a")
    r1 = intake.accept(ctx, msgs("跨作用域"), agent_id="a", idempotency_key="K")
    r2 = intake.accept(other, msgs("跨作用域"), agent_id=agent, idempotency_key="K")
    assert r2.task_id != r1.task_id and task_count(store) == 2


def test_cross_scope_hash_no_dedup(intake, ctx, store):
    other = dataclasses.replace(ctx, user_id="u2")
    intake.accept(ctx, msgs("同内容不同user"), agent_id="a")
    intake.accept(other, msgs("同内容不同user"), agent_id="a")
    assert task_count(store) == 2


# ---------- content_hash 规范化（口径①） ----------


def test_hash_key_order_insensitive(intake, ctx, store):
    m1 = [{"role": "user", "text": "键序样本"}]
    m2 = [{"text": "键序样本", "role": "user"}]  # 字典键顺序不同
    assert compute_content_hash(m1) == compute_content_hash(m2)
    r1 = intake.accept(ctx, m1, agent_id="a")
    r2 = intake.accept(ctx, m2, agent_id="a")
    assert r2.task_id == r1.task_id and task_count(store) == 1


def test_hash_leading_trailing_whitespace_stripped(intake, ctx, store):
    assert compute_content_hash(msgs("  空白样本  ")) == compute_content_hash(msgs("空白样本"))
    r1 = intake.accept(ctx, msgs("  空白样本  "), agent_id="a")
    r2 = intake.accept(ctx, msgs("空白样本"), agent_id="a")
    assert r2.task_id == r1.task_id and task_count(store) == 1


def test_hash_internal_whitespace_preserved(intake, ctx, store):
    # 内部空白不压缩（保语义）：不同内部空白 = 不同内容
    assert compute_content_hash(msgs("a  b")) != compute_content_hash(msgs("a b"))
    intake.accept(ctx, msgs("a  b"), agent_id="a")
    intake.accept(ctx, msgs("a b"), agent_id="a")
    assert task_count(store) == 2


def test_hash_format_and_scope_exclusion():
    h = compute_content_hash(msgs("样本"))
    assert re.fullmatch(r"[0-9a-f]{64}", h)
    # 输入仅 messages：函数不接收作用域，同 messages 恒同 hash
    assert h == compute_content_hash(msgs("样本"))


def test_stored_messages_keep_original_text(intake, ctx, store):
    # hash 用 strip 规范化，但落库原文保留首尾空白（溯源保真）
    original = msgs("  原文保真  ")
    r = intake.accept(ctx, original, agent_id="a")
    row = TaskRepo(store).get_task("ns-a", "u", "a", r.task_id)
    assert row["messages"] == original


# ---------- 对外同构、对内日志三分（口径⑤） ----------


def test_external_response_identical_three_cases(intake, ctx):
    r_new = intake.accept(ctx, msgs("同构样本"), agent_id="a", idempotency_key="K1")
    r_idem = intake.accept(ctx, msgs("同构样本"), agent_id="a", idempotency_key="K1")
    r_hash = intake.accept(ctx, msgs("同构样本"), agent_id="a", idempotency_key="K2")
    assert {f.name for f in dataclasses.fields(AcceptResult)} == {"task_id", "status"}
    for r in (r_new, r_idem, r_hash):
        assert r.status == "accepted"
        assert not hasattr(r, "reason")  # 不暴露命中原因
    assert r_idem.task_id == r_hash.task_id == r_new.task_id


def test_log_reasons_three_way(intake, ctx, caplog):
    caplog.set_level(logging.INFO, logger="memserve.intake")
    r1 = intake.accept(ctx, msgs("日志样本"), agent_id="a", idempotency_key="K1")
    intake.accept(ctx, msgs("日志样本"), agent_id="a", idempotency_key="K1")
    intake.accept(ctx, msgs("日志样本"), agent_id="a", idempotency_key="K2")
    reasons = [r.fields["reason"] for r in caplog.records]
    assert reasons == ["new", "idempotent_hit", "content_hash_hit"]
    assert all(r.fields["task_id"] == r1.task_id for r in caplog.records)


# ---------- 并发：同键 / 同内容并发只产生 1 个任务 ----------


@pytest.mark.parametrize("with_key", [True, False])
def test_concurrent_submits_single_task(intake, ctx, store, with_key):
    barrier = threading.Barrier(2)
    results, errors = [], []

    def submit():
        try:
            barrier.wait(timeout=5)
            key = "K-concurrent" if with_key else None
            results.append(intake.accept(ctx, msgs("并发样本"), agent_id="a", idempotency_key=key))
        except Exception as exc:  # noqa: BLE001 —— 记录一切异常供断言
            errors.append(exc)

    threads = [threading.Thread(target=submit) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errors
    assert len(results) == 2
    assert results[0].task_id == results[1].task_id
    assert task_count(store) == 1
    if with_key:
        assert idem_count(store) == 1