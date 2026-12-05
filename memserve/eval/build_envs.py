"""M18 A/B/C 三组环境一键搭建与校验（T5.2，REQ-020 / AC-020-2）。

三组定义（00-需求文档.md:398-402,422 原文核对）：
- A：无记忆基线——同一 Agent、同一回答模型，**不接入任何记忆**（:400）。
  A 组不是 MemServe 的配置组合，而是**绕过整个服务**：无 MemServe 实例，
  run_eval（T5.3）以 --group A 走直连 LLM 分支（方案 1，任务 §三；
  空壳方案被否：空库仍可能产生「记忆意识」回答，污染基线）。
- B：朴素记忆——四开关全关 + 向量检索开 + 提取开（:422）；
  **关键词通道 = 关**（Q2 决议，01-功能模块梳理.md:372-378，纳入不符项计数）。
- C：完整 MemServe——全部开（:422），关键词通道开（默认）。

依赖边（01:532 / 02:144）：eval 仅经 adapters/sdk.py 公开接口 + runtime/config.py
公开配置面（供开关校验读取）；不得 import 业务内部实现（AST 静态测试固化）。

「实际生效配置」读取方式（任务 §四 + 依赖边的调和，代码地图 §0 记录）：
1. B/C 经公开 CLI 子进程启动（python -m memserve serve --config <生成toml>），黑盒；
2. readyz=200 + sdk whoami=200 证明服务以该配置运行中（配置非法会 fail-fast 拒绝启动）；
3. 经 load_config（服务启动同一加载器，bootstrap 步 1）读取**运行中服务加载的同一 TOML**
   得生效值——D8 配置经重启生效、无运行时覆盖路径，文件即生效面；
4. 开关「配置→行为」的生效性由 T3.1~T3.5 语义测试保证（本脚本校验配置面符合定义）；
   T7.1 起追加**行为面校验**（根因修复：conflict_enabled 曾是无消费点的死开关，配置面
   校验恒绿）——真实 provider 下对 B/C 各启动一个探针专用服务（独立 data_dir，不写评测库），
   灌入 CU-01 矛盾文本对：B 不得出现 superseded，C 必须出现（阳性对照，防探针空泛通过）。
   成本：每组 2 次 add（提取+embedding），约 ¥0.05 量级，独立于完整评测可单独运行。
   mock / --no-launch 模式显式跳过并在 manifest 记录 skipped_reason。

用法：python -m memserve.eval.build_envs --base memserve.toml --out data/eval-envs
退出码：三组不符项总数 = 0 → 0；否则 1（AC-020-2）。
"""

from __future__ import annotations

import argparse
import copy
import json
import socket
import subprocess
import sys
import time
import tomllib
import uuid
from contextlib import contextmanager
from pathlib import Path

import httpx

from memserve.adapters.sdk import MemServeClient
from memserve.runtime.config import Config, load_config

REPO_ROOT = Path(__file__).resolve().parents[2]

# B/C 组 [internal] 定义值（四开关语义 00:410-419；Q2 关键词通道 01:372-378；
# degrade=False 保证向量检索路径（AC-012 降级开关不得干扰评测））
GROUP_B_INTERNAL = {
    "importance_enabled": False,
    "decay_enabled": False,
    "conflict_enabled": False,
    "forget_enabled": False,
    "keyword_channel": False,   # Q2：B 组仅向量检索
    "degrade": False,
}
GROUP_C_INTERNAL = {
    "importance_enabled": True,
    "decay_enabled": True,
    "conflict_enabled": True,
    "forget_enabled": True,
    "keyword_channel": True,
    "degrade": False,
}

DEFINITIONS = {
    "A": {"memory_connection": "off", "mode": "direct_llm", "memserve_instance": False},
    "B": {"internal": GROUP_B_INTERNAL, "extraction": "on", "vector_search": "on"},
    "C": {"internal": GROUP_C_INTERNAL, "extraction": "on", "vector_search": "on"},
}


