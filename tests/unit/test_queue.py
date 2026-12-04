"""M04 队列与调度单测（T2.4）。

AC 覆盖：005-1（启动无条件回收，先于监听锚点在 test_bootstrap.py）/
005-2（FakeClock 完整退避序列 2/4/8/16/32 + 超限 failed）/ 005-3（不可重试直接 failed，
retry_count=0）/ 005-6（租约精确 300s + 超时回收 + 续约，与启动回收两条路径）/
002-4（重试全程 7 字段可查 + null 语义）/ 024-5（重跑成功 retain_until 90d 重算）。
requeue 仅 failed → pending（其余 409 / 原文清理 409 Q-A2 文案）；并发领取唯一；
解耦约束 1 静态检查（queue/scheduler 禁 import worker/extract）。
"""

from __future__ import annotations

import hashlib
import re
import threading
from pathlib import Path

import pytest

from memserve.ingest.queue import RERUN_PURGED_MESSAGE, QueueError, TaskQueue
from memserve.ingest.scheduler import Scheduler, recover_running_tasks
from memserve.llm.errors import ErrorType
from memserve.runtime.config import Config
from memserve.runtime.repositories import TaskRepo, new_ulid

REPO_ROOT = Path(__file__).resolve().parents[2]
D = 86_400_000
SEVEN = {"status", "retry_count", "next_retry_at", "error_type",
         "created_at", "lease_expires_at", "last_error_at"}


@pytest.fixture
def cfg() -> Config:
    return Config()  # 默认：退避 2s×2 上限 5 / 租约 300s / failed 7d / extracted 90d


@pytest.fixture
def queue(store, cfg) -> TaskQueue:
    return TaskQueue(store, cfg)


def seed_task(store, clock, label: str, status: str = "pending", **updates) -> str:
    tid = new_ulid(clock)
    TaskRepo(store).insert_task(
        task_id=tid, namespace="ns", user_id="u", agent_id="a",
        content_hash=hashlib.sha256(label.encode()).hexdigest(),
        created_at=clock.now_ms(), messages=[{"role": "user", "text": label}], status=status,
    )
    if updates:
        TaskRepo(store).update_task(tid, updates)
    return tid


# ---------- AC-005-2：完整退避序列（精确断言，不只验第一次） ----------


def test_backoff_full_sequence(queue, store, clock):
    tid = seed_task(store, clock, "退避序列")
    assert queue.claim_due(clock.now_ms())["task_id"] == tid
    for k, interval in enumerate([2000, 4000, 8000, 16000, 32000], 1):
        fail_at = clock.now_ms()
        assert queue.report_failure(tid, ErrorType.SERVER_ERROR, fail_at) == "pending"
        f = queue.status_fields(tid)
        assert f["retry_count"] == k
        assert f["next_retry_at"] - f["last_error_at"] == interval  # 精确，容差 0
        assert f["last_error_at"] == fail_at
        assert f["error_type"] == "http_5xx"  # 存储码（两层映射）
        assert f["lease_expires_at"] is None  # 非 running 为 null
        clock.advance(interval - 1)
        assert queue.claim_due(clock.now_ms()) is None  # 退避未到期不可领取
        clock.advance(1)
        assert queue.claim_due(clock.now_ms())["task_id"] == tid  # 恰好到期（<=）可领取
    # 第 6 次失败：重试超限 → failed，retry_count 保持上限
    assert queue.report_failure(tid, ErrorType.SERVER_ERROR, clock.now_ms()) == "failed"
    f = queue.status_fields(tid)
    assert f["status"] == "failed" and f["retry_count"] == 5
    assert f["next_retry_at"] is None
    row = TaskRepo(store).get_task_admin("ns", tid)
    assert row["retain_until"] == clock.now_ms() + 7 * D  # failed 7d


def test_retry_max_configurable(store, clock):
    # AC-016-2 #7：上限 5 → 2，调用数 = 3（1 首次 + 2 重试）后 failed
    q = TaskQueue(store, Config(queue={"retry_max": 2}))
    tid = seed_task(store, clock, "上限可配")
    for expected in ("pending", "pending", "failed"):
        assert q.claim_due(clock.now_ms())["task_id"] == tid
        assert q.report_failure(tid, ErrorType.SERVER_ERROR, clock.now_ms()) == expected
        clock.advance(10_000)  # 越过退避等待，下次可领取
    assert q.status_fields(tid)["retry_count"] == 2


