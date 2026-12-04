"""M06 提取流水线单测（T2.6）。

AC 覆盖：003-1（四字段缺失拒收，5 候选 1 入库）/ 003-2（39 丢弃 40 通过）/
003-3（type 三元枚举）/ 003-4（source_ref 回查路径）/ 015-1（tags 0..5 截断）。
importance 边界：0/100/-1/101/非整数（超范围拒绝不 clamp，caplog 断言）；
worker 失败上报两路径（存储码落库断言）；并发 2 worker 不重复处理（README 约定 ≥2）；
CandidateHandler Protocol 边界（PassthroughHandler 临时实现标注）。
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time

import pytest

from memserve.ingest.extract import extract_valid_candidates
from memserve.ingest.worker import CandidateHandler, ExtractWorker, PassthroughHandler, WorkerPool
from memserve.llm.errors import ErrorType, to_storage_code
from memserve.llm.mock import Fault
from memserve.runtime.config import Config
from memserve.runtime.repositories import MemoryRepo, TaskRepo, new_ulid

MESSAGES = [{"role": "user", "text": "我喜欢 Vue"}, {"role": "assistant", "text": "好的"}]
TASK_ID = "T" * 26
D = 86_400_000


def raw_candidate(**over) -> dict:
    base = {"type": "preference_identity", "content": "用户喜欢 Vue",
            "importance": 80, "source_quote": "我喜欢 Vue", "tags": ["前端"]}
    base.update(over)
    return base


def run_extract(raw, threshold=0.4, tags_max=5, messages=None):
    return extract_valid_candidates(
        raw, task_id=TASK_ID, messages=messages or MESSAGES,
        importance_threshold=threshold, auto_tags_max=tags_max,
    )


def seed_task(store, clock, label="任务", messages=MESSAGES) -> str:
    tid = new_ulid(clock)
    TaskRepo(store).insert_task(
        task_id=tid, namespace="ns", user_id="u", agent_id="a",
        content_hash=hashlib.sha256(label.encode()).hexdigest(),
        created_at=clock.now_ms(), messages=messages,
    )
    return tid


@pytest.fixture
def wcfg() -> Config:
    return Config()  # extract 默认 0.4/5；internal.worker_concurrency 默认 2


@pytest.fixture
def handler(store, clock) -> PassthroughHandler:
    return PassthroughHandler(store, clock)


@pytest.fixture
def worker(store, wcfg, clock, gateway, handler) -> ExtractWorker:
    return ExtractWorker(store, wcfg, clock, gateway, handler)


# ---------- AC-003-1：四字段契约（纯函数，不依赖 worker/M04） ----------


@pytest.mark.parametrize("source_form", ["quote", "ref"])
def test_ac003_1_five_candidates_one_valid(source_form):
    complete = raw_candidate()
    if source_form == "ref":
        # AC 注入形态：结构化 source_ref（session_id 将被 M06 覆写为 task_id）
        complete = raw_candidate(source_ref={
            "session_id": "X" * 26, "message_locator": "msg[0]",
            "snippet": "我喜欢 Vue", "resolvable": True, "expired_at": None,
        })
        del complete["source_quote"]
    missing = []
    for field in ("type", "content", "importance", "source_quote"):
        c = raw_candidate()
        del c[field]
        missing.append(c)
    out = run_extract([complete, *missing])
    assert len(out) == 1
    assert out[0]["content"] == "用户喜欢 Vue"


def test_non_dict_candidate_rejected():
    assert run_extract(["not-dict", 42, None]) == []
    assert run_extract([]) == []


# ---------- AC-003-2：importance 归一化与阈值 ----------


@pytest.mark.parametrize(("raw_value", "expected_count"), [(39, 0), (40, 1)])
def test_ac003_2_threshold_boundary(raw_value, expected_count):
    out = run_extract([raw_candidate(importance=raw_value)])
    assert len(out) == expected_count
    if out:
        assert out[0]["importance"] == 0.4  # 40/100 归一


@pytest.mark.parametrize(
    ("value", "outcome"),
    [(0, "dropped"), (100, "pass"), (-1, "rejected"), (101, "rejected"),
     (80.5, "rejected"), ("80", "rejected"), (True, "rejected")],
)
def test_importance_boundaries(value, outcome, caplog):
    caplog.set_level(logging.WARNING, logger="memserve.extract")
    out = run_extract([raw_candidate(importance=value)])
    if outcome == "pass":
        assert len(out) == 1 and out[0]["importance"] == 1.0
    elif outcome == "dropped":
        assert out == []  # 0 合法但低于阈值丢弃
    else:
        assert out == []  # 超范围/非整数拒绝，不 clamp
        if value in (-1, 101):
            reasons = [r.fields["reason"] for r in caplog.records]
            assert "importance_out_of_range" in reasons  # 拒绝有日志


def test_threshold_configurable():
    assert run_extract([raw_candidate(importance=59)], threshold=0.6) == []
    assert len(run_extract([raw_candidate(importance=60)], threshold=0.6)) == 1


# ---------- AC-003-3：type 枚举 ----------


@pytest.mark.parametrize("mtype", ["preference_identity", "project_context", "conversation_conclusion"])
def test_ac003_3_valid_types(mtype):
    out = run_extract([raw_candidate(type=mtype)])
    assert len(out) == 1 and out[0]["type"] == mtype


def test_ac003_3_invalid_type_rejected():
    assert run_extract([raw_candidate(type="invalid_type")]) == []


# ---------- AC-015-1：tags 0..5 截断 ----------


@pytest.mark.parametrize(("n", "expected"), [(0, 0), (3, 3), (5, 5), (6, 5), (8, 5)])
def test_ac015_1_tags_truncation(n, expected):
    out = run_extract([raw_candidate(tags=[f"t{i}" for i in range(n)])])
    assert len(out) == 1
    assert len(out[0]["tags"]) == expected  # 超限截断不报错


def test_tags_dedup_and_validation():
    out = run_extract([raw_candidate(tags=["a", "a", "b"])])
    assert out[0]["tags"] == ["a", "b"]
    assert run_extract([raw_candidate(tags="not-list")]) == []
    assert run_extract([raw_candidate(tags=[1, 2])]) == []
    c = raw_candidate()
    del c["tags"]  # tags 可选，缺省 → []
    assert run_extract([c])[0]["tags"] == []


# ---------- AC-003-4：source_ref 生成与回查 ----------


def test_ac003_4_source_ref_from_quote():
    out = run_extract([raw_candidate()])
    sr = out[0]["source_ref"]
    assert sr["session_id"] == TASK_ID  # 恒 = task_id（Q2）
    assert sr["message_locator"] == "msg[0]"
    assert sr["snippet"] == "我喜欢 Vue"
    assert sr["snippet"] in MESSAGES[0]["text"]  # 回查：snippet ⊆ messages[i].text
    assert sr["resolvable"] is True and sr["expired_at"] is None


def test_source_quote_locates_second_message():
    out = run_extract([raw_candidate(source_quote="好的")])
    assert out[0]["source_ref"]["message_locator"] == "msg[1]"


def test_source_quote_not_found_rejected():
    assert run_extract([raw_candidate(source_quote="不存在的句子")]) == []


def test_injected_source_ref_validation():
    good = raw_candidate(source_ref={"session_id": "X" * 26, "message_locator": "msg[1]",
                                     "snippet": None, "resolvable": True, "expired_at": None})
    del good["source_quote"]
    out = run_extract([good])
    assert out[0]["source_ref"]["session_id"] == TASK_ID  # 注入 session_id 被覆写
    assert out[0]["source_ref"]["snippet"] is None  # locator 有效时 snippet 可空
    bad_loc = raw_candidate(source_ref={"message_locator": "msg[9]", "snippet": None})
    del bad_loc["source_quote"]
    assert run_extract([bad_loc]) == []
    bad_snip = raw_candidate(source_ref={"message_locator": "msg[0]", "snippet": "不是子串"})
    del bad_snip["source_quote"]
    assert run_extract([bad_snip]) == []


# ---------- worker：成功路径与失败上报 ----------


def test_worker_success_path(worker, store, clock, mock):
    tid = seed_task(store, clock)
    mock.script_extract([raw_candidate()])
    assert worker.run_once() is True
    task = TaskRepo(store).get_task_admin("ns", tid)
    assert task["status"] == "extracted"
    assert task["retain_until"] == clock.now_ms() + 90 * D
    mems = MemoryRepo(store).list_memories("ns", "u", "a")
    assert len(mems) == 1
    m = mems[0]
    assert m["importance"] == 0.8 and m["tags"] == ["前端"]
    assert m["source_ref"]["session_id"] == tid  # 记忆 → source_task_id → 原文回查
    assert m["source_task_id"] == tid
    original = TaskRepo(store).get_task_admin("ns", tid)["messages"]
    assert m["source_ref"]["snippet"] in original[0]["text"]


def test_worker_five_candidates_one_memory(worker, store, clock, mock):
    tid = seed_task(store, clock)
    missing = []
    for field in ("type", "content", "importance", "source_quote"):
        c = raw_candidate(content=f"缺{field}")
        del c[field]
        missing.append(c)
    mock.script_extract([raw_candidate(), *missing])
    worker.run_once()
    assert len(MemoryRepo(store).list_memories("ns", "u", "a")) == 1
    assert TaskRepo(store).get_task_admin("ns", tid)["status"] == "extracted"


def test_worker_zero_candidates_extracted(worker, store, clock, mock):
    tid = seed_task(store, clock)
    mock.script_extract([])  # 零候选（mock 契约 Q2）
    worker.run_once()
    assert TaskRepo(store).get_task_admin("ns", tid)["status"] == "extracted"
    assert MemoryRepo(store).list_memories("ns", "u", "a") == []


@pytest.mark.parametrize(
    ("kind", "expected_status", "retry_count"),
    [(ErrorType.SERVER_ERROR, "pending", 1), (ErrorType.BAD_REQUEST, "failed", 0)],
)
def test_worker_failure_paths_storage_code(worker, store, clock, mock, kind, expected_status, retry_count):
    tid = seed_task(store, clock, f"失败{kind.value}")
    mock.rule_extract(lambda m: True, Fault(kind, persistent=True))
    worker.run_once()
    task = TaskRepo(store).get_task_admin("ns", tid)
    assert task["status"] == expected_status
    assert task["error_type"] == to_storage_code(kind)  # 存储码落库（两层映射）
    assert task["retry_count"] == retry_count
    if expected_status == "pending":
        assert task["next_retry_at"] is not None  # 退避等待
    else:
        assert task["next_retry_at"] is None


def test_worker_empty_queue_returns_false(worker):
    assert worker.run_once() is False


def test_worker_purged_messages_non_retryable(worker, store, clock):
    tid = seed_task(store, clock, "原文缺失", messages=None)
    worker.run_once()
    task = TaskRepo(store).get_task_admin("ns", tid)
    assert task["status"] == "failed"
    assert task["error_type"] == "http_400"  # 永久错误不可重试


# ---------- CandidateHandler Protocol 边界 ----------


def test_worker_depends_on_protocol_not_impl(store, wcfg, clock, gateway, mock):
    captured = {}

    class RecordingHandler:
        def __call__(self, candidates: list[dict], *, task: dict) -> None:
            captured["candidates"] = candidates
            captured["task"] = task

    tid = seed_task(store, clock)
    mock.script_extract([raw_candidate()])
    w = ExtractWorker(store, wcfg, clock, gateway, RecordingHandler())
    w.run_once()
    assert captured["task"]["task_id"] == tid
    assert captured["candidates"][0]["importance"] == 0.8  # 交给 handler 的已是归一形态
    assert MemoryRepo(store).list_memories("ns", "u", "a") == []  # handler 替代了直通写库


def test_passthrough_marked_test_only():
    # T2.7 起标注仅测试用，生产装配必须注入 Router（docstring 明示）
    assert "仅测试用" in PassthroughHandler.__doc__
    assert "Router" in PassthroughHandler.__doc__


# ---------- 并发：2 worker 不重复处理同一任务（README 约定 ≥2） ----------


def test_concurrent_workers_distinct_tasks(store, clock, gateway, handler):
    cfg = Config(internal={"worker_concurrency": 2})  # 显式 ≥2，不依赖默认值
    t1 = seed_task(store, clock, "并发1", messages=[{"role": "user", "text": "并发样本一"}])
    t2 = seed_task(store, clock, "并发2", messages=[{"role": "user", "text": "并发样本二"}])
    workers = [ExtractWorker(store, cfg, clock, gateway, handler) for _ in range(2)]
    barrier = threading.Barrier(2)
    results = []

    def run(w):
        barrier.wait(timeout=5)
        results.append(w.run_once())

    threads = [threading.Thread(target=run, args=(w,)) for w in workers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert results == [True, True]
    tasks = TaskRepo(store)
    assert tasks.get_task_admin("ns", t1)["status"] == tasks.get_task_admin("ns", t2)["status"] == "extracted"
    mems = MemoryRepo(store).list_memories("ns", "u", "a", limit=10)
    assert len(mems) == 2  # 每任务恰 1 条（兜底提取），无重复处理
    assert {m["source_task_id"] for m in mems} == {t1, t2}
    assert {m["content"] for m in mems} == {"并发样本一", "并发样本二"}


def test_worker_pool_start_stop(store, clock, gateway, handler):
    cfg = Config(internal={"worker_concurrency": 2})
    pool = WorkerPool(store, cfg, clock, gateway, handler)
    assert pool.size == 2
    tid = seed_task(store, clock, "池任务")
    pool.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if TaskRepo(store).get_task_admin("ns", tid)["status"] == "extracted":
                break
            time.sleep(0.05)
        assert TaskRepo(store).get_task_admin("ns", tid)["status"] == "extracted"
    finally:
        pool.stop(timeout=2)


# ---------- 纯函数边界：extract.py 不依赖 worker/queue/store ----------


def test_extract_module_purity():
    from pathlib import Path
    text = (Path(__file__).resolve().parents[2] / "memserve" / "ingest" / "extract.py").read_text(encoding="utf-8")
    assert "from memserve" not in text and "import memserve" not in text  # 零业务依赖