"""AC 追溯元测试（T4.2 核心产出，任务 §1.2）：

1. test_every_ac_has_mapped_tests —— 防漏：应覆盖的每条 AC 至少映射一个测试；
2. test_all_mapped_nodeids_exist —— 防假覆盖：映射的 nodeid 必须真实存在于测试套件
   （pytest --collect-only 比对；参数化测试允许 [param] 后缀）；
3. test_no_orphan_ac —— 防编号笔误：映射表不出现需求文档中不存在的 AC。

口径：总 AC 102（需求文档解析）− MS5 10 条 = 本任务应覆盖 92（05-plan:28）。
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import ac_map

REPO_ROOT = Path(__file__).resolve().parents[2]


def _requirement_acs() -> set[str]:
    text = (REPO_ROOT / "docs" / "02-design" / "00-需求文档.md").read_text(encoding="utf-8")
    return set(re.findall(r"AC-\d{3}-\d+", text))


def test_every_ac_has_mapped_tests():
    """应覆盖 AC 集合（102 − MS5 10）与映射表条目一一对应，无漏无空。"""
    expected = _requirement_acs() - ac_map.MS5_EXCLUDED
    assert len(_requirement_acs()) == 102  # 总数口径（00-AC测试映射.md 总账一致）
    assert len(ac_map.MS5_EXCLUDED) == 10
    assert len(expected) == 92  # 05-plan/01-任务拆解与里程碑.md:28
    missing = expected - set(ac_map.AC_MAP)
    assert not missing, f"有 AC 但无映射：{sorted(missing)}"
    assert set(ac_map.AC_MAP) == expected  # 一一对应（多出的条目由 orphan 测试细分）
    for ac, nodeids in ac_map.AC_MAP.items():
        assert nodeids, f"{ac} 映射为空（不允许占位）"


def test_all_mapped_nodeids_exist():
    """映射表中每个 nodeid 真实存在（--collect-only 比对，防「映射到不存在的测试」）。"""
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/", "--collect-only", "-q"],
        cwd=REPO_ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=300,
    )
    collected = {ln.strip() for ln in proc.stdout.splitlines() if "::" in ln}
    assert collected, "collect-only 无输出（收集失败）"
    bad = []
    for ac, nodeids in ac_map.AC_MAP.items():
        for nid in nodeids:
            # 参数化测试：基础 nodeid 匹配任一 [param] 变体
            if not any(c == nid or c.startswith(nid + "[") for c in collected):
                bad.append(f"{ac} -> {nid}")
    assert not bad, "映射到不存在的 nodeid：\n" + "\n".join(bad)


def test_no_orphan_ac():
    """反向：AC_MAP / MS5_EXCLUDED 不出现需求文档中不存在的 AC 编号。"""
    known = _requirement_acs()
    orphans = set(ac_map.AC_MAP) - known
    assert not orphans, f"映射表含需求文档不存在的 AC：{sorted(orphans)}"
    bad_excluded = ac_map.MS5_EXCLUDED - known
    assert not bad_excluded, f"MS5 排除集含不存在的 AC：{sorted(bad_excluded)}"
    assert not (set(ac_map.AC_MAP) & ac_map.MS5_EXCLUDED)  # 两集不相交