def test_backoff_base_multiplier_configurable(store, clock):
    # AC-016-2 #6：基数/倍率 2s/2 → 1s/3，序列 1/3/9/27/81s
    q = TaskQueue(store, Config(queue={"retry_base_seconds": 1, "retry_multiplier": 3}))
    tid = seed_task(store, clock, "退避可配")
    for interval in (1000, 3000, 9000):
        q.claim_due(clock.now_ms())
        fail_at = clock.now_ms()
        q.report_failure(tid, ErrorType.TIMEOUT, fail_at)
        f = q.status_fields(tid)
        assert f["next_retry_at"] - f["last_error_at"] == interval
        clock.advance(interval)


# ---------- AC-005-3：不可重试直接 failed ----------


@pytest.mark.parametrize(
    ("kind", "storage"),
    [(ErrorType.BAD_REQUEST, "http_400"), (ErrorType.CONTENT_VIOLATION, "content_violation")],
)
def test_non_retryable_immediate_failed(queue, store, clock, kind, storage):
    tid = seed_task(store, clock, f"不可重试{storage}")
    queue.claim_due(clock.now_ms())
    assert queue.report_failure(tid, kind, clock.now_ms()) == "failed"
    f = queue.status_fields(tid)
    assert f["retry_count"] == 0  # 无重试
    assert f["error_type"] == storage
    assert f["next_retry_at"] is None
    assert queue.claim_due(clock.now_ms()) is None  # 不再可领取


def test_failure_report_requires_running(queue, store, clock):
    tid = seed_task(store, clock, "非running上报")
    with pytest.raises(QueueError) as ei:
        queue.report_failure(tid, ErrorType.SERVER_ERROR, clock.now_ms())
    assert ei.value.status_code == 409 and ei.value.code == "invalid_state"


# ---------- AC-005-1：启动回收无条件（与租约路径区分） ----------


def test_startup_recovery_unconditional(queue, store, clock):
    now = clock.now_ms()
    p = seed_task(store, clock, "退避中pending", next_retry_at=now + 99_000)
    r = seed_task(store, clock, "租约未到期running", status="running", lease_expires_at=now + 300_000)
    e = seed_task(store, clock, "终态extracted", status="extracted")
    assert queue.recover_running() == 1  # 只动 running，无条件（租约未到期也回收）
    fr = queue.status_fields(r)
    assert fr["status"] == "pending" and fr["lease_expires_at"] is None
    fp = queue.status_fields(p)
    assert fp["status"] == "pending" and fp["next_retry_at"] == now + 99_000  # 退避保留
    assert queue.status_fields(e)["status"] == "extracted"  # 终态不动


def test_recovery_hook_protocol(store, cfg, clock):
    tid = seed_task(store, clock, "钩子回收", status="running", lease_expires_at=clock.now_ms() + 300_000)
    assert recover_running_tasks(store, cfg, clock) == 1
    assert queue_status(store, tid) == "pending"


def queue_status(store, tid) -> str:
    return store.connection().execute(
        "SELECT status FROM tasks WHERE task_id = ?", (tid,)
    ).fetchone()[0]


# ---------- AC-005-6：租约精确 / 超时回收 / 续约（第二条路径） ----------


def test_lease_exact_and_expiry_recovery(queue, store, clock):
    tid = seed_task(store, clock, "租约回收")
    t1 = clock.now_ms()
    queue.claim_due(t1)
    assert queue.status_fields(tid)["lease_expires_at"] == t1 + 300_000  # 精确 300s
    assert queue.recover_expired_leases(t1 + 299_999) == 0  # 未到期不动
    clock.advance(300_000)
    assert queue.recover_expired_leases(clock.now_ms()) == 1  # <= 边界含等号
    f = queue.status_fields(tid)
    assert f["status"] == "pending" and f["lease_expires_at"] is None
    t2 = clock.now_ms()
    assert queue.claim_due(t2)["task_id"] == tid  # 重新领取
    assert t2 - (t1 + 300_000) <= 30_000  # AC-005-6 ≤30s


def test_lease_renewal_extends(queue, store, clock):
    tid = seed_task(store, clock, "续约")
    t1 = clock.now_ms()
    queue.claim_due(t1)
    clock.advance(200_000)
    assert queue.renew(tid, clock.now_ms()) is True
    assert queue.status_fields(tid)["lease_expires_at"] == t1 + 200_000 + 300_000
    clock.advance(100_001)  # 越过原租约，未越新租约
    assert queue.recover_expired_leases(clock.now_ms()) == 0
    assert queue.renew(tid, clock.now_ms()) is True  # running 才可续约
    queue.complete(tid, clock.now_ms())
    assert queue.renew(tid, clock.now_ms()) is False  # 终态不可续约


