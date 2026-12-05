"""T5.2 三组环境校验测试（AC-020-2，离线可跑：mock provider，不调真实 LLM）。

覆盖：生成配置符合定义 / A 组无实例结构 / 不符项检测反例 / 真实子进程启动校验 /
manifest 可消费且无敏感值 / eval 依赖边静态检查 / CLI 退出码。
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest

from memserve.eval import build_envs as be
from memserve.runtime.config import load_config

REPO_ROOT = Path(__file__).resolve().parents[2]

BASE_TOML = """
[server]
port = 8000
[llm]
base_url = "http://127.0.0.1:9/v1"
model = "mock-model"
api_key = "test-llm-key"
[embedding]
provider = "external"
base_url = "http://127.0.0.1:9/v1"
model = "mock-emb"
api_key = "test-emb-key"
dim = 4
[namespaces]
declared = ["default"]
[[keys]]
key = "test-admin-key"
role = "admin"
[[keys]]
key = "test-caller-key"
role = "caller"
namespace = "default"
[internal]
mock = true
worker_concurrency = 2
[tokenizer]
name = "cl100k_base"
"""


@pytest.fixture
def base(tmp_path):
    p = tmp_path / "base.toml"
    p.write_text(BASE_TOML, encoding="utf-8")
    return p


def test_generate_b_c_configs_match_definitions(base, tmp_path):
    paths = be.generate_envs(base, tmp_path / "envs")
    for group, expected in (("B", be.GROUP_B_INTERNAL), ("C", be.GROUP_C_INTERNAL)):
        cfg = load_config(paths[group])
        eff = be.effective_switches(cfg)
        for key, val in expected.items():
            assert eff[key] == val, f"{group}.{key}"
        assert eff["worker_concurrency"] >= 1  # 提取开
        assert cfg.internal.mock is True       # 基线 mock 保留（离线）
        assert cfg.server.data_dir.endswith(f"data_{group.lower()}")  # 独立数据目录


def test_group_a_definition_no_memserve_instance(base, tmp_path):
    manifest = be.build_envs(base, tmp_path / "envs", launch=False)
    a = manifest["groups"]["A"]
    assert a["definition"]["memory_connection"] == "off"
    assert a["definition"]["mode"] == "direct_llm"
    assert a["memserve_instance"] is False  # A 组绕过服务（00:400），非配置开关
    assert a["mismatch_count"] == 0


def test_verify_detects_mismatches_counterexample():
    """反例：任一开关偏离定义必须被检出（防「校验恒绿」）。"""
    base_eff = {
        "importance_enabled": False, "decay_enabled": False, "conflict_enabled": False,
        "forget_enabled": False, "keyword_channel": False, "degrade": False,
        "worker_concurrency": 2, "embedding_configured": True,
    }
    assert be.verify_group("B", base_eff) == []
    for key in ("importance_enabled", "decay_enabled", "conflict_enabled",
                "forget_enabled", "keyword_channel"):
        bad = dict(base_eff, **{key: True})
        assert be.verify_group("B", bad), key
    assert be.verify_group("B", dict(base_eff, worker_concurrency=0))     # 提取关
    assert be.verify_group("B", dict(base_eff, degrade=True))             # 向量检索被降级
    assert be.verify_group("B", dict(base_eff, embedding_configured=False))
    # C 组定义全开：B 的有效值对 C 必不符
    assert be.verify_group("C", base_eff)


def test_build_envs_launch_and_verify_offline(base, tmp_path):
    """AC-020-2 正式校验：真实子进程启动（mock 离线）→ 运行证明 → 生效配置比对。"""
    out = tmp_path / "envs"
    manifest = be.build_envs(base, out, launch=True)
    assert manifest["ac_020_2"] == {"total_mismatches": 0, "pass": True}
    for group in ("B", "C"):
        g = manifest["groups"][group]
        assert g["verified_running"] is True
        assert g["whoami"] == {"role": "admin"}
        assert g["mismatch_count"] == 0
        assert g["endpoint"].startswith("http://127.0.0.1:")
    assert (out / "manifest.json").is_file()


def test_manifest_consumable_and_no_secrets(base, tmp_path):
    out = tmp_path / "envs"
    manifest = be.build_envs(base, out, launch=False)
    text = (out / "manifest.json").read_text(encoding="utf-8")
    assert "test-admin-key" not in text and "test-caller-key" not in text
    assert "test-llm-key" not in text and "test-emb-key" not in text
    assert "api_key" not in text
    m = json.loads(text)
    assert m["manifest_version"] == 1
    assert set(m["groups"]) == {"A", "B", "C"}
    for group in ("B", "C"):
        g = m["groups"][group]
        assert {"definition", "effective", "mismatches", "mismatch_count", "config_path"} <= set(g)
    assert m["answering_model"]["same_for_all_groups"] is True
    assert m["cases"] == "docs/eval/cases.jsonl"


def test_eval_dependency_edge_static():
    """eval 依赖边（01:532）：仅 sdk 公开接口 + config.py 公开配置面 + httpx/stdlib。"""
    src = (REPO_ROOT / "memserve" / "eval" / "build_envs.py").read_text(encoding="utf-8")
    allowed = {"httpx", "memserve.runtime.config", "memserve.adapters.sdk"} | sys.stdlib_module_names
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in allowed, alias.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert mod.split(".")[0] in allowed or mod in allowed, mod
    for forbidden in ("memserve.memory", "memserve.retrieval", "memserve.ingest",
                      "memserve.llm", "memserve.runtime.bootstrap", "memserve.runtime.store",
                      "memserve.adapters.http_app"):
        assert forbidden not in src


def test_cli_exit_codes(base, tmp_path, monkeypatch, capsys):
    assert be.main(["--base", str(base), "--out", str(tmp_path / "e1"), "--no-launch"]) == 0
    monkeypatch.setattr(be, "verify_group", lambda g, e: ["伪造不符项"])
    assert be.main(["--base", str(base), "--out", str(tmp_path / "e2"), "--no-launch"]) == 1


# ---------- T7.1 行为面校验（AC-020-2 根因修复：配置面 ≠ 行为生效） ----------


def _probe(ran=True, valid=True, superseded=0, active=2, reason=""):
    return {"ran": ran, "valid": valid, "superseded": superseded, "active": active,
            "reason": reason, "extracted": 2, "failed": 0}


def test_verify_behavior_counterexamples():
    """判定逻辑全分支反例（防「校验恒绿」——本次事故的根因就是恒绿）。"""
    ok_b, ok_c = _probe(), _probe(superseded=1)
    assert be.verify_behavior(ok_b, ok_c) == []                      # 正常：B 无裁决、C 有裁决
    assert be.verify_behavior(_probe(ran=False), ok_c) == []         # 跳过：无结论不计不符
    assert be.verify_behavior(ok_b, _probe(ran=False)) == []
    assert any("B 探针" in m for m in
               be.verify_behavior(_probe(valid=False, reason="提取失败"), ok_c))
    assert any("C 阳性对照" in m for m in
               be.verify_behavior(ok_b, _probe(valid=False, reason="提取失败")))
    # 死开关症状：B 出现 superseded → 必须检出
    assert any("未生效" in m for m in be.verify_behavior(_probe(superseded=1), ok_c))
    # 阳性对照失败：C 未裁决 → 探针失去判别力，不得静默判 B 通过
    assert any("判别力" in m for m in be.verify_behavior(ok_b, _probe(superseded=0)))


class _FakeProbeClient:
    """sdk 公开面替身（add/task_status/list_memories），探针逻辑离线可测。"""

    def __init__(self, *, superseded=0, active=2, statuses=("extracted", "extracted")):
        self._statuses = list(statuses)
        self._sup, self._act = superseded, active
        self.added = []

    def add(self, messages, user_id, agent_id, *, namespace=None, idempotency_key=None):
        self.added.append((messages[0]["text"], user_id, namespace))
        return {"task_id": f"T{len(self.added)}", "status": "accepted"}

    def task_status(self, task_id):
        return {"status": self._statuses[int(task_id[1:]) - 1]}

    def list_memories(self, *, user_id=None, agent_id=None, state=None, **kw):
        total = self._sup if state == "superseded" else self._act
        return {"items": [], "pagination": {"page": 1, "page_size": 20, "total": total}}


def test_run_behavior_probe_counts_and_validity():
    fake = _FakeProbeClient()
    probe = be.run_behavior_probe(fake, namespace="default", user_id="probe-u")
    assert probe["valid"] is True and probe["superseded"] == 0 and probe["active"] == 2
    assert [t for t, _, _ in fake.added] == [be.PROBE_OLD_TEXT, be.PROBE_NEW_TEXT]
    assert all(u == "probe-u" and ns == "default" for _, u, ns in fake.added)
    # 反例 1：死开关症状（superseded=1）必须被如实计数，不被逻辑吞掉
    broken = be.run_behavior_probe(_FakeProbeClient(superseded=1, active=1),
                                   namespace="default", user_id="probe-u")
    assert broken["valid"] is True and broken["superseded"] == 1
    assert be.verify_behavior(broken, _probe(superseded=1))
    # 反例 2：提取失败 → 探针无效（不得空泛通过）
    failed = be.run_behavior_probe(_FakeProbeClient(statuses=("failed", "extracted"), active=1),
                                   namespace="default", user_id="probe-u")
    assert failed["valid"] is False and "failed=1" in failed["reason"]
    # 反例 3：超时 → 无效
    timeout = be.run_behavior_probe(_FakeProbeClient(statuses=("running", "running")),
                                    namespace="default", user_id="probe-u", timeout_s=0)
    assert timeout["valid"] is False and "未到终态" in timeout["reason"]


def test_behavior_probe_skipped_in_mock_launch(base, tmp_path):
    """mock 离线启动：行为探针显式跳过并留痕，配置面校验不受影响（原 AC-020-2 口径）。"""
    manifest = be.build_envs(base, tmp_path / "envs", launch=True)
    assert manifest["ac_020_2"]["pass"] is True
    for group in ("B", "C"):
        probe = manifest["groups"][group]["behavior_probe"]
        assert probe["ran"] is False and "mock" in probe["skipped_reason"]


def test_probe_env_toml_isolated_data_dir(base, tmp_path):
    """探针环境 data_dir 独立于评测库（T7.1 约束：不改 A/C 组评测数据），原 TOML 不被改动。"""
    out = tmp_path / "envs"
    paths = be.generate_envs(base, out)
    before = paths["B"].read_text(encoding="utf-8")
    probe_toml = be._probe_env_toml(paths["B"], out, "B")
    cfg = load_config(probe_toml)
    assert cfg.server.data_dir.endswith("probe_data_b")
    assert "data_b" != Path(cfg.server.data_dir).name
    assert paths["B"].read_text(encoding="utf-8") == before
    assert cfg.internal.conflict_enabled is False  # 组开关定义原样保留