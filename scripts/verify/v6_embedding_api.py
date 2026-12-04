"""V6 验证：外部 embedding API 连通性 + 时延 + 计费口径（02 §1.2，Q1 选 B 后主线项）。

子命令（按用户指定顺序执行，每步通过才进下一步）：
- check-config    配置自检（不调用 API）：打印生效配置，api_key 脱敏为 sk-***<后4位>；
                  校验 embedding.base_url 以 /compatible-mode/v1 结尾、dim=512、Key 非空
- smoke-embedding embedding smoke（≤3 次调用）：model 名确认（不存在则试 -flash，
                  记录两次原始错误码）；dimensions=512 是否生效（返回其他维度立即停止）；
                  返回结构 data[0].embedding 长度与 usage token 口径
- smoke-llm       LLM smoke（1 次）：deepseek-chat 最小请求；输出脱敏，
                  错误回显 Authorization 头一律替换 <redacted>
- bench           正式 V6：单条（约 30 token）×20 + 批量（10 条）×20，
                  判定连通 / 单次 P95 ≤ 300ms / 维度 = 512

脱敏纪律：结果 JSON 与落档文档不得出现任何 key 片段（含后 4 位）；
仅 check-config 的终端输出按用户要求显示 sk-***<后4位>。所有打印文本经 redact() 过滤。
不写业务逻辑；不自行换模型或改代码绕过失败（model 名 -flash 回退是用户指定的唯一步骤）。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from _common import pctl, write_result

_SECRETS: list[str] = []


def redact(text: str) -> str:
    """任何输出文本中出现的 key 全值替换为 <redacted>（防错误信息回显 Authorization）。"""
    for s in _SECRETS:
        if s:
            text = text.replace(s, "<redacted>")
    return text


def safe_print(text: str = "") -> None:
    print(redact(str(text)), flush=True)


def mask_key(key: str) -> str:
    if not key:
        return "(空)"
    return f"{key[:3]}***{key[-4:]}" if len(key) > 8 else "***"


def load_cfg(config_path: str):
    from memserve.runtime.config import load_config

    cfg = load_config(config_path)
    _SECRETS.extend([cfg.llm.api_key, cfg.embedding.api_key] + [k.key for k in cfg.keys])
    return cfg


def write_json(name: str, payload: dict) -> None:
    """结果落盘：先整体脱敏再写（JSON 内不得出现任何 key 片段）。"""
    text = redact(json.dumps(payload, ensure_ascii=False, indent=2))
    out = Path(__file__).resolve().parent / "results" / f"{name}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text + "\n", encoding="utf-8")
    safe_print(text)


# ---------- 第 0 步 · 配置自检 ----------


def cmd_check_config(args) -> int:
    cfg = load_cfg(args.config)
    dump = cfg.model_dump()
    dump["llm"]["api_key"] = mask_key(cfg.llm.api_key)
    dump["embedding"]["api_key"] = mask_key(cfg.embedding.api_key)
    for i, k in enumerate(dump["keys"]):
        k["key"] = mask_key(cfg.keys[i].key)
    safe_print(json.dumps(dump, ensure_ascii=False, indent=2))

    checks = {
        "embedding.base_url 以 /compatible-mode/v1 结尾":
            cfg.embedding.base_url.endswith("/compatible-mode/v1"),
        "embedding.dim == 512": cfg.embedding.dim == 512,
        "embedding.api_key 非空": bool(cfg.embedding.api_key),
        "embedding.model 非空": bool(cfg.embedding.model),
        "llm.base_url 非空": bool(cfg.llm.base_url),
        "llm.model 非空": bool(cfg.llm.model),
        "llm.api_key 非空": bool(cfg.llm.api_key),
    }
    for name, ok in checks.items():
        safe_print(f"[{'PASS' if ok else 'FAIL'}] {name}")
    passed = all(checks.values())
    safe_print(f"check-config: {'PASS' if passed else 'FAIL（停止，不调用 API）'}")
    return 0 if passed else 1


# ---------- 第 1 步 · embedding smoke ----------

SMOKE_TEXT = "MemServe 外部向量化连通性验证样本，中文短句。"


def _err_info(exc) -> dict:
    """原始错误码/状态/消息（脱敏后记录，不改写不吞错）。"""
    info = {"type": type(exc).__name__}
    for attr in ("status_code", "code", "message"):
        v = getattr(exc, attr, None)
        if v is not None:
            info[attr] = redact(str(v))
    body = getattr(exc, "body", None)
    if body is not None:
        info["body"] = json.loads(redact(json.dumps(body, ensure_ascii=False, default=str)))
    if "message" not in info:
        info["message"] = redact(str(exc))
    return info


def _is_model_not_found(info: dict) -> bool:
    text = json.dumps(info, ensure_ascii=False).lower()
    status = info.get("status_code")
    return status in (400, 404) and any(
        w in text for w in ("model_not_found", "not exist", "not found", "不存在", "invalidparameter", "invalid_parameter")
    )


def cmd_smoke_embedding(args) -> int:
    from openai import OpenAI

    cfg = load_cfg(args.config)
    client = OpenAI(base_url=cfg.embedding.base_url, api_key=cfg.embedding.api_key,
                    timeout=30, max_retries=0)
    models = [cfg.embedding.model, cfg.embedding.model + "-flash"]
    attempts = []
    for i, model in enumerate(models):
        t0 = time.perf_counter()
        try:
            resp = client.embeddings.create(model=model, input=SMOKE_TEXT, dimensions=512)
            ms = (time.perf_counter() - t0) * 1000
            emb = resp.data[0].embedding
            usage = resp.usage.model_dump() if resp.usage else None
            attempts.append({"model": model, "ok": True, "latency_ms": round(ms, 1),
                             "embedding_len": len(emb), "usage": usage,
                             "data_count": len(resp.data)})
            dim_ok = len(emb) == 512
            write_json("V6-smoke-embedding", {
                "attempts": attempts, "dimensions_param": 512,
                "dimension_matches_512": dim_ok,
                "pass": dim_ok,
                "note": "维度 != 512 → 立即停止报告（provider 忽略 dimensions 参数）" if not dim_ok else "",
            })
            return 0 if dim_ok else 1
        except Exception as exc:  # noqa: BLE001 —— 原始错误全量记录后按规则分流
            info = _err_info(exc)
            attempts.append({"model": model, "ok": False,
                             "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                             "error": info})
            if i == 0 and _is_model_not_found(info):
                safe_print(f"model {model} 不存在类错误，按用户指定回退试 -flash（第 2 次调用）")
                continue
            break  # 其他错误：停止，不绕过
    write_json("V6-smoke-embedding", {"attempts": attempts, "pass": False})
    return 1


# ---------- 第 2 步 · LLM smoke ----------


def cmd_smoke_llm(args) -> int:
    from openai import OpenAI

    cfg = load_cfg(args.config)
    client = OpenAI(base_url=cfg.llm.base_url, api_key=cfg.llm.api_key,
                    timeout=cfg.llm.timeout_seconds, max_retries=0)
    t0 = time.perf_counter()
    try:
        resp = client.chat.completions.create(
            model=cfg.llm.model,
            messages=[{"role": "user", "content": "连通性验证：请只回复 OK"}],
            max_tokens=8,
        )
        ms = (time.perf_counter() - t0) * 1000
        payload = {
            "model": cfg.llm.model, "ok": True, "latency_ms": round(ms, 1),
            "reply": redact(resp.choices[0].message.content or ""),
            "usage": resp.usage.model_dump() if resp.usage else None,
            "pass": True,
        }
        write_json("V6-smoke-llm", payload)
        return 0
    except Exception as exc:  # noqa: BLE001
        write_json("V6-smoke-llm", {"model": cfg.llm.model, "ok": False,
                                    "error": _err_info(exc), "pass": False})
        return 1


# ---------- 第 3 步 · 正式 V6 ----------

BENCH_SINGLE = "MemServe 检索时延基准查询样本：项目背景与偏好记忆。"
BENCH_BATCH = [f"批量向量化基准样本第{i}条：记忆内容与上下文摘要。" for i in range(10)]


def cmd_bench(args) -> int:
    from openai import OpenAI

    cfg = load_cfg(args.config)
    client = OpenAI(base_url=cfg.embedding.base_url, api_key=cfg.embedding.api_key,
                    timeout=30, max_retries=0)
    model = args.model or cfg.embedding.model
    single_lat, batch_lat, dims = [], [], set()
    single_tokens, batch_tokens = [], []
    errors = []
    for i in range(args.repeat):
        try:
            t0 = time.perf_counter()
            r = client.embeddings.create(model=model, input=BENCH_SINGLE, dimensions=512)
            single_lat.append((time.perf_counter() - t0) * 1000)
            dims.add(len(r.data[0].embedding))
            if r.usage:
                single_tokens.append(r.usage.prompt_tokens)
        except Exception as exc:  # noqa: BLE001
            errors.append({"phase": "single", "i": i, "error": _err_info(exc)})
    for i in range(args.repeat):
        try:
            t0 = time.perf_counter()
            r = client.embeddings.create(model=model, input=BENCH_BATCH, dimensions=512)
            batch_lat.append((time.perf_counter() - t0) * 1000)
            dims.update(len(d.embedding) for d in r.data)
            if r.usage:
                batch_tokens.append(r.usage.prompt_tokens)
        except Exception as exc:  # noqa: BLE001
            errors.append({"phase": "batch", "i": i, "error": _err_info(exc)})

    def stats(lat):
        if not lat:
            return None
        return {"n": len(lat), "p50_ms": round(pctl(lat, 0.5), 1),
                "p95_ms": round(pctl(lat, 0.95), 1), "max_ms": round(max(lat), 1)}

    single, batch = stats(single_lat), stats(batch_lat)
    passed = (not errors and single is not None and dims == {512}
              and single["p95_ms"] <= 300)
    write_json("V6", {
        "model": model, "base_url": cfg.embedding.base_url,
        "params": {"repeat": args.repeat, "batch_size": len(BENCH_BATCH),
                   "dimensions_param": 512,
                   "single_text_chars": len(BENCH_SINGLE)},
        "single": single, "batch": batch,
        "dims_observed": sorted(dims), "errors": errors,
        "usage_tokens": {
            "single_prompt_tokens_samples": single_tokens[:5],
            "single_prompt_tokens_avg": round(sum(single_tokens) / len(single_tokens), 1) if single_tokens else None,
            "batch_prompt_tokens_samples": batch_tokens[:5],
            "batch_prompt_tokens_avg": round(sum(batch_tokens) / len(batch_tokens), 1) if batch_tokens else None,
        },
        "threshold_single_p95_ms": 300, "pass": passed,
    })
    return 0 if passed else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="V6 外部 embedding API 验证（输出全程脱敏）")
    ap.add_argument("command", choices=["check-config", "smoke-embedding", "smoke-llm", "bench"])
    ap.add_argument("--config", default="/app/memserve.toml")
    ap.add_argument("--model", default=None, help="bench 用模型名（默认取配置；smoke 确认后的名字）")
    ap.add_argument("--repeat", type=int, default=20)
    args = ap.parse_args()
    try:
        return {"check-config": cmd_check_config, "smoke-embedding": cmd_smoke_embedding,
                "smoke-llm": cmd_smoke_llm, "bench": cmd_bench}[args.command](args)
    except Exception as exc:  # noqa: BLE001 —— 顶层兜底：脱敏后打印，不泄露 key
        safe_print(redact(f"{type(exc).__name__}: {exc}"))
        return 1


if __name__ == "__main__":
    sys.exit(main())