def test_two_recovery_paths_distinct(queue, store, clock):
    # 启动回收无条件 vs 租约回收只看时刻——同一数据集两种结果
    now = clock.now_ms()
    tid = seed_task(store, clock, "两路径", status="running", lease_expires_at=now + 300_000)
    assert queue.recover_expired_leases(now) == 0
    assert queue.recover_running() == 1
    assert queue_status(store, tid) == "pending"


# ---------- AC-002-4：重试全程 7 字段可查 + null 语义 ----------


def test_status_queryable_through_lifecycle(queue, store, clock):
    tid = seed_task(store, clock, "全程可查")
    f = queue.status_fields(tid)
    assert set(f) == SEVEN  # 恰 7 字段
    assert f["status"] == "pending" and f["next_retry_at"] is None and f["error_type"] is None
    queue.claim_due(clock.now_ms())
    f = queue.status_fields(tid)
    assert f["status"] == "running" and f["lease_expires_at"] is not None
    assert f["next_retry_at"] is None  # 领取清退避字段（非退避等待为 null）
    queue.report_failure(tid, ErrorType.RATE_LIMIT, clock.now_ms())
    f = queue.status_fields(tid)
    assert f["status"] == "pending" and f["next_retry_at"] is not None  # 退避等待可查
    assert f["error_type"] == "http_429"
    queue.claim_due(clock.now_ms() + 2000)
    queue.report_failure(tid, ErrorType.BAD_REQUEST, clock.now_ms())
    f = queue.status_fields(tid)
    assert f["status"] == "failed" and f["lease_expires_at"] is None
    assert queue.status_fields("Z" * 26) is None  # 不存在 → None（路由层 404）


# ---------- requeue：仅 failed → pending ----------


def test_requeue_failed_to_pending(queue, store, clock):
    tid = seed_task(store, clock, "重跑")
    queue.claim_due(clock.now_ms())
    queue.report_failure(tid, ErrorType.SERVER_ERROR, clock.now_ms())  # pending k=1
    queue.claim_due(clock.now_ms() + 2000)
    queue.report_failure(tid, ErrorType.BAD_REQUEST, clock.now_ms())  # failed
    queue.requeue(tid)
    f = queue.status_fields(tid)
    assert f["status"] == "pending" and f["retry_count"] == 0  # 重试预算重置
    assert f["next_retry_at"] is None and f["lease_expires_at"] is None
    row = TaskRepo(store).get_task_admin("ns", tid)
    assert row["retain_until"] is None  # 非终态恒 NULL
    assert row["error_type"] == "http_400"  # 错误历史保留供诊断
    assert queue.claim_due(clock.now_ms())["task_id"] == tid  # 立即可领取


@pytest.mark.parametrize("status", ["pending", "running", "extracted"])
def test_requeue_non_failed_409(queue, store, clock, status):
    tid = seed_task(store, clock, f"非failed{status}", status=status)
    with pytest.raises(QueueError) as ei:
        queue.requeue(tid)
    assert ei.value.status_code == 409 and ei.value.code == "invalid_state"
    assert status in ei.value.message


def test_requeue_purged_409_actionable_message(queue, store, clock):
    # Q-A2：原文已清理的 failed 重跑 → 409 + 可操作提示（逐字）
    tid = seed_task(store, clock, "原文已清理", status="failed")
    TaskRepo(store).update_task(tid, {"messages": None})
    with pytest.raises(QueueError) as ei:
        queue.requeue(tid)
    assert ei.value.status_code == 409
    assert ei.value.message == RERUN_PURGED_MESSAGE
    assert "POST /v1/add" in ei.value.message


def test_requeue_missing_404(queue):
    with pytest.raises(QueueError) as ei:
        queue.requeue("Z" * 26)
    assert ei.value.status_code == 404 and ei.value.code == "not_found"


# ---------- AC-024-5：重跑成功 retain_until 90d 重算 ----------