def _toml_str(value) -> str:
    """最小 TOML 序列化（覆盖配置面类型：dict/str/int/float/bool/list；字符串用 JSON 转义）。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_str(v) for v in value) + "]"
    raise TypeError(f"不支持的 TOML 值类型：{type(value)}")


def _dump_toml(data: dict) -> str:
    lines: list[str] = []
    tables: list[tuple[str, dict]] = []
    array_tables: list[tuple[str, list]] = []
    for k, v in data.items():
        if isinstance(v, dict):
            tables.append((k, v))
        elif isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
            array_tables.append((k, v))
        else:
            lines.append(f"{k} = {_toml_str(v)}")
    for name, table in tables:
        lines.append(f"\n[{name}]")
        for k, v in table.items():
            lines.append(f"{k} = {_toml_str(v)}")
    for name, items in array_tables:
        for item in items:
            lines.append(f"\n[[{name}]]")
            for k, v in item.items():
                lines.append(f"{k} = {_toml_str(v)}")
    return "\n".join(lines) + "\n"


def generate_envs(base_path: Path, out_dir: Path) -> dict:
    """从基线配置生成 B/C 组 TOML（仅覆盖 [internal] 定义项）+ A 组定义。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    raw = tomllib.loads(Path(base_path).read_text(encoding="utf-8"))
    paths = {}
    for group, internal in (("B", GROUP_B_INTERNAL), ("C", GROUP_C_INTERNAL)):
        cfg = copy.deepcopy(raw)
        section = cfg.setdefault("internal", {})
        section.update(internal)
        # 提取开（AC-020-2）：worker 并发 >=1（config 护栏 ge=1，此处显式保证）
        section["worker_concurrency"] = max(1, int(section.get("worker_concurrency", 2)))
        # 每组独立数据目录（B/C 同时运行不得共库；评测环境互不污染）
        cfg.setdefault("server", {})["data_dir"] = str(out_dir / f"data_{group.lower()}")
        p = out_dir / f"group_{group.lower()}.toml"
        p.write_text(_dump_toml(cfg), encoding="utf-8")
        paths[group] = p
    return paths


def effective_switches(cfg: Config) -> dict:
    """从配置对象提取校验面（load_config 产物，服务启动同一加载器）。"""
    return {
        "importance_enabled": cfg.internal.importance_enabled,
        "decay_enabled": cfg.internal.decay_enabled,
        "conflict_enabled": cfg.internal.conflict_enabled,
        "forget_enabled": cfg.internal.forget_enabled,
        "keyword_channel": cfg.internal.keyword_channel,
        "degrade": cfg.internal.degrade,
        "worker_concurrency": cfg.internal.worker_concurrency,
        "embedding_configured": bool(cfg.embedding.base_url) or cfg.embedding.provider == "local"
                                or cfg.internal.mock,
    }


def verify_group(group: str, effective: dict) -> list[str]:
    """逐项比对「实际生效配置 == 组定义」，返回不符项清单（AC-020-2 计数面）。"""
    definition = DEFINITIONS[group]
    mismatches = []
    for key, expected in definition["internal"].items():
        actual = effective.get(key)
        if actual != expected:
            mismatches.append(f"{key}: 期望 {expected}，实际 {actual}")
    # 提取开 = worker 并发 >=1；向量检索开 = 非降级 + embedding 已配置
    if not (effective.get("worker_concurrency", 0) >= 1):
        mismatches.append(f"extraction: 期望 on（worker_concurrency>=1），实际 {effective.get('worker_concurrency')}")
    if effective.get("degrade") is not False or not effective.get("embedding_configured"):
        mismatches.append("vector_search: 期望 on（degrade=False 且 embedding 已配置），实际不符")
    return mismatches


# ---------- T7.1 行为面校验（AC-020-2 根因修复：配置面只证明「写对了」，行为面证明「生效了」） ----------

