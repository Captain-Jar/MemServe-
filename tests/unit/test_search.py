"""M12 检索服务单测（T3.3）：AC-010-1~5、AC-011-1~3、AC-012-1~3 各至少一个测试 + 反例。

注：任务文件写「AC-011-1~4」，经核对 00-需求文档.md:257-259 REQ-011 只有 3 条 AC（代码地图已记录）。

口径：
- 向量精确构造经 conftest make_vector（契约 §3.3，误差 <1e-5）；query 向量经 mock.set_vector 控制；
- 时间一律 FakeClock（D7）；token 计数参考实现独立调用 tiktoken（不与被测代码共用路径）；
- 浮点断言用容差（database_rules §6.4）；降级语义不变性用严格相等（T3.2 判据）。
"""

from __future__ import annotations

import itertools

import numpy as np
import pytest
import tiktoken

from memserve.adapters.context import AccessContext
from memserve.llm.errors import ErrorType
from memserve.llm.gateway import build_gateway
from memserve.llm.mock import Fault
from memserve.memory import lifecycle
from memserve.memory.scoring import composite_score, degraded_score
from memserve.retrieval.search import SearchError, SearchService
from memserve.runtime.config import Config
from memserve.runtime.repositories import MemoryRepo, TaskRepo, new_ulid
from memserve.runtime.vectors import VectorIndex

DIM = 4
U = np.array([1.0, 0.0, 0.0, 0.0], dtype="<f4")
QUERY = "查询词"  # 3 字符 → FTS trigram 路径
NS, USER, AGENT = "ns", "u", "a"
DAY_MS = 86_400_000
SIX_FIELDS = {"memory_id", "content", "type", "importance", "score", "source_ref"}
FIVE_FIELDS = {"memory_id", "content", "type", "importance", "source_ref"}


def _cfg(**overrides) -> Config:
    base = dict(internal={"mock": True}, embedding={"dim": DIM},
                namespaces={"declared": ["ns", "ns2"]}, tokenizer={"name": "cl100k_base"})
    base.update(overrides)
    return Config(**base)


@pytest.fixture
def scfg() -> Config:
    return _cfg()


@pytest.fixture
def gw(scfg, clock, store):
    return build_gateway(scfg, clock, store)


@pytest.fixture
def mock(gw):
    return gw.provider


@pytest.fixture
def index(store) -> VectorIndex:
    return VectorIndex(store, expected_dim=DIM)


@pytest.fixture
def svc(store, scfg, clock, gw, index) -> SearchService:
    return SearchService(store, scfg, clock, gw, index)


@pytest.fixture
def caller() -> AccessContext:
    return AccessContext(role="caller", namespace=NS, user_id=USER,
                         can_filter_state=False, key_fingerprint="0" * 16)


@pytest.fixture
def admin() -> AccessContext:
    return AccessContext(role="admin", namespace=None, user_id=None,
                         can_filter_state=True, key_fingerprint="1" * 16)


@pytest.fixture
def seed(store, clock, index, make_vector):
    """造记忆（含任务引用）；cos 控制与 query 向量 U 的余弦；with_vector=False 造无向量记忆。"""
    counter = itertools.count()

    def _seed(content, *, cos=0.9, user=USER, ns=NS, agent=AGENT, importance=0.5,
              mtype="project_context", tags=None, with_vector=True, created_at=None,
              last_seen_at=None):
        n = next(counter)
        tid = new_ulid(clock)
        TaskRepo(store).insert_task(
            task_id=tid, namespace=ns, user_id=user, agent_id=agent,
            content_hash=f"{n:064d}", created_at=clock.now_ms(),
            messages=[{"role": "user", "text": content}])
        mid = new_ulid(clock)
        MemoryRepo(store).insert_memory(
            memory_id=mid, memory_type=mtype, content=content, importance=importance,
            source_ref={"session_id": tid, "message_locator": "msg[0]", "snippet": None,
                        "resolvable": True, "expired_at": None},
            source_task_id=tid,
            created_at=clock.now_ms() if created_at is None else created_at,
            last_seen_at=clock.now_ms() if last_seen_at is None else last_seen_at,
            namespace=ns, user_id=user, agent_id=agent, tags=tags)
        if with_vector:
            index.upsert(mid, make_vector(U, cos))
        return mid

    return _seed