def test_retain_until_recomputed_after_rerun(queue, store, clock):
    tid = seed_task(store, clock, "保留期重算")
    t0 = clock.now_ms()
    queue.claim_due(t0)
    queue.report_failure(tid, ErrorType.BAD_REQUEST, t0)
    assert TaskRepo(store).get_task_admin("ns", tid)["retain_until"] == t0 + 7 * D
    clock.advance(6 * D)
    queue.requeue(tid)
    now = clock.now_ms()
    queue.claim_due(now)
    assert queue.complete(tid, now) is True
    row = TaskRepo(store).get_task_admin("ns", tid)
    assert row["status"] == "extracted"
    assert row["retain_until"] == now + 90 * D  # 重算 90d
    clock.advance(2 * D)  # T0+8d，越过旧 7d 期限
    row = TaskRepo(store).get_task_admin("ns", tid)
    assert row["retain_until"] > clock.now_ms()  # 不提前删除
    assert row["messages"] is not None


def test_complete_requires_running(queue, store, clock):
    tid = seed_task(store, clock, "非running完成")
    assert queue.complete(tid, clock.now_ms()) is False


# ---------- 领取：FIFO 与并发唯一 ----------


def test_claim_fifo_order(queue, store, clock):
    t1 = seed_task(store, clock, "先建")
    clock.advance(10)
    t2 = seed_task(store, clock, "后建")
    assert queue.claim_due(clock.now_ms())["task_id"] == t1
    assert queue.claim_due(clock.now_ms())["task_id"] == t2
    assert queue.claim_due(clock.now_ms()) is None


def test_claim_guard_rejects_stale_candidate_in_backoff(store, clock, monkeypatch):
    """T2.9 集成暴露竞态的确定性回归：B 持陈旧候选（SELECT 时到期），A 已完成
    「失败→退避」提交，B 的守卫 UPDATE 迟到执行——必须拒绝，不得跳过退避。"""
    q = TaskQueue(store, Config())
    tid = seed_task(store, clock, "竞态退避")
    now = clock.now_ms()
    q.claim_due(now)
    q.report_failure(tid, ErrorType.SERVER_ERROR, now)  # pending k=1 next=now+2000
    real_conn = store.connection()
    calls = {"n": 0}

    class StaleConn:
        @property
        def in_transaction(self):
            return real_conn.in_transaction

        def execute(self, sql, params=()):
            if sql.startswith("SELECT task_id FROM tasks WHERE status = 'pending'"):
                calls["n"] += 1
                if calls["n"] == 1:
                    return real_conn.execute("SELECT ? AS task_id", (tid,))  # 陈旧候选
                return real_conn.execute(sql, params)  # 重选走真实查询
            return real_conn.execute(sql, params)

    monkeypatch.setattr(store, "connection", lambda: StaleConn())
    assert q.claim_due(now) is None  # 守卫复查到期谓词 → 拒绝提前领取
    f = q.status_fields(tid)
    assert f["status"] == "pending" and f["next_retry_at"] == now + 2000  # 退避保留


def test_concurrent_claim_exactly_one(queue, store, clock):
    seed_task(store, clock, "并发领取")
    now = clock.now_ms()
    barrier = threading.Barrier(2)
    results = []

    def claim():
        barrier.wait(timeout=5)
        results.append(queue.claim_due(now))

    threads = [threading.Thread(target=claim) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    claimed = [r for r in results if r is not None]
    assert len(claimed) == 1  # 同一任务只被一个线程领取


# ---------- 调度器与解耦约束 ----------


def test_scheduler_run_once_recovers_expired(store, cfg, clock):
    now = clock.now_ms()
    tid = seed_task(store, clock, "调度回收", status="running", lease_expires_at=now - 1)
    sched = Scheduler(store, cfg, clock)
    assert sched.run_once() == 1
    assert queue_status(store, tid) == "pending"
    assert sched.run_once() == 0  # 幂等：无过期租约再扫为 0


def test_scheduler_start_stop(store, cfg, clock):
    sched = Scheduler(store, cfg, clock)
    sched.start()
    sched.start()  # 幂等
    sched.stop(timeout=2)
    assert sched._thread is None


def test_decoupling_no_worker_import():
    # 解耦约束 1：M04 禁 import worker/extract（避免 M04↔M06 循环依赖）
    pattern = re.compile(r"^\s*(from|import)\s+[^\n]*\b(worker|extract)\b", re.M)
    for name in ("queue.py", "scheduler.py"):
        text = (REPO_ROOT / "memserve" / "ingest" / name).read_text(encoding="utf-8")
        assert not pattern.search(text), f"{name} 违反解耦约束 1（禁 import worker/extract）"