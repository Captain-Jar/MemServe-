"""文档路径引用校验：引用的文件/目录必须真实存在。

扫描 CLAUDE.md 与 docs/rules/*.md 中出现的所有 docs/... 与 memserve/... 路径引用，
断言对应路径存在，不存在则测试失败。
目的：把路径笔误拦在测试阶段（如 api-rules.md vs api_rules.md，同类错误已发生两次），
不依赖人工检查。

书写约定：路径引用请用反引号包裹或与上下文以空格分隔，
避免路径后紧跟中文被并入匹配（匹配以空白/引号/括号/常见标点终止）。
"""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# 匹配 docs/... 或 memserve/... 引用；排除 scripts/、tests/ 等其他前缀（不在本测试范围）
_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_/])((?:docs|memserve)/[^\s`'\"()（）<>{}|,，。；;：:]+)"
)


def _iter_source_files():
    yield REPO_ROOT / "CLAUDE.md"
    yield from sorted((REPO_ROOT / "docs" / "rules").glob("*.md"))


def _extract_refs(text):
    refs = set()
    for match in _PATH_RE.finditer(text):
        # 去掉英文句尾标点（如 "migrations.py." 的尾点）
        refs.add(match.group(1).rstrip(".,;:"))
    return refs


def test_doc_path_refs_exist():
    missing = []
    for source in _iter_source_files():
        text = source.read_text(encoding="utf-8")
        for ref in sorted(_extract_refs(text)):
            if not (REPO_ROOT / ref).exists():
                missing.append(f"{source.relative_to(REPO_ROOT)} -> {ref}")
    assert not missing, "文档引用的路径不存在:\n" + "\n".join(missing)