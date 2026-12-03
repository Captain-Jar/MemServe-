"""静态检查（D7）：memserve/ 下禁止直调系统时间 / SQL 当前时间。

业务代码取时一律经 runtime/clock.py（全局唯一可注入时钟）；
出现 datetime.now( / time.time( / CURRENT_TIMESTAMP / date('now') 即失败。
豁免：clock.py 自身（生产实现必须读系统时间）；tests/ 不在扫描范围。
"""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

_FORBIDDEN = [
    re.compile(r"datetime\.now\("),
    re.compile(r"time\.time\("),
    re.compile(r"CURRENT_TIMESTAMP"),
    re.compile(r"date\(['\"]now['\"]\)"),
]

_EXEMPT_FILES = {"clock.py"}


def test_no_direct_time_in_memserve():
    violations = []
    for py_file in sorted((REPO_ROOT / "memserve").rglob("*.py")):
        if py_file.name in _EXEMPT_FILES:
            continue
        text = py_file.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            for pattern in _FORBIDDEN:
                if pattern.search(line):
                    violations.append(
                        f"{py_file.relative_to(REPO_ROOT)}:{lineno}: {line.strip()}"
                    )
    assert not violations, (
        "检测到直调系统时间 / SQL 当前时间（必须经 runtime/clock.py 取时，D7）：\n"
        + "\n".join(violations)
    )