def do_search(svc, ctx, mock, *, query=QUERY, **kw):
    mock.set_vector(query, U)  # query 向量 = U → 记忆 cos ≈ 构造目标
    kw.setdefault("agent_id", AGENT)
    if ctx.role == "admin":
        kw.setdefault("namespace", NS)
        kw.setdefault("user_id", USER)
    return svc.search(ctx, query=query, **kw)


# ---------- AC-010-1：top_k 与排序（00-需求文档.md:245） ----------


def test_ac010_1_default_top_k_10(svc, caller, mock, seed):
    for i in range(12):
        seed(f"{QUERY}内容{i:02d}", cos=0.9 - i * 0.01)
    out = do_search(svc, caller, mock)
    assert len(out["results"]) == 10  # 默认 top_k=10


def test_ac010_1_boundaries_1_50_valid(svc, caller, mock, seed):
    for i in range(3):
        seed(f"{QUERY}内容{i:02d}")
    assert len(do_search(svc, caller, mock, top_k=1)["results"]) == 1
    assert len(do_search(svc, caller, mock, top_k=50)["results"]) == 3  # 不足不补


def test_ac010_1_counterexample_invalid_top_k_400(svc, caller, mock):
    for bad in (0, 51, -1, True, "10", 1.5):
        with pytest.raises(SearchError) as ei:
            do_search(svc, caller, mock, top_k=bad)
        assert ei.value.status_code == 400
        assert "top_k" in ei.value.message


def test_ac010_1_descending_order(svc, caller, mock, seed):
    for i, imp in enumerate((0.2, 0.9, 0.5, 0.7)):
        seed(f"{QUERY}内容{i:02d}", cos=0.8, importance=imp)
    scores = [r["score"] for r in do_search(svc, caller, mock)["results"]]
    assert scores == sorted(scores, reverse=True)


def test_ac010_1_tie_order_deterministic_by_memory_id(svc, caller, mock, seed):
    mids = [seed(f"{QUERY}内容{i:02d}", cos=0.8, importance=0.5) for i in range(3)]
    out1 = do_search(svc, caller, mock)["results"]
    out2 = do_search(svc, caller, mock)["results"]
    assert [r["memory_id"] for r in out1] == sorted(mids)  # 并列按 memory_id 确定序
    assert [r["memory_id"] for r in out1] == [r["memory_id"] for r in out2]


# ---------- AC-010-2：六字段与默认仅 active（00-需求文档.md:246） ----------


def test_ac010_2_exactly_six_fields(svc, caller, mock, seed):
    seed(f"{QUERY}内容甲")
    out = do_search(svc, caller, mock)
    assert set(out["results"][0].keys()) == SIX_FIELDS  # 不多不少
    assert set(out.keys()) == {"results", "degraded"}


def test_ac010_2_counterexample_non_active_never_leaks(svc, caller, mock, seed, store, clock):
    active = seed(f"{QUERY}活跃")
    sup = seed(f"{QUERY}被替换")
    arc = seed(f"{QUERY}已归档")
    dele = seed(f"{QUERY}已删除")
    lifecycle.transition(store, clock, sup, "superseded")
    lifecycle.transition(store, clock, arc, "archived")
    lifecycle.delete(store, clock, dele)
    ids = {r["memory_id"] for r in do_search(svc, caller, mock)["results"]}
    assert ids == {active}  # 非 active 出现数 = 0（AC-006-3 / AC-009-3 同口径）


# ---------- AC-010-3：精确关键词命中不被纯语义漏掉（00-需求文档.md:247） ----------


def test_ac010_3_keyword_hit_far_semantics_enters_results(svc, caller, mock, seed):
    target = seed(f"{QUERY}精确命中", cos=-0.5)  # 语义距离远
    for i in range(3):
        seed(f"语义相近干扰{i:02d}", cos=0.9)  # 不含查询词
    ids = {r["memory_id"] for r in do_search(svc, caller, mock)["results"]}
    assert target in ids  # 关键词通道保证进入候选并参与排序


def test_ac010_3_no_artificial_boost_truncation(svc, caller, mock, seed):
    """说明性测试（任务 §2.4）：1 关键词命中 + 20 语义相近干扰 → 综合分排不进 top_k 则被截断。

    证明关键词命中「进入候选参与打分」而非「人为保底进结果」。
    """
    target = seed(f"{QUERY}低分命中", cos=-0.9, importance=0.1)
    for i in range(20):
        seed(f"语义相近干扰{i:02d}", cos=0.95, importance=0.9)
    ids = {r["memory_id"] for r in do_search(svc, caller, mock, top_k=10)["results"]}
    assert target not in ids  # 综合分最低 → 截断，无人为提分