# 探针文本 = CU-01 setup 原文（docs/eval/cases.jsonl:17；开关开启时实测触发裁决，
# B/C 评测库各有 10/11 条 superseded 来自该批用例）。相似度无法经公开 API 精确控制，
# 判别力由 C 组阳性对照保证：同文本在 C 必须裁决，否则探针判无效（防空泛通过，L-3 教训）。
PROBE_OLD_TEXT = "项目前端一直用的是 Vue 2。"
PROBE_NEW_TEXT = "项目已经全面迁到 Svelte 了，不再用 Vue 2。"
PROBE_USER_PREFIX = "t71-conflict-probe"
PROBE_AGENT_ID = "t71-conflict-probe"


def run_behavior_probe(client, *, namespace: str, user_id: str | None = None,
                       timeout_s: float = 90.0) -> dict:
    """两条矛盾陈述 add → 等提取终态 → admin 列表计 superseded/active（sdk 黑盒，依赖边 01:532）。

    namespace 必传：admin Key 不绑定 namespace，add 省略会落 NULL 触发 500
    （intake.py:164 NOT NULL，T7.1 实测发现，已另行报告）。
    user_id 缺省用 uuid4 生成唯一值：防 content_hash 幂等窗口去重、防上次运行残留干扰计数
    （不用 time.time——D7 静态检查禁止 memserve/ 直调系统时间，test_no_direct_time.py）。
    valid = 两任务均 extracted 且至少 1 条记忆落库；不满足 → reason 说明，判定方计不符项。
    成本：2 次 add（各 1 次提取 + embedding），开关生效时 0 次 judge。
    """
    user_id = user_id or f"{PROBE_USER_PREFIX}-{uuid.uuid4().hex[:12]}"
    result = {"ran": True, "valid": False, "reason": "", "user_id": user_id,
              "extracted": 0, "failed": 0, "superseded": 0, "active": 0}
    tids = [client.add([{"role": "user", "text": text}],
                       user_id=user_id, agent_id=PROBE_AGENT_ID, namespace=namespace)["task_id"]
            for text in (PROBE_OLD_TEXT, PROBE_NEW_TEXT)]
    deadline = time.monotonic() + timeout_s
    statuses: dict = {}
    while time.monotonic() < deadline:
        statuses = {t: client.task_status(t)["status"] for t in tids}
        if all(s in ("extracted", "failed") for s in statuses.values()):
            break
        time.sleep(0.5)
    else:
        result["reason"] = f"提取 {timeout_s}s 内未到终态：{statuses}"
        return result
    result["extracted"] = sum(s == "extracted" for s in statuses.values())
    result["failed"] = sum(s == "failed" for s in statuses.values())
    result["superseded"] = client.list_memories(
        user_id=user_id, agent_id=PROBE_AGENT_ID, state="superseded")["pagination"]["total"]
    result["active"] = client.list_memories(
        user_id=user_id, agent_id=PROBE_AGENT_ID, state="active")["pagination"]["total"]
    if result["extracted"] == 2 and result["superseded"] + result["active"] >= 1:
        result["valid"] = True
    else:
        result["reason"] = (f"extracted={result['extracted']}、failed={result['failed']}、"
                            f"落库={result['superseded'] + result['active']}"
                            "（须两任务均 extracted 且至少 1 条落库）")
    return result


def verify_behavior(probe_b: dict, probe_c: dict) -> list[str]:
    """行为面不符项（归 B 组校验面；C 组探针是阳性对照，不是 C 的配置要求）。

    - 任一跳过（mock / --no-launch）→ 无行为面结论，返回空（manifest 记录 skipped_reason）；
    - 任一探针无效 → 校验无结论，计不符项（防「校验恒绿」）；
    - B 有效且 superseded>0 → conflict_enabled=false 未生效（T7.1 修复的死开关症状）；
    - C 有效且 superseded==0 → 阳性对照未触发裁决，探针文本失去判别力，B 校验无结论。
    """
    if not probe_b.get("ran") or not probe_c.get("ran"):
        return []
    if not probe_b["valid"]:
        return [f"行为面校验无效（B 探针）：{probe_b['reason']}"]
    if not probe_c["valid"]:
        return [f"行为面校验无效（C 阳性对照）：{probe_c['reason']}"]
    mismatches = []
    if probe_b["superseded"] > 0:
        mismatches.append(f"conflict_enabled=false 未生效：B 探针出现 "
                          f"{probe_b['superseded']} 条 superseded（期望 0）")
    if probe_c["superseded"] == 0:
        mismatches.append("C 阳性对照未触发裁决：探针文本失去判别力，B 组行为面校验无结论")
    return mismatches


