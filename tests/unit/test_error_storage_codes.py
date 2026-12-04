"""语义码 → DB 存储码映射单测（2026-12-04 裁决：5→5，网关契约值不动）。

出处核对（CLAUDE.md 规则 6）：
- scripts/sql/schema.sql:54-56 —— tasks.error_type CHECK 五枚举；
- docs/02-design/03-数据库设计.md §2.7 D-6 —— 存储码与展示解耦；
- docs/04-api/openapi.yaml:1141 —— TaskStatusData.error_type 枚举 = 存储码（API 读取面）。
CHECK 集合在此硬编码：将来 schema 改动而映射未同步时，本测试失败而非静默失效。
"""

from __future__ import annotations

import pytest

from memserve.llm.errors import ErrorType, to_storage_code

# schema.sql:54-56 CHECK 允许集合（硬编码断言基准，防 schema 改动后静默失效）
CHECK_ALLOWED = {"timeout", "http_429", "http_5xx", "http_400", "content_violation"}

PAIRS = [
    (ErrorType.TIMEOUT, "timeout"),
    (ErrorType.RATE_LIMIT, "http_429"),
    (ErrorType.SERVER_ERROR, "http_5xx"),
    (ErrorType.BAD_REQUEST, "http_400"),
    (ErrorType.CONTENT_VIOLATION, "content_violation"),
]


@pytest.mark.parametrize(("semantic", "storage"), PAIRS)
def test_five_to_five_mapping(semantic, storage):
    assert to_storage_code(semantic) == storage
    assert to_storage_code(semantic.value) == storage  # 字符串入参同效


def test_mapping_covers_check_set_exactly():
    mapped = {to_storage_code(e) for e in ErrorType}
    assert mapped == CHECK_ALLOWED  # 双射：不多不少，全在 CHECK 允许集合内
    assert len(PAIRS) == 5


def test_unknown_semantic_code_rejected():
    with pytest.raises(ValueError):
        to_storage_code("http_429")  # 存储码不是语义码——两层不得互相替代