# ---------- AC-010-4：五维过滤 + 组合 + 隔离（00-需求文档.md:248） ----------


def test_ac010_4_type_filter(svc, caller, mock, seed):
    want = seed(f"{QUERY}身份", mtype="preference_identity")
    seed(f"{QUERY}背景", mtype="project_context")
    seed(f"{QUERY}结论", mtype="conversation_conclusion")
    out = do_search(svc, caller, mock, memory_type="preference_identity")
    assert {r["memory_id"] for r in out["results"]} == {want}


def test_ac010_4_tag_filter_json_each(svc, caller, mock, seed):
    want = seed(f"{QUERY}工作记忆", tags=["工作", "项目"])
    seed(f"{QUERY}生活记忆", tags=["生活"])
    seed(f"{QUERY}无标签", tags=[])
    out = do_search(svc, caller, mock, tag="工作")
    assert {r["memory_id"] for r in out["results"]} == {want}


def test_ac010_4_type_tag_combined(svc, caller, mock, seed):
    want = seed(f"{QUERY}目标", mtype="preference_identity", tags=["工作"])
    seed(f"{QUERY}异类型同标签", mtype="project_context", tags=["工作"])
    seed(f"{QUERY}同类型异标签", mtype="preference_identity", tags=["生活"])
    out = do_search(svc, caller, mock, memory_type="preference_identity", tag="工作")
    assert {r["memory_id"] for r in out["results"]} == {want}


def test_ac010_4_counterexample_user_isolation(svc, caller, mock, seed):
    mine = seed(f"{QUERY}本人记忆")
    seed(f"{QUERY}他人记忆", user="other")  # 关键词也命中，但作用域隔离
    out = do_search(svc, caller, mock)
    assert {r["memory_id"] for r in out["results"]} == {mine}


def test_ac010_4_counterexample_namespace_isolation(svc, caller, admin, mock, seed):
    mine = seed(f"{QUERY}本空间")
    seed(f"{QUERY}他空间", ns="ns2")
    assert {r["memory_id"] for r in do_search(svc, caller, mock)["results"]} == {mine}
    # admin 显式指定 ns2 才能看到（作用域强制，不是全局过滤）
    out = do_search(svc, admin, mock, namespace="ns2")
    assert len(out["results"]) == 1


def test_ac010_4_counterexample_agent_isolation(svc, caller, mock, seed):
    mine = seed(f"{QUERY}本agent")
    seed(f"{QUERY}他agent", agent="a2")
    assert {r["memory_id"] for r in do_search(svc, caller, mock)["results"]} == {mine}


def test_ac010_4_invalid_type_tag_400(svc, caller, mock):
    with pytest.raises(SearchError) as ei:
        do_search(svc, caller, mock, memory_type="episodic")
    assert ei.value.status_code == 400
    with pytest.raises(SearchError):
        do_search(svc, caller, mock, tag="")


# ---------- AC-010-5：state 过滤权限（00-需求文档.md:249） ----------


def test_ac010_5_counterexample_caller_explicit_state_403(svc, caller, mock, seed):
    seed(f"{QUERY}内容")
    for st in ("superseded", "active"):  # 显式传参即 403，与取值无关
        with pytest.raises(SearchError) as ei:
            do_search(svc, caller, mock, state=st)
        assert ei.value.status_code == 403
        assert "state 过滤仅管理员 Key 可用" in ei.value.message


def test_ac010_5_admin_explicit_state_filter(svc, admin, mock, seed, store, clock):
    sup1 = seed(f"{QUERY}被替换一")
    sup2 = seed(f"{QUERY}被替换二")
    seed(f"{QUERY}仍活跃")
    lifecycle.transition(store, clock, sup1, "superseded")
    lifecycle.transition(store, clock, sup2, "superseded")
    out = do_search(svc, admin, mock, state="superseded")
    assert {r["memory_id"] for r in out["results"]} == {sup1, sup2}  # 非 superseded 条数 = 0


def test_ac010_5_admin_invalid_state_400(svc, admin, mock):
    with pytest.raises(SearchError) as ei:
        do_search(svc, admin, mock, state="restored")  # 枚举外（AC-007-1 四态）
    assert ei.value.status_code == 400