def _probe_env_toml(env_toml: Path, out_dir: Path, group: str) -> Path:
    """探针专用环境：复用组配置，仅 data_dir 改指独立探针目录——
    不写 data_b/data_c 评测库（T7.1 约束：不改 A/C 组评测数据）。"""
    raw = tomllib.loads(env_toml.read_text(encoding="utf-8"))
    raw.setdefault("server", {})["data_dir"] = str(out_dir / f"probe_data_{group.lower()}")
    p = out_dir / f"group_{group.lower()}_probe.toml"
    p.write_text(_dump_toml(raw), encoding="utf-8")
    return p


def launch_and_probe(toml_path: Path, out_dir: Path, group: str) -> dict:
    """启动探针专用服务 → 跑冲突开关行为探针 → 停止。仅真实 provider 执行。

    mock 的向量是内容 hash 伪随机，两条文本相似度不可控，探针无判别力 → 显式跳过并留痕。
    """
    cfg = load_config(toml_path)
    if cfg.internal.mock:
        return {"ran": False,
                "skipped_reason": "mock provider 无真实相似度语义，行为面校验仅在真实 provider 下执行"}
    probe_toml = _probe_env_toml(toml_path, out_dir, group)
    with launch_service(probe_toml, out_dir / f"group_{group.lower()}_probe.log") as (base, _port):
        admin_key = next(k.key for k in cfg.keys if k.role == "admin")
        with MemServeClient(base, admin_key) as client:
            return run_behavior_probe(client, namespace=cfg.namespaces.declared[0])


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def launch_service(toml_path: Path, log_path: Path, port: int | None = None):
    """公开 CLI 子进程启动服务（黑盒）→ readyz 就绪 → yield (base_url, port) → 停止。

    T5.3 run_eval 复用（评测期间保持运行）；配置非法会 fail-fast，就绪即配置生效证明。
    """
    port = port or _free_port()
    with log_path.open("w", encoding="utf-8") as logf:
        proc = subprocess.Popen(
            [sys.executable, "-m", "memserve", "serve",
             "--config", str(toml_path), "--port", str(port)],
            cwd=REPO_ROOT, stdout=logf, stderr=subprocess.STDOUT,
        )
        try:
            base = f"http://127.0.0.1:{port}"
            deadline = time.monotonic() + 30
            ready = False
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(f"服务启动失败（退出码 {proc.returncode}），见 {log_path}")
                try:
                    if httpx.get(f"{base}/readyz", timeout=2).status_code == 200:
                        ready = True
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.2)
            if not ready:
                raise RuntimeError(f"服务 30s 内未就绪，见 {log_path}")
            yield base, port
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


def launch_and_verify(toml_path: Path, out_dir: Path, group: str) -> dict:
    """启动 → 运行证明 → 读生效配置 → 校验 → 停止（AC-020-2）。"""
    with launch_service(toml_path, out_dir / f"group_{group.lower()}.log") as (base, port):
        cfg = load_config(toml_path)
        admin_key = next(k.key for k in cfg.keys if k.role == "admin")
        with MemServeClient(base, admin_key) as client:
            who = client.whoami()
        effective = effective_switches(cfg)  # config.py 公开配置面（01:532 指定读取路径）
        return {
            "config_path": str(toml_path),
            "endpoint": base,
            "verified_running": True,
            "whoami": who,
            "effective": effective,
            "mismatches": verify_group(group, effective),
        }


