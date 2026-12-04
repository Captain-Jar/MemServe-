"""M05 mock 注入面（T2.1，测试模式专用；契约 docs/05-plan/02-mock契约.md，2026-12-04 裁决通过）。

核心原则（契约 §1）：mock 替代 **provider**，不替代 gateway——错误分类、调用记录、
透传仍走 gateway 真实代码。本模块在 provider 边界构造 openai SDK 同形态异常，
让 errors.classify 的真实分类路径被测（AC-005-2/3）。

注入面（契约 §3）：
- 提取/判定：FIFO 脚本（顺序确定用例）+ 内容谓词规则（并发用例 AC-025）；
  **谓词规则优先于 FIFO**；注入 [] = 零候选，优先于兜底；兜底可显式关闭。
- 向量化：文本→向量注册表 + 确定性哈希向量兜底；故障注入（单次/持续）。
- 延迟：真实等待（调用方线程），与故障正交。
- 相似度构造助手与 space 空间标记**不在本模块**——仅限测试工具（tests/conftest.py），
  禁入业务代码与持久化层（契约 §3.3 硬要求，静态检查拦截）。

记录面在 gateway（CallRecord：调用点/毫秒时间戳/结果），本模块另留 received
观察面（原始入参留存）供透传断言。线程安全：worker_concurrency ≥ 2（AC-025 前提）。
"""

from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import dataclass
from typing import Callable

import httpx2
import numpy as np
import openai

from memserve.llm.errors import ErrorType

MOCK_DEFAULT_DIM = 64  # 配置 dim 未定时的测试默认维度（与生产 dim 口径无关，03 §4.1）

_NO_MATCH = object()  # 未命中任何注入项的哨兵


@dataclass(frozen=True)
class Fault:
    """错误注入事件：五类之一；persistent=False 单次（消费后自动恢复），True 持续至显式清除。"""

    kind: ErrorType
    persistent: bool = False

    def __post_init__(self):
        if not isinstance(self.kind, ErrorType):
            raise TypeError(f"Fault.kind 应为 ErrorType，实际 {self.kind!r}")


def _provider_exception(fault: Fault) -> Exception:
    """构造 openai SDK 同形态异常（provider 层），经 gateway 真实分类路径。"""
    req = httpx2.Request("POST", "https://mock.memserve.invalid/v1")
    if fault.kind == ErrorType.TIMEOUT:
        return openai.APITimeoutError(request=req)
    status = {
        ErrorType.RATE_LIMIT: 429,
        ErrorType.SERVER_ERROR: 500,
        ErrorType.BAD_REQUEST: 400,
        ErrorType.CONTENT_VIOLATION: 400,
    }[fault.kind]
    code = "data_inspection_failed" if fault.kind == ErrorType.CONTENT_VIOLATION else "mock_fault"
    body = {"error": {"message": f"mock injected {fault.kind.value}", "code": code}}
    resp = httpx2.Response(status, request=req, json=body)
    cls = {
        ErrorType.RATE_LIMIT: openai.RateLimitError,
        ErrorType.SERVER_ERROR: openai.InternalServerError,
        ErrorType.BAD_REQUEST: openai.BadRequestError,
        ErrorType.CONTENT_VIOLATION: openai.BadRequestError,
    }[fault.kind]
    return cls(f"mock injected {fault.kind.value}", response=resp, body=body)


