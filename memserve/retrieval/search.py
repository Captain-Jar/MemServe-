"""M12 检索服务（T3.3，REQ-010/011/012 / 01-功能模块梳理.md M12）。

search 混合检索 + get_core 核心记忆包；HTTP 端点接线归后续任务（本模块为服务层）。

口径（出处见各函数注释与 T3.3 代码地图）：
- 作用域（namespace+user+agent）与 state 过滤在**召回原语内**强制（top_n / keyword_search）；
  type/tag 为请求级过滤，由 M12 在候选集上施加（repositories.py:238 冻结契约）；
  tag 走 json_each 只读 SQL（03-数据库设计.md §2.7:249），不改 repositories.py；
- 双通道召回规模 R = max(top_k*3, 20)：20 为引擎层设计值（T3.3 任务 §2.1；与
  candidate_top_n 默认值同值但**不是**该配置项——#31 消费面仍为 M07，AC-016-2 口径不变）；
- 合并按 memory_id 去重；关键词命中无现成 cos 者经 VectorIndex.cosine_to 补齐（方案 A，
  T3.3 裁决）；无向量记忆 cos=-1.0（归一后语义项贡献 0），**不静默跳过**；
- 降级逐请求判定（AC-012-3 不粘滞）：internal.degrade 开 → 直接降级（不尝试 embed）；
  否则尝试 embed 并捕获 GatewayError（gateway.py:9-10 口径，可用性不锁存）；
- 打分全部经 M11 scoring，本模块不实现公式；decay_enabled / importance_enabled 从
  [internal] 读取；keyword_channel 关 → 正常模式不做关键词召回（Q2，01:372-378）；
  降级模式 + keyword_channel 关 → 无召回通道，返回空结果（degraded 仍 true）；
- 新鲜度时间基准 **last_seen_at**（03-数据库设计.md:130「M11 新鲜度输入」、01:137；
  仅合并刷新 D-5，03:489；T3.3 返工裁决 2026-12-04，T3.1 任务文件 created_at 系笔误）；
- get_core token 计数真实调用实例配置 tokenizer（[tokenizer] 段），计数面 = content 文本，
  同一部署内口径一致（REQ-011，00-需求文档.md:255）。
"""

from __future__ import annotations

import json

from memserve.adapters.context import AccessContext
from memserve.llm.errors import GatewayError
from memserve.memory.lifecycle import STATES
from memserve.memory.scoring import (
    MEMORY_TYPES,
    composite_score,
    degraded_score,
    effective_importance,
    freshness,
)
from memserve.runtime.clock import Clock
from memserve.runtime.config import Config
from memserve.runtime.repositories import MemoryRepo
from memserve.runtime.store import Store
from memserve.runtime.vectors import VectorIndex

# 召回规模下限（引擎层设计值，T3.3 任务 §2.1：R = max(top_k*3, 20)；
# 与 router.candidate_top_n 默认值同值但互不消费，见模块 docstring）
_RECALL_FLOOR = 20

# search 结果恰好 6 字段（AC-010-2，00-需求文档.md:246；不得泄露内部字段）
_RESULT_FIELDS = ("memory_id", "content", "type", "importance", "score", "source_ref")
# get_core 条目 5 字段（D-A1，04-API接口设计.md:321：无 score）
_CORE_FIELDS = ("memory_id", "content", "type", "importance", "source_ref")


class SearchError(Exception):
    """检索服务错误：携带 status_code/code/message（T2.8 统一错误包络口径，同 QueueError）。"""

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message

    @property
    def retryable(self) -> bool:
        return False


