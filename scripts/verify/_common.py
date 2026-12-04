"""T1.6 主线验证公共助手：环境指纹 + 结果落盘（scripts/verify/results/）。

口径（02 §1.2 / §5 D9）：性能与兼容性判定一律以容器内数字为准；
本目录脚本只做验证，不含业务逻辑，不混进 memserve/（2026-12-04 裁决）。
结果 JSON 同时打印到 stdout 并落盘：裸机写 results/<名称>.json，容器内写 /tmp/verify-results/
（docker cp 取出后归档 results/），供 docs/06-verify/ 落档引用。验证产物一律不写生产数据卷。
"""

from __future__ import annotations

import json
import os
import platform
import sqlite3
import sys
from pathlib import Path


def _default_results_dir() -> Path:
    """结果落点：容器内一律 /tmp（docker cp 取出后归档仓库），裸机直接落仓库 results/。

    2026-12-04 规范修订：验证产物（临时库/结果文件）不得写入生产数据卷 /app/data。
    可用环境变量 MEMSERVE_VERIFY_RESULTS_DIR 显式覆盖。
    """
    if Path("/.dockerenv").exists():
        return Path("/tmp/verify-results")
    return Path(__file__).resolve().parent / "results"


RESULTS_DIR = Path(os.environ.get("MEMSERVE_VERIFY_RESULTS_DIR") or _default_results_dir())


def env_fingerprint() -> dict:
    """环境指纹：判定数字必须能回溯到采集环境（容器内 vs 裸机）。"""
    return {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "sqlite": sqlite3.sqlite_version,
        "in_container": Path("/.dockerenv").exists(),
    }


def write_result(name: str, payload: dict) -> Path:
    payload = {"verify": name, "env": env_fingerprint(), **payload}
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    out = RESULTS_DIR / f"{name}.json"
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return out


def pctl(values: list[float], q: float) -> float:
    """百分位（线性插值）；values 非空。"""
    if not values:
        raise ValueError("空样本无法计算百分位")
    s = sorted(values)
    pos = (len(s) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def fresh_db(path: Path) -> Path:
    """删除本脚本自建的基准库文件（仅限验证产物前缀，防误删业务库）。"""
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    return path