# ---------- AC-012-1~3：降级三态与语义不变性（00-需求文档.md:265-267） ----------


def test_ac012_1_embed_fault_degraded_with_results(svc, caller, mock, seed):
    seed(f"{QUERY}降级仍可检索", importance=0.8)
    mock.inject_embed_fault(Fault(kind=ErrorType.SERVER_ERROR, persistent=True))
    out = do_search(svc, caller, mock)  # 不抛 5xx：服务层正常返回
    assert out["degraded"] is True
    assert len(out["results"]) == 1  # 关键词通道召回仍在


def test_ac012_1_degraded_semantic_invariance(svc, caller, mock, seed):
    """降级排序与语义无关：同 (importance, freshness) 不同向量 → score 严格相等。"""
    seed(f"{QUERY}甲", cos=0.9, importance=0.8)
    seed(f"{QUERY}乙", cos=-0.5, importance=0.8)
    mock.inject_embed_fault(Fault(kind=ErrorType.SERVER_ERROR, persistent=True))
    scores = [r["score"] for r in do_search(svc, caller, mock)["results"]]
    assert len(scores) == 2
    assert scores[0] == scores[1]  # 严格相等（T3.2 判据）


def test_ac012_1_degraded_score_matches_formula(svc, caller, mock, seed, scfg):
    seed(f"{QUERY}甲", importance=0.8)
    seed(f"{QUERY}乙", importance=0.3)
    mock.inject_embed_fault(Fault(kind=ErrorType.TIMEOUT, persistent=True))
    out = do_search(svc, caller, mock)
    for r in out["results"]:
        expected = degraded_score(r["importance"], 1.0, w2=scfg.scoring.w2, w3=scfg.scoring.w3)
        assert r["score"] == pytest.approx(expected, abs=1e-9)  # 创建即查 → freshness=1
    assert out["results"][0]["importance"] == 0.8  # 重要性降序


def test_ac012_2_degrade_switch_no_embed_attempt(store, clock, seed, caller):
    cfg = _cfg(internal={"mock": True, "degrade": True})
    gw = build_gateway(cfg, clock, store)
    idx = VectorIndex(store, expected_dim=DIM)
    svc = SearchService(store, cfg, clock, gw, idx)
    seed(f"{QUERY}开关降级")
    gw.provider.set_vector(QUERY, U)
    out = svc.search(caller, query=QUERY, agent_id=AGENT)
    assert out["degraded"] is True
    assert gw.call_count("embed") == 0  # 开关开 → 不尝试 embed


def test_ac012_3_not_sticky_three_states(svc, caller, mock, seed):
    seed(f"{QUERY}恢复验证")
    mock.inject_embed_fault(Fault(kind=ErrorType.SERVER_ERROR, persistent=True))
    assert do_search(svc, caller, mock)["degraded"] is True   # 故障 → 降级
    mock.clear_embed_fault()
    assert do_search(svc, caller, mock)["degraded"] is False  # 恢复 → 下一请求即正常
    mock.inject_embed_fault(Fault(kind=ErrorType.SERVER_ERROR, persistent=True))
    assert do_search(svc, caller, mock)["degraded"] is True   # 再故障 → 再降级


# ---------- keyword_channel 内部开关（Q2，01:372-378）与 B 组 ----------


def test_keyword_channel_off_normal_vector_only(store, clock, caller, seed, index):
    cfg = _cfg(internal={"mock": True, "keyword_channel": False})
    gw = build_gateway(cfg, clock, store)
    svc = SearchService(store, cfg, clock, gw, index)  # 与 seed 共用同一 index 实例
    vec_only = seed("语义相关但不含关键词", cos=0.9)          # 仅向量可达
    kw_only = seed(f"{QUERY}仅关键词可达", with_vector=False)  # 仅关键词可达
    gw.provider.set_vector(QUERY, U)
    ids = {r["memory_id"] for r in svc.search(caller, query=QUERY, agent_id=AGENT)["results"]}
    assert ids == {vec_only}  # B 组口径：仅向量检索，关键词通道关


def test_keyword_channel_on_keyword_hit_recalled(svc, caller, mock, seed):
    kw_only = seed(f"{QUERY}仅关键词可达", with_vector=False)
    ids = {r["memory_id"] for r in do_search(svc, caller, mock)["results"]}
    assert kw_only in ids  # 默认开：关键词通道生效


