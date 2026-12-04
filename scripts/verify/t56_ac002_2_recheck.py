"""T5.6 · AC-002-2 真实链复验（只跑 1 次，成本约束）。

判据出处：docs/02-design/00-需求文档.md:152 —— 提交含明确偏好的对话片段后
轮询 search，≤ 30s（默认值，可配置）内可检索到；失败条件：超时仍不可检索
且任务未置 failed。轮询口径：每 1s 一次、n ≤ 30、±1s 粒度
（docs/02-design/00-AC测试映射.md:68-70）。

链路：admin key（无 namespace 绑定）→ POST /v1/add（body 带 namespace=bench，
出处 04-API接口设计.md:72）→ 每 1s 轮询 GET /v1/search（query=偏好关键词）→
记录 add 到可检索的总耗时。user_id=recheck-user 与压测数据（bench-user）隔离。

结果落盘：scripts/verify/results/T5.6-ac002-2-recheck.json。
"""
from __future__ import annotations

import json
import sys
import time
import tomllib
import urllib.parse
import urllib.request
from pathlib import Path

BASE_URL = "http://127.0.0.1:8000"
NAMESPACE = "bench"          # 与压测同 namespace（bench 已在 memserve.toml [namespaces] 声明）
USER_ID = "recheck-user"    # 独立 user_id，与压测注入数据隔离
AGENT_ID = "recheck-agent"
KEYWORD = "耶加雪菲"         # 对话中的明确偏好关键词，search 命中判定用
TEXT = ("跟你说个事，我以后喝咖啡只喝耶加雪菲，不加糖也不加奶，"
        "每天早上手冲一杯，雷打不动。")
POLL_INTERVAL_S = 1.0       # AC-002-2 判定口径：每 1s 轮询
POLL_LIMIT = 30             # ≤ 30s（需求文档:152）
OUT = (Path(__file__).resolve().parents[2] / "scripts" / "verify"
       / "results" / "T5.6-ac002-2-recheck.json")


def _admin_key(cfg_path: str = "memserve.toml") -> str:
    """从配置取 admin key（与 memserve/eval/bench.py:_admin_key 同口径）。"""
    with open(cfg_path, "rb") as f:
        cfg = tomllib.load(f)
    for entry in cfg.get("keys", []):
        if entry.get("role") == "admin":
            return entry["key"]
    raise RuntimeError("memserve.toml 中没有 admin key")


def _request(method: str, url: str, key: str,
             body: dict | None = None) -> tuple[int, dict]:
    data = (json.dumps(body, ensure_ascii=False).encode("utf-8")
            if body is not None else None)
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Authorization": f"Bearer {key}",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8") or "{}"
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw[:200]}


def main() -> int:
    key = _admin_key()
    t_start = time.monotonic()

    # 1) add：真实 LLM 提取链，异步受理（响应仅 task_id + accepted）
    status, body = _request("POST", f"{BASE_URL}/v1/add", key, {
        "messages": [{"role": "user", "text": TEXT}],
        "user_id": USER_ID, "agent_id": AGENT_ID, "namespace": NAMESPACE,
    })
    accept_s = time.monotonic() - t_start
    if status != 200 or body.get("data", {}).get("status") != "accepted":
        result = {"task": "T5.6", "ac": "AC-002-2", "pass": False,
                  "stage": "add", "http": status, "body": body,
                  "accept_s": round(accept_s, 3)}
        _write(result)
        return 1
    task_id = body["data"]["task_id"]

    # 2) 每 1s 轮询 search，≤ 30 轮；命中 = results 任一 content 含关键词
    qs = urllib.parse.urlencode({"query": KEYWORD, "user_id": USER_ID,
                                 "agent_id": AGENT_ID,
                                 "namespace": NAMESPACE, "top_k": 10})
    first_hit_s: float | None = None
    hit_poll_n: int | None = None
    degraded_seen = False
    non_200_polls = 0
    for n in range(1, POLL_LIMIT + 1):
        time.sleep(POLL_INTERVAL_S)
        status, body = _request("GET", f"{BASE_URL}/v1/search?{qs}", key)
        if status != 200:
            non_200_polls += 1
            continue
        data = body.get("data", {})
        degraded_seen = degraded_seen or bool(data.get("degraded"))
        for item in data.get("results", []):
            if KEYWORD in (item.get("content") or ""):
                first_hit_s = time.monotonic() - t_start
                hit_poll_n = n
                break
        if hit_poll_n is not None:
            break

    # 3) 未命中时补查任务状态（失败条件判定要素：超时不可检索且任务未置 failed）
    task_status = None
    if hit_poll_n is None:
        status, body = _request("GET", f"{BASE_URL}/v1/tasks/{task_id}", key)
        task_status = body.get("data", {}).get("status")

    # 通过 = 30 轮内命中且总耗时 ≤ 30s（±1s 粒度，AC映射:70）
    passed = hit_poll_n is not None and first_hit_s is not None \
        and first_hit_s <= POLL_LIMIT + 1.0
    result = {
        "task": "T5.6", "ac": "AC-002-2", "recheck": True, "real_llm": True,
        "namespace": NAMESPACE, "user_id": USER_ID, "query": KEYWORD,
        "task_id": task_id,
        "threshold_s": POLL_LIMIT,
        "accept_s": round(accept_s, 3),
        "hit_poll_n": hit_poll_n,
        "total_s_to_searchable": round(first_hit_s, 3) if first_hit_s else None,
        "non_200_polls": non_200_polls,
        "degraded_seen": degraded_seen,
        "task_status_on_miss": task_status,
        "pass": bool(passed),
    }
    _write(result)
    return 0 if passed else 1


def _write(result: dict) -> None:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    sys.exit(main())