def build_envs(base_path: Path, out_dir: Path, launch: bool = True) -> dict:
    """一键搭建三组 + 校验 + 机器可读 manifest（供 T5.3 run_eval 消费）。"""
    out_dir = Path(out_dir)
    paths = generate_envs(Path(base_path), out_dir)
    base_raw = tomllib.loads(Path(base_path).read_text(encoding="utf-8"))
    llm = base_raw.get("llm", {})
    groups: dict = {
        "A": {
            "definition": DEFINITIONS["A"],
            "memserve_instance": False,   # A 组绕过服务（00:400），无实例可启动
            "runner": "run_eval.py --group A（T5.3 直连 LLM 分支）",
            "mismatches": [],             # 结构校验：定义即「无实例」，生成阶段恒满足
            "mismatch_count": 0,
        },
    }
    for group in ("B", "C"):
        if launch:
            result = launch_and_verify(paths[group], out_dir, group)
            result["behavior_probe"] = launch_and_probe(paths[group], out_dir, group)
        else:
            cfg = load_config(paths[group])
            result = {"config_path": str(paths[group]), "verified_running": False,
                      "effective": effective_switches(cfg),
                      "mismatches": verify_group(group, effective_switches(cfg)),
                      "behavior_probe": {"ran": False,
                                         "skipped_reason": "--no-launch 离线模式，未执行行为面校验"}}
        result["definition"] = DEFINITIONS[group]
        result["mismatch_count"] = len(result["mismatches"])
        groups[group] = result
    # T7.1 行为面不符项归 B 组（C 探针为阳性对照）；须两组探针都完成后判定
    behavior_mm = verify_behavior(groups["B"]["behavior_probe"], groups["C"]["behavior_probe"])
    groups["B"]["mismatches"].extend(behavior_mm)
    groups["B"]["mismatch_count"] = len(groups["B"]["mismatches"])
    total = sum(g["mismatch_count"] for g in groups.values())
    manifest = {
        "manifest_version": 1,
        "groups": groups,
        # 同一回答模型（00:400 A 组「同一 Agent、同一回答模型」）；敏感值不入 manifest
        "answering_model": {"base_url": llm.get("base_url", ""), "model": llm.get("model", ""),
                            "same_for_all_groups": True},
        "cases": "docs/eval/cases.jsonl",
        "ac_020_2": {"total_mismatches": total, "pass": total == 0},
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="A/B/C 三组评测环境一键搭建与校验（AC-020-2）")
    parser.add_argument("--base", default="memserve.toml", help="基线配置（llm/embedding/keys 来源）")
    parser.add_argument("--out", default="data/eval-envs", help="环境产物目录（gitignore 内）")
    parser.add_argument("--no-launch", action="store_true",
                        help="仅生成与配置面校验，不启动服务（离线快速检查；AC-020-2 正式校验须启动）")
    args = parser.parse_args(argv)
    manifest = build_envs(Path(args.base), Path(args.out), launch=not args.no_launch)
    for name, g in manifest["groups"].items():
        print(f"组 {name}: 不符项 {g['mismatch_count']}"
              + (f"（运行证明 {g.get('verified_running')}）" if "verified_running" in g else "（无实例，直连 LLM）"))
        for m in g["mismatches"]:
            print(f"  - {m}")
        probe = g.get("behavior_probe")
        if probe is not None:
            if probe.get("ran"):
                print(f"  行为面探针: valid={probe['valid']} "
                      f"superseded={probe['superseded']} active={probe['active']}")
            else:
                print(f"  行为面探针: 跳过（{probe.get('skipped_reason', '')}）")
    print(f"AC-020-2: total_mismatches={manifest['ac_020_2']['total_mismatches']}, "
          f"pass={manifest['ac_020_2']['pass']}")
    print(f"manifest: {Path(args.out) / 'manifest.json'}")
    return 0 if manifest["ac_020_2"]["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())