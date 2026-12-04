"""测试夹具（02-整体架构设计.md §4）：测试模式配置 / 时钟注入 / mock 网关 / 向量构造工具。

construct_vector 的 space 空间标记**只允许存在于本文件（测试工具）**——
mock 契约 §3.3 硬要求（2026-12-04 裁决）：不得写入向量 BLOB、不得写入 schema_meta、
不得被业务代码读取；防泄漏静态检查见 tests/unit/test_llm_mock.py。
"""

from __future__ import annotations

import numpy as np
import pytest

from memserve.llm.gateway import build_gateway
from memserve.runtime.clock import FakeClock
from memserve.runtime.config import Config
from memserve.runtime.store import Store

TEST_DIM = 64  # 与 MockProvider 默认维度一致；生产 dim 口径见 03 §4.1


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(start_ms=1_700_000_000_000)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "test.db")
    yield s
    s.close()


@pytest.fixture
def mock_cfg() -> Config:
    return Config(internal={"mock": True}, embedding={"dim": TEST_DIM})


@pytest.fixture
def gateway(mock_cfg, clock, store):
    return build_gateway(mock_cfg, clock, store)


@pytest.fixture
def mock(gateway):
    """mock 注入面（gateway.provider）；记录面在 gateway 本身。"""
    return gateway.provider


def construct_vector(ref, target: float, space: str = "cos") -> np.ndarray:
    """按目标相似度精确构造单位向量（契约 §3.3 硬要求，误差 < 1e-5 由单测断言）。

    v = c·u + √(1−c²)·w，w ⊥ u 且归一（二维子空间构造，确定性正交基）。
    space="cos"：原始余弦 ∈ [-1,1]（M07 路由阈值域，03 §4.3）；
    space="score"：R2 归一语义分 ∈ [0,1]（M11 打分域），按 cos = 2s − 1 反换算。
    返回 float32 小端（与 BLOB 口径一致）；space 标记到此为止，不进任何持久化层。
    """
    if space == "score":
        c = 2.0 * float(target) - 1.0
    elif space == "cos":
        c = float(target)
    else:
        raise ValueError(f"未知 space 标记 {space!r}（期望 cos/score）")
    if not -1.0 <= c <= 1.0:
        raise ValueError(f"目标余弦越界：{c}（期望 [-1,1]）")
    u = np.asarray(ref, dtype=np.float64)
    u = u / np.linalg.norm(u)
    # 取与 u 最不平行的坐标轴做 Gram-Schmidt，得确定性正交单位向量 w
    i = int(np.argmin(np.abs(u)))
    e = np.zeros_like(u)
    e[i] = 1.0
    w = e - np.dot(e, u) * u
    w = w / np.linalg.norm(w)
    v = c * u + np.sqrt(max(0.0, 1.0 - c * c)) * w
    return v.astype("<f4")


@pytest.fixture
def make_vector():
    return construct_vector