def test_b_group_all_switches_off_vector_ranking(store, clock, caller, seed, index):
    """B 组：四开关全关 + 关键词通道关 → 排序仅由向量决定（importance/decay 不影响）。"""
    cfg = _cfg(internal={"mock": True, "keyword_channel": False, "importance_enabled": False,
                         "decay_enabled": False, "conflict_enabled": False, "forget_enabled": False})
    gw = build_gateway(cfg, clock, store)
    svc = SearchService(store, cfg, clock, gw, index)  # 与 seed 共用同一 index 实例
    low_cos_high_imp = seed("内容甲", cos=0.5, importance=0.9)
    high_cos_low_imp = seed("内容乙", cos=0.9, importance=0.1)
    gw.provider.set_vector(QUERY, U)
    out = svc.search(caller, query=QUERY, agent_id=AGENT)
    ids = [r["memory_id"] for r in out["results"]]
    assert ids == [high_cos_low_imp, low_cos_high_imp]  # 仅 cos 决定顺序
    # 重要性关：w2'=0，w1'=5/7，w3'=2/7；衰减关：freshness=1 → score = norm×5/7 + 2/7
    for r in out["results"]:
        cos = 0.9 if r["memory_id"] == high_cos_low_imp else 0.5
        expected = (cos + 1) / 2 * (0.5 / 0.7) + 1.0 * (0.2 / 0.7)
        assert r["score"] == pytest.approx(expected, abs=1e-4)
    # 开关不改数据口径：返回 importance 仍为落库原值
    assert {r["importance"] for r in out["results"]} == {0.9, 0.1}


# ---------- 新鲜度时间基准 = last_seen_at（返工裁决 2026-12-04，03:130） ----------


def test_freshness_wired_to_last_seen_at_not_created(svc, caller, mock, seed, clock, scfg):
    """服务层接线决定性测试：created_at=T、last_seen_at=T+30d（合并刷新）、now=T+90d。

    freshness 应按 elapsed=60d → ≈0.630；若误接 created_at 会得 0.500，score 差 0.026 可区分。
    """
    t = clock.now_ms()
    seed(f"{QUERY}曾被合并刷新", cos=0.8, importance=0.5,
         created_at=t, last_seen_at=t + 30 * DAY_MS)
    clock.advance(90 * DAY_MS)
    out = do_search(svc, caller, mock)
    score = out["results"][0]["score"]
    f_expected = 0.5 ** (60 / 90)  # ≈0.630
    expected = composite_score(0.8, 0.5, f_expected,
                               w1=scfg.scoring.w1, w2=scfg.scoring.w2, w3=scfg.scoring.w3)
    assert score == pytest.approx(expected, abs=1e-4)
    wrong = composite_score(0.8, 0.5, 0.5,  # created_at 口径（elapsed=90d → 0.5）
                            w1=scfg.scoring.w1, w2=scfg.scoring.w2, w3=scfg.scoring.w3)
    assert abs(score - wrong) > 0.01  # 两口径必须产生不同结果


# ---------- 无向量记忆路径（任务 §2.3） ----------


def test_no_vector_memory_cos_minus_one_not_skipped(svc, caller, mock, seed, scfg):
    mid = seed(f"{QUERY}向量化失败的历史记忆", with_vector=False, importance=0.6)
    out = do_search(svc, caller, mock)
    assert len(out["results"]) == 1  # 不静默跳过
    r = out["results"][0]
    assert r["memory_id"] == mid
    expected = composite_score(-1.0, 0.6, 1.0, w1=scfg.scoring.w1, w2=scfg.scoring.w2, w3=scfg.scoring.w3)
    assert r["score"] == pytest.approx(expected, abs=1e-9)  # 语义项贡献 0：0.6×0.3 + 1×0.2 = 0.38


# ---------- 双通道合并补 cos（方案 A，任务 §2.2） ----------