class MockProvider:
    """测试模式 provider：注入面 + 原始入参观察面；记录面在 gateway。"""

    def __init__(self, dim: int = MOCK_DEFAULT_DIM):
        if dim < 1:
            raise ValueError(f"dim 必须 >= 1，实际={dim}")
        self._dim = dim
        self._lock = threading.Lock()
        self._extract_fifo: list = []
        self._extract_rules: list[tuple[Callable, object]] = []
        self._judge_fifo: list = []
        self._judge_rules: list[tuple[Callable, object]] = []
        self._embed_fault: Fault | None = None
        self._vectors: dict[str, np.ndarray] = {}
        self._default_extract_enabled = True
        self._delay = {"extract": 0.0, "judge": 0.0, "embed": 0.0}
        # 观察面：原始入参留存（透传断言用；extract=messages，judge=(候选,既有)，embed=texts）
        self.received: dict[str, list] = {"extract": [], "judge": [], "embed": []}

    @property
    def dim(self) -> int:
        return self._dim

    # ---------- 注入面 ----------

    def script_extract(self, result: list[dict] | Fault) -> None:
        """FIFO 脚本：第 k 次未命中规则的 extract 调用消费第 k 项；[] = 零候选（合法）。"""
        with self._lock:
            self._extract_fifo.append(result)

    def rule_extract(self, predicate: Callable[[list[dict]], bool], result: list[dict] | Fault) -> None:
        """内容谓词规则（并发用例必用）：predicate(messages) 命中即返回 result；先注册先匹配。"""
        with self._lock:
            self._extract_rules.append((predicate, result))

    def script_judge(self, result: bool | Fault) -> None:
        with self._lock:
            self._judge_fifo.append(result)

    def rule_judge(self, predicate: Callable[[tuple[dict, dict]], bool], result: bool | Fault) -> None:
        """predicate((candidate, existing)) 命中即返回 result。"""
        with self._lock:
            self._judge_rules.append((predicate, result))

    def set_vector(self, text: str, vec) -> None:
        """文本→向量注册表（相似度控制的基础；构造助手在测试工具侧）。"""
        arr = np.asarray(vec, dtype="<f4")
        if arr.shape != (self._dim,):
            raise ValueError(f"向量维度不匹配：期望 {self._dim} 维，实际 shape={arr.shape}")
        with self._lock:
            self._vectors[text] = arr

    def inject_embed_fault(self, fault: Fault) -> None:
        with self._lock:
            self._embed_fault = fault

    def clear_embed_fault(self) -> None:
        with self._lock:
            self._embed_fault = None

    def set_default_extract(self, enabled: bool) -> None:
        """兜底规则显式开关（契约 §3.1 硬要求）；关闭后未命中注入的 extract 返回 []。"""
        with self._lock:
            self._default_extract_enabled = enabled

    def set_delay(self, seconds: float, call_point: str = "extract") -> None:
        """延迟注入（真实等待，调用方线程）；0 清除。与故障注入正交。"""
        if call_point not in self._delay:
            raise ValueError(f"未知调用点 {call_point!r}（期望 extract/judge/embed）")
        if seconds < 0:
            raise ValueError(f"延迟不得为负，实际={seconds}")
        with self._lock:
            self._delay[call_point] = seconds

    def clear_injections(self) -> None:
        """清空全部注入状态（脚本/规则/注册表/故障/延迟/兜底开关复位）；不动 received。"""
        with self._lock:
            self._extract_fifo.clear()
            self._extract_rules.clear()
            self._judge_fifo.clear()
            self._judge_rules.clear()
            self._embed_fault = None
            self._vectors.clear()
            self._default_extract_enabled = True
            self._delay = {"extract": 0.0, "judge": 0.0, "embed": 0.0}

    # ---------- provider 协议（gateway 消费面） ----------

    def extract(self, messages: list[dict]) -> list:
        with self._lock:
            self.received["extract"].append(messages)
        self._sleep("extract")
        result = self._match(messages, self._extract_rules, self._extract_fifo)
        if result is _NO_MATCH:
            with self._lock:
                enabled = self._default_extract_enabled
            result = self._fallback_extract(messages) if enabled else []
        return self._resolve(result)

    def judge(self, candidate: dict, existing: dict) -> bool:
        pair = (candidate, existing)
        with self._lock:
            self.received["judge"].append(pair)
        self._sleep("judge")
        result = self._match(pair, self._judge_rules, self._judge_fifo)
        if result is _NO_MATCH:
            result = False  # 缺省不矛盾（契约 §3.2）
        return self._resolve(result)

    def embed(self, texts: list[str]) -> list[np.ndarray]:
        with self._lock:
            self.received["embed"].append(list(texts))
        self._sleep("embed")
        with self._lock:
            fault = self._embed_fault
            if fault is not None and not fault.persistent:
                self._embed_fault = None  # 单次故障：消费即恢复
        if fault is not None:
            raise _provider_exception(fault)
        with self._lock:
            return [
                self._vectors[t] if t in self._vectors else self._hash_vector(t)
                for t in texts
            ]

    # ---------- 内部 ----------

    def _sleep(self, call_point: str) -> None:
        with self._lock:
            seconds = self._delay[call_point]
        if seconds > 0:
            time.sleep(seconds)  # 阻塞调用方线程（worker/线程池），不阻塞事件循环

    def _match(self, payload, rules: list, fifo: list):
        """谓词规则优先于 FIFO（契约 Q3）；都未命中返回哨兵。"""
        with self._lock:
            for predicate, result in rules:
                if predicate(payload):
                    return result
            if fifo:
                return fifo.pop(0)
        return _NO_MATCH

    @staticmethod
    def _resolve(result):
        if isinstance(result, Fault):
            raise _provider_exception(result)
        return result

    @staticmethod
    def _fallback_extract(messages: list[dict]) -> list[dict]:
        """缺省兜底（契约 Q2 裁决形态）：单条 project_context，确定性、无语义质量承诺。

        消息正文字段 = text（openapi.yaml Message schema 真相源，required [role, text]）。
        """
        last = str(messages[-1].get("text", "")) if messages else ""
        snippet = last[:200]
        return [{
            "type": "project_context",
            "content": snippet,
            "importance": 80,
            "source_quote": snippet,
            "tags": [],
        }]

    def _hash_vector(self, text: str) -> np.ndarray:
        """确定性哈希向量：同文本恒同向量、跨进程可复现；高维下互异文本近似正交。"""
        seed = int.from_bytes(hashlib.sha256(text.encode("utf-8")).digest()[:8], "big")
        v = np.random.default_rng(seed).standard_normal(self._dim)
        v /= np.linalg.norm(v)
        return v.astype("<f4")