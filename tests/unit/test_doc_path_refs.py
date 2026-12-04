"""文档路径引用校验：引用的文件/目录必须真实存在。

扫描范围：CLAUDE.md，docs/rules 与 docs/02-design 及 docs/05-plan 下的 Markdown，
docs/04-api 下的 YAML，memserve 与 tests 下的全部 Python 源码，
提取其中所有 docs/... 与 memserve/... 路径引用，以及根级容器三件套
（Dockerfile / docker-compose.yml / .dockerignore，2026-12-04 选型 13 改判新增），
断言对应路径存在，不存在则测试失败。
目的：把路径笔误与文档移动后的失效引用拦在测试阶段
（如 api-rules.md vs api_rules.md，同类错误已发生两次；
2026-12-04 需求三件套移入 docs/02-design 并统一 00- 前缀），不依赖人工检查。

两类豁免：
1. 含通配符（*）的引用是 glob 模式而非具体路径，跳过；
2. PLANNED_PATHS 白名单：设计文档定义、尚未实施的目标结构
   （见 docs/02-design/01-功能模块梳理.md §7、docs/02-design/02-整体架构设计.md §3/§4），
   实施落地后必须从白名单移除，由 test_planned_paths_not_yet_exist 反向断言强制。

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

# 根级容器三件套（2026-12-04 选型 13 两次改判：三档运行形态，验证/部署容器，见 02 §5 D9）；
# 精确字面匹配，前后不得紧跟路径/标识符字符，避免误匹配子串
_ROOT_FILE_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])(Dockerfile|docker-compose\.yml|\.dockerignore)(?![A-Za-z0-9_./-])"
)

# 计划中路径：设计文档定义的目标结构，尚未实施（2026-12-04 经确认采用白名单豁免）。
# 实施落地后必须移除对应条目，否则 test_planned_paths_not_yet_exist 失败。
PLANNED_PATHS = {
    # 2026-12-04 T1.1/T1.2 落地移除：memserve 六包骨架、Dockerfile / docker-compose.yml / .dockerignore
    # 2026-12-04 T2.1 落地移除：docs/07-code-map（首个代码地图已入库）
    # 2026-12-05 T5.1 落地移除：docs/eval（用例集 v1 已冻结；标注集复核中）
}


def _iter_source_files():
    yield REPO_ROOT / "CLAUDE.md"
    yield from sorted((REPO_ROOT / "docs" / "rules").glob("*.md"))
    yield from sorted((REPO_ROOT / "docs" / "02-design").glob("*.md"))
    yield from sorted((REPO_ROOT / "docs" / "05-plan").glob("*.md"))
    yield from sorted((REPO_ROOT / "docs" / "04-api").glob("*.yaml"))
    yield from sorted((REPO_ROOT / "memserve").rglob("*.py"))
    yield from sorted((REPO_ROOT / "tests").rglob("*.py"))


def _extract_refs(text):
    refs = set()
    for match in _PATH_RE.finditer(text):
        # 去掉英文句尾标点（如 "migrations.py." 的尾点）
        ref = match.group(1).rstrip(".,;:")
        # 去掉 URI 片段（如 report.json#/gates/ac_022_1 的 JSON pointer）：
        # 片段定位文件内部结构，不是文件系统路径的一部分（T6.3 修复）
        ref = ref.split("#", 1)[0]
        if "*" in ref:
            continue  # glob 模式（如 docs/rules/*.md）不是具体路径引用
        refs.add(ref)
    # 根级容器三件套引用（Dockerfile / docker-compose.yml / .dockerignore）
    for match in _ROOT_FILE_RE.finditer(text):
        refs.add(match.group(1))
    return refs


def test_doc_path_refs_exist():
    missing = []
    for source in _iter_source_files():
        text = source.read_text(encoding="utf-8")
        for ref in sorted(_extract_refs(text)):
            if ref.rstrip("/") in PLANNED_PATHS:
                continue
            if not (REPO_ROOT / ref).exists():
                missing.append(f"{source.relative_to(REPO_ROOT)} -> {ref}")
    assert not missing, "文档引用的路径不存在:\n" + "\n".join(missing)


def test_planned_paths_not_yet_exist():
    """反向断言：白名单中的路径若已存在，说明实施已落地，必须从 PLANNED_PATHS 白名单移除。"""
    already = sorted(p for p in PLANNED_PATHS if (REPO_ROOT / p).exists())
    assert not already, (
        "以下计划中路径已存在，请从 PLANNED_PATHS 白名单移除:\n" + "\n".join(already)
    )


def test_ac019_3_security_model_declarations():
    """AC-019-3（00-需求文档.md:390，T4.2 文档审查类）：安全模型章节两条声明缺失数 = 0。

    断言文本出处：00-需求文档.md §4.1 信任边界声明（:359 / :361）。
    设计文档同步声明：01-功能模块梳理.md（M02 信任边界）与 04-API接口设计.md 均含
    「不校验」声明（T4.2 核对，代码地图 §2 记录）。防文档改稿时丢声明。
    """
    req = (REPO_ROOT / "docs" / "02-design" / "00-需求文档.md").read_text(encoding="utf-8")
    assert "安全模型" in req  # 独立章节存在
    assert "不校验 user_id 真实性" in req                      # 声明①（:359）
    assert "Key 泄露 = 该接入方全部终端用户记忆泄露" in req      # 声明②（:361）
    for design in ("01-功能模块梳理.md", "04-API接口设计.md"):
        text = (REPO_ROOT / "docs" / "02-design" / design).read_text(encoding="utf-8")
        assert "不校验" in text, f"{design} 缺信任边界声明"