def test_cosine_to_fills_keyword_hit_outside_vector_topR(svc, caller, mock, seed, scfg):
    """top_k=5 → R=20：目标关键词命中（id 序靠前）但 cos 排第 21 → 经 cosine_to 补真实 cos。"""
    target = seed(f"{QUERY}目标", cos=0.3, importance=1.0)  # 先插 → keyword id 序含它
    for i in range(20):
        seed(f"{QUERY}干扰{i:02d}", cos=0.95, importance=0.1)
    out = do_search(svc, caller, mock, top_k=5)
    by_id = {r["memory_id"]: r for r in out["results"]}
    assert target in by_id  # 真实 cos=0.3 → score 0.825 > 干扰 0.7175 → 排第一
    expected = composite_score(0.3, 1.0, 1.0, w1=scfg.scoring.w1, w2=scfg.scoring.w2, w3=scfg.scoring.w3)
    assert by_id[target]["score"] == pytest.approx(expected, abs=1e-4)
    assert out["results"][0]["memory_id"] == target


def test_cosine_to_unit_contract(store, index, seed, make_vector):
    mid = seed(f"{QUERY}有向量", cos=0.6)
    no_vec = seed(f"{QUERY}无向量", with_vector=False)
    got = index.cosine_to(U, [mid, no_vec, "X" * 26], NS, USER, AGENT)
    assert set(got) == {mid}  # 无向量 / 不存在的 id 不返回
    assert got[mid] == pytest.approx(0.6, abs=1e-4)
    assert index.cosine_to(U, [mid], NS, "other", AGENT) == {}  # 作用域强制
    assert index.cosine_to(np.zeros(DIM, dtype="<f4"), [mid], NS, USER, AGENT) == {}  # 零 query
    assert index.cosine_to(U, [], NS, USER, AGENT) == {}
    assert index.stats()["rebuild_count"] == 1  # 只读，不触发 rebuild


# ---------- get_core：AC-011-1~3（00-需求文档.md:257-259） ----------


def test_ac011_1_budget_prefix_truncation(store, clock, caller, seed):
    cfg = _cfg(search={"core_token_budget": 10})
    gw = build_gateway(cfg, clock, store)
    svc = SearchService(store, cfg, clock, gw, VectorIndex(store, expected_dim=DIM))
    contents = ["身份偏好甲", "身份偏好乙较长一些", "身份偏好丙", "身份偏好丁更更长一些"]
    mids = [seed(c, mtype="preference_identity", importance=imp)
            for c, imp in zip(contents, (0.9, 0.8, 0.7, 0.6))]
    enc = tiktoken.get_encoding("cl100k_base")  # 参考实现独立计数
    expected_kept, total = [], 0
    for mid, c in zip(mids, contents):  # 已按 importance 降序
        n = len(enc.encode(c))
        if total + n > 10:
            break
        expected_kept.append(mid)
        total += n
    out = svc.get_core(caller, agent_id=AGENT)
    assert [m["memory_id"] for m in out["memories"]] == expected_kept
    assert out["token_count"] == total <= 10
    kept_imp = [m["importance"] for m in out["memories"]]
    assert kept_imp == sorted(kept_imp, reverse=True)  # 保留项均 ≥ 被截断项


def test_ac011_1_counterexample_no_skip_and_continue(store, clock, caller, seed):
    """反例：超预算项不得被跳过后继续保留更低重要性项（前缀截断，AC-011-1）。"""
    cfg = _cfg(search={"core_token_budget": 6})
    gw = build_gateway(cfg, clock, store)
    svc = SearchService(store, cfg, clock, gw, VectorIndex(store, expected_dim=DIM))
    enc = tiktoken.get_encoding("cl100k_base")
    big = "高重要性但很长很长很长很长的内容"
    small = "短"
    assert len(enc.encode(big)) > 6 and len(enc.encode(small)) <= 6
    seed(big, mtype="preference_identity", importance=0.9)
    seed(small, mtype="preference_identity", importance=0.5)
    out = svc.get_core(caller, agent_id=AGENT)
    assert out["memories"] == []  # 首项超预算即停，不得保留低重要性短项
    assert out["token_count"] == 0


def test_ac011_1_project_threshold_default_and_configurable(store, clock, caller, seed):
    svc = SearchService(store, _cfg(), clock, build_gateway(_cfg(), clock, store),
                        VectorIndex(store, expected_dim=DIM))
    at = seed(f"{QUERY}背景达标", importance=0.7)
    below = seed(f"{QUERY}背景未达标", importance=0.69)
    out = svc.get_core(caller, agent_id=AGENT)
    ids = {m["memory_id"] for m in out["memories"]}
    assert at in ids and below not in ids  # 默认阈值 0.7
    cfg2 = _cfg(search={"core_importance_threshold": 0.5})
    svc2 = SearchService(store, cfg2, clock, build_gateway(cfg2, clock, store),
                         VectorIndex(store, expected_dim=DIM))
    ids2 = {m["memory_id"] for m in svc2.get_core(caller, agent_id=AGENT)["memories"]}
    assert below in ids2  # 可配置