class SearchService:
    """M12：search（双通道 + 降级）与 get_core（核心包 + token 预算）。"""

    def __init__(self, store: Store, cfg: Config, clock: Clock, gateway,
                 index: VectorIndex):
        self._store = store
        self._cfg = cfg
        self._clock = clock
        self._gateway = gateway
        self._index = index
        self._repo = MemoryRepo(store)
        self._tokenizer_cache = None  # 懒加载缓存（同一部署内口径一致，REQ-011）

    # ---------- search（REQ-010 / AC-010-1~5 / AC-012-1~3） ----------

    def search(self, ctx: AccessContext, *, query: str, agent_id: str,
               user_id: str | None = None, namespace: str | None = None,
               top_k: int | None = None, memory_type: str | None = None,
               tag: str | None = None, state: str | None = None) -> dict:
        """混合检索，返回 {"results": [6 字段 × ≤top_k], "degraded": bool}。

        数据流（T3.3 任务 §一）：top_k 校验 → 作用域组装 → 逐请求降级判定 →
        双通道召回 + 合并去重 → type/tag 候选集过滤 → M11 打分 → 降序截断 → 6 字段。
        namespace/user_id：caller 恒取 ctx（请求覆盖不一致 → 403 二次防线）；
        admin 取请求值或 ctx 值，解析后必须非空（作用域强制）。agent_id 逐请求必填。
        state：省略 = 仅 active；显式传参仅 admin 可用（caller → 403，AC-010-5）。
        """
        k = self._validate_top_k(top_k)
        if not isinstance(query, str) or not query.strip():
            raise SearchError(400, "invalid_argument", f"query 必须为非空字符串，实际={query!r}")
        ns, uid = self._resolve_scope(ctx, namespace, user_id)
        if not isinstance(agent_id, str) or not agent_id:
            raise SearchError(400, "invalid_argument", f"agent_id 必填且非空（作用域强制），实际={agent_id!r}")
        eff_state = self._resolve_state(ctx, state)
        if memory_type is not None and memory_type not in MEMORY_TYPES:
            raise SearchError(400, "invalid_argument",
                              f"type 非法：期望 ∈ {MEMORY_TYPES}，实际={memory_type!r}")
        if tag is not None and (not isinstance(tag, str) or not tag):
            raise SearchError(400, "invalid_argument", f"tag 必须为非空字符串（单标签精确匹配），实际={tag!r}")

        # ③ 逐请求降级判定（AC-012-2 开关 / AC-012-3 不粘滞）
        degraded = False
        qvec = None
        if self._cfg.internal.degrade:
            degraded = True
        else:
            try:
                qvec = self._gateway.embed([query])[0]
            except GatewayError:
                degraded = True  # embed 失败即降级；下一请求重新尝试（不缓存上次结果）

        # ④ 召回 + 合并去重（R > top_k，防合并截断凑不满）
        recall_n = max(k * 3, _RECALL_FLOOR)
        rows: dict[str, dict] = {}
        cos_map: dict[str, float] = {}
        if not degraded:
            for mid, cos in self._index.top_n(qvec, recall_n, ns, uid, agent_id, state=eff_state):
                cos_map[mid] = min(1.0, max(-1.0, cos))  # f32 尾差守卫（契约域 [-1,1]）
            if self._cfg.internal.keyword_channel:
                for row in self._repo.keyword_search(ns, uid, agent_id, query,
                                                     state=eff_state, limit=recall_n):
                    rows[row["memory_id"]] = row
            for mid in cos_map:
                if mid not in rows:
                    row = self._repo.get_memory(ns, uid, agent_id, mid, state=eff_state)
                    if row is not None:  # 并发状态流转下可能已不满足 state，跳过
                        rows[mid] = row
        elif self._cfg.internal.keyword_channel:
            for row in self._repo.keyword_search(ns, uid, agent_id, query,
                                                 state=eff_state, limit=recall_n):
                rows[row["memory_id"]] = row
        # 降级 + keyword_channel 关：无召回通道 → 空结果（degraded 仍 true，见模块 docstring）

        # type/tag 候选集过滤（tag 走 json_each；作用域在 SQL 内再强制一次，纵深防御）
        if rows and (memory_type is not None or tag is not None):
            rows = self._filter_type_tag(rows, ns, uid, agent_id, memory_type, tag)

        # 补 cos：关键词命中但不在向量 top-R 者经 cosine_to；无向量 → -1.0（不静默跳过）
        if not degraded:
            missing = [mid for mid in rows if mid not in cos_map]
            if missing:
                cos_map.update(self._index.cosine_to(qvec, missing, ns, uid, agent_id))

        # ⑤⑥ M11 打分 → 降序（并列按 memory_id 确定序）→ 截断
        now_ms = self._clock.now_ms()
        scored: list[tuple[str, float]] = []
        for mid, row in rows.items():
            f = freshness(row["type"], row["last_seen_at"], now_ms,
                          project_half_life_days=self._cfg.scoring.project_half_life_days,
                          conclusion_half_life_days=self._cfg.scoring.conclusion_half_life_days,
                          decay_enabled=self._cfg.internal.decay_enabled)
            imp = effective_importance(row["importance"],
                                       importance_enabled=self._cfg.internal.importance_enabled)
            if degraded:
                s = degraded_score(imp, f, w2=self._cfg.scoring.w2, w3=self._cfg.scoring.w3)
            else:
                s = composite_score(cos_map.get(mid, -1.0), imp, f,
                                    w1=self._cfg.scoring.w1, w2=self._cfg.scoring.w2,
                                    w3=self._cfg.scoring.w3,
                                    importance_enabled=self._cfg.internal.importance_enabled)
            scored.append((mid, s))
        scored.sort(key=lambda t: (-t[1], t[0]))

        # ⑦ 恰好 6 字段（importance 返回落库原值——开关只影响打分，不改数据口径）
        results = []
        for mid, s in scored[:k]:
            row = rows[mid]
            results.append({
                "memory_id": mid, "content": row["content"], "type": row["type"],
                "importance": row["importance"], "score": s, "source_ref": row["source_ref"],
            })
        return {"results": results, "degraded": degraded}

    # ---------- get_core（REQ-011 / AC-011-1~3） ----------

    def get_core(self, ctx: AccessContext, *, agent_id: str,
                 user_id: str | None = None, namespace: str | None = None) -> dict:
        """核心记忆包：{"memories": [5 字段], "token_count": int}（D-A1）。

        入选 = 全部 active preference_identity + active project_context 且
        importance ≥ core_importance_threshold（默认 0.7 可配）；conclusion 与非 active
        不出现（AC-011-2）。importance 降序（并列 memory_id 升序）累加 token，
        **首个超预算项即停**（前缀截断，保证保留项 importance 均 ≥ 被截断项，AC-011-1）。
        空库返回空包（AC-011-3，HTTP 层 200）。
        """
        ns, uid = self._resolve_scope(ctx, namespace, user_id)
        if not isinstance(agent_id, str) or not agent_id:
            raise SearchError(400, "invalid_argument", f"agent_id 必填且非空（作用域强制），实际={agent_id!r}")
        rows = self._store.connection().execute(
            "SELECT memory_id, content, type, importance, source_ref FROM memories "
            "WHERE namespace = ? AND user_id = ? AND agent_id = ? AND state = 'active' "
            "AND (type = 'preference_identity' OR (type = 'project_context' AND importance >= ?)) "
            "ORDER BY importance DESC, memory_id ASC",
            (ns, uid, agent_id, self._cfg.search.core_importance_threshold),
        ).fetchall()
        tokenizer = self._get_tokenizer()
        budget = self._cfg.search.core_token_budget
        kept: list[dict] = []
        total = 0
        for row in rows:
            n = self._count_tokens(tokenizer, row["content"])
            if total + n > budget:
                break  # 前缀截断：不得跳过超预算项继续保留更低重要性项（AC-011-1）
            item = {f: row[f] for f in _CORE_FIELDS}
            item["source_ref"] = json.loads(row["source_ref"])  # 直读 SQL 返回 TEXT，须解析为结构
            kept.append(item)
            total += n
        return {"memories": kept, "token_count": total}

    # ---------- 内部 ----------

    def _validate_top_k(self, top_k: int | None) -> int:
        """top_k 校验（AC-010-1）：默认 cfg.search.top_k_default，范围 min..max，越界 400。"""
        s = self._cfg.search
        k = s.top_k_default if top_k is None else top_k
        if not isinstance(k, int) or isinstance(k, bool) or not (s.top_k_min <= k <= s.top_k_max):
            raise SearchError(400, "invalid_argument",
                              f"top_k 越界：期望 {s.top_k_min}..{s.top_k_max} 的整数，实际={top_k!r}")
        return k

    def _resolve_scope(self, ctx: AccessContext, namespace: str | None,
                       user_id: str | None) -> tuple[str, str]:
        """作用域解析：caller 恒取 ctx（覆盖不一致 → 403）；admin 请求值优先，解析后必须非空。"""
        if ctx.role == "caller":
            if namespace is not None and namespace != ctx.namespace:
                raise SearchError(403, "forbidden", "namespace 与 Key 绑定值不一致（REQ-018）")
            if user_id is not None and user_id != ctx.user_id:
                raise SearchError(403, "forbidden", "user_id 与鉴权上下文不一致（作用域强制，AC-019-2）")
            return ctx.namespace, ctx.user_id
        ns = namespace if namespace is not None else ctx.namespace
        uid = user_id if user_id is not None else ctx.user_id
        if not ns or not uid:
            raise SearchError(400, "invalid_argument",
                              "admin 检索必须显式指定 namespace 与 user_id（作用域强制，召回原语不接受空作用域）")
        return ns, uid

    def _resolve_state(self, ctx: AccessContext, state: str | None) -> str:
        """state 许可（AC-010-5 二次防线，auth 层为主）：省略 = active；caller 显式传 → 403。"""
        if state is None:
            return "active"
        if not ctx.can_filter_state:
            raise SearchError(403, "forbidden", "state 过滤仅管理员 Key 可用")
        if state not in STATES:
            raise SearchError(400, "invalid_argument",
                              f"state 取值非法：期望 ∈ {sorted(STATES)}，实际={state!r}")
        return state

    def _filter_type_tag(self, rows: dict[str, dict], ns: str, uid: str, agent_id: str,
                         memory_type: str | None, tag: str | None) -> dict[str, dict]:
        """type/tag 在候选集上过滤（只读 SQL；tag 走 json_each，03 §2.7:249）。

        作用域 + 候选 id 在 WHERE 内强制——不是「召回全量后 Python 过滤」，
        隔离仍由召回原语保证（T3.3 任务 §四）。
        """
        mids = list(rows)
        placeholders = ",".join("?" for _ in mids)
        sql = ("SELECT memory_id FROM memories "
               f"WHERE namespace = ? AND user_id = ? AND agent_id = ? AND memory_id IN ({placeholders})")
        params: list = [ns, uid, agent_id, *mids]
        if memory_type is not None:
            sql += " AND type = ?"
            params.append(memory_type)
        if tag is not None:
            sql += " AND EXISTS (SELECT 1 FROM json_each(tags) WHERE value = ?)"
            params.append(tag)
        keep = {r["memory_id"] for r in self._store.connection().execute(sql, params).fetchall()}
        return {mid: row for mid, row in rows.items() if mid in keep}

    def _get_tokenizer(self):
        """实例配置 tokenizer 懒加载（[tokenizer] 段；REQ-011 同一部署内口径一致）。"""
        if self._tokenizer_cache is None:
            name = self._cfg.tokenizer.name
            if not name:
                raise SearchError(500, "internal",
                                  "tokenizer.name 未配置（[tokenizer] 段），核心包无法计数 token")
            if self._cfg.tokenizer.provider == "tiktoken":
                import tiktoken
                self._tokenizer_cache = tiktoken.get_encoding(name)
            else:
                try:
                    from transformers import AutoTokenizer
                except ImportError as exc:
                    raise SearchError(500, "internal",
                                      "transformers 未安装，无法使用 tokenizer.provider=transformers") from exc
                self._tokenizer_cache = AutoTokenizer.from_pretrained(name)
        return self._tokenizer_cache

    @staticmethod
    def _count_tokens(tokenizer, text: str) -> int:
        """content 文本 token 数（真实调用 tokenizer，不得字符数估算；T3.3 任务 §六）。"""
        if hasattr(tokenizer, "encode"):
            try:
                return len(tokenizer.encode(text, add_special_tokens=False))
            except TypeError:
                return len(tokenizer.encode(text))  # tiktoken 无 add_special_tokens 参数
        raise SearchError(500, "internal", "tokenizer 不支持 encode 计数")