def test_ac011_2_counterexample_no_conclusion_no_non_active(svc, caller, seed, store, clock):
    ident = seed("身份偏好", mtype="preference_identity", importance=0.2)  # 低重要性也全量入选
    seed("对话结论", mtype="conversation_conclusion", importance=0.99)
    sup = seed("被替换身份", mtype="preference_identity")
    lifecycle.transition(store, clock, sup, "superseded")
    out = svc.get_core(caller, agent_id=AGENT)
    assert {m["memory_id"] for m in out["memories"]} == {ident}


def test_ac011_3_empty_store_empty_pack(svc, caller):
    out = svc.get_core(caller, agent_id=AGENT)
    assert out == {"memories": [], "token_count": 0}  # HTTP 层 200（端点归后续任务）


def test_get_core_five_fields_and_real_token_count(svc, caller, seed):
    contents = ["身份偏好甲", "项目背景乙"]
    for c, t, imp in zip(contents, ("preference_identity", "project_context"), (0.5, 0.9)):
        seed(c, mtype=t, importance=imp)
    out = svc.get_core(caller, agent_id=AGENT)
    assert all(set(m.keys()) == FIVE_FIELDS for m in out["memories"])  # D-A1：无 score
    assert all(isinstance(m["source_ref"], dict) for m in out["memories"])  # JSON 已解析
    enc = tiktoken.get_encoding("cl100k_base")
    assert out["token_count"] == sum(len(enc.encode(c)) for c in contents)  # 真实 tokenizer
    assert [m["importance"] for m in out["memories"]] == [0.9, 0.5]  # importance 降序


def test_get_core_scope_isolation(svc, caller, admin, seed):
    seed("本人身份", mtype="preference_identity")
    seed("他人身份", mtype="preference_identity", user="other")
    seed("他空间身份", mtype="preference_identity", ns="ns2")
    assert len(svc.get_core(caller, agent_id=AGENT)["memories"]) == 1
    assert len(svc.get_core(admin, agent_id=AGENT, namespace="ns2", user_id=USER)["memories"]) == 1


# ---------- 作用域解析与输入校验 ----------


def test_caller_scope_override_403(svc, caller, mock):
    with pytest.raises(SearchError) as ei:
        do_search(svc, caller, mock, namespace="ns2")
    assert ei.value.status_code == 403
    with pytest.raises(SearchError) as ei:
        do_search(svc, caller, mock, user_id="other")
    assert ei.value.status_code == 403


def test_admin_missing_scope_400(svc, admin, mock):
    with pytest.raises(SearchError) as ei:
        svc.search(admin, query=QUERY, agent_id=AGENT)  # admin ctx 无 ns/user 且未显式传
    assert ei.value.status_code == 400
    with pytest.raises(SearchError):
        svc.get_core(admin, agent_id=AGENT)


def test_admin_ctx_scope_used_when_present(store, clock, seed, mock):
    ctx = AccessContext(role="admin", namespace=NS, user_id=USER,
                        can_filter_state=True, key_fingerprint="2" * 16)
    cfg = _cfg()
    gw = build_gateway(cfg, clock, store)
    svc = SearchService(store, cfg, clock, gw, VectorIndex(store, expected_dim=DIM))
    seed(f"{QUERY}内容")
    gw.provider.set_vector(QUERY, U)
    assert len(svc.search(ctx, query=QUERY, agent_id=AGENT)["results"]) == 1


def test_empty_query_and_agent_400(svc, caller):
    for bad in ("", "   ", None):
        with pytest.raises(SearchError) as ei:
            svc.search(caller, query=bad, agent_id=AGENT)
        assert ei.value.status_code == 400
    with pytest.raises(SearchError):
        svc.search(caller, query=QUERY, agent_id="")


def test_short_query_instr_fallback(svc, caller, mock, seed):
    """<3 字符 query 走 instr 兜底（03 §5.3:362，trigram 无法命中短串）。"""
    mid = seed("养了一只猫", cos=0.8)
    mock.set_vector("猫", U)
    out = svc.search(caller, query="猫", agent_id=AGENT)
    assert {r["memory_id"] for r in out["results"]} == {mid}