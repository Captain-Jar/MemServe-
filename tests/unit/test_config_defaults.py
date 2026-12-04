"""33 项配置默认值逐项断言（T1.3）：与需求文档第 7 节（v1.6 冻结）完全一致。

每项一个独立测试函数、显式断言，不用循环糊——这是唯一能防「默认值写歪」的手段
（AC-016-2：33 项可配置覆盖；config 写歪 → 33 项可配置变成假的）。
另附：模板一致性、环境变量覆盖优先级、报错格式（项/期望/实际）、跨字段约束。
"""

import tomllib
from pathlib import Path

import pytest

from memserve.runtime.config import Config, ConfigError, load_config

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def cfg():
    return Config()


# ---------- 需求第 7 节 33 项逐项断言 ----------


def test_item_01_add_accept_timeout(cfg):
    # #1 add 受理响应时限 500ms（REQ-002）
    assert cfg.ingest.accept_timeout_ms == 500


def test_item_02_searchable_timeout(cfg):
    # #2 提取完成可检索时限 30s（REQ-002）
    assert cfg.ingest.searchable_timeout_seconds == 30


def test_item_03_messages_max(cfg):
    # #3 add messages 数量上限 100（REQ-002）
    assert cfg.ingest.messages_max == 100


def test_item_04_importance_threshold(cfg):
    # #4 重要性写入阈值 0.4（REQ-003）
    assert cfg.extract.importance_threshold == 0.4


def test_item_05_merge_threshold(cfg):
    # #5 相似合并阈值 0.85（REQ-004）
    assert cfg.router.merge_threshold == 0.85


def test_item_06_retry_backoff(cfg):
    # #6 重试退避基数 / 倍率 2s / 2（REQ-005）
    assert cfg.queue.retry_base_seconds == 2
    assert cfg.queue.retry_multiplier == 2


def test_item_07_retry_max(cfg):
    # #7 重试次数上限 5（REQ-005）
    assert cfg.queue.retry_max == 5


def test_item_08_failed_retention(cfg):
    # #8 failed 任务原始消息保留期 7 天（REQ-005）
    assert cfg.queue.failed_retention_days == 7


def test_item_09_project_half_life(cfg):
    # #9 project_context 半衰期 90 天（REQ-008）
    assert cfg.scoring.project_half_life_days == 90


def test_item_10_conclusion_half_life(cfg):
    # #10 conversation_conclusion 半衰期 14 天（REQ-008）
    assert cfg.scoring.conclusion_half_life_days == 14


def test_item_11_search_weights(cfg):
    # #11 检索权重 w1/w2/w3 = 0.5 / 0.3 / 0.2（REQ-008，AC-008-4 权重和=1）
    assert cfg.scoring.w1 == 0.5
    assert cfg.scoring.w2 == 0.3
    assert cfg.scoring.w3 == 0.2


def test_item_12_archive_threshold(cfg):
    # #12 低分归档阈值 0.15（REQ-009）
    assert cfg.cleanup.archive_threshold == 0.15


def test_item_13_archived_retention(cfg):
    # #13 archived 保留期 30 天（REQ-009）
    assert cfg.cleanup.archived_retention_days == 30


def test_item_14_deleted_retention(cfg):
    # #14 deleted 保留期 7 天（REQ-009）
    assert cfg.cleanup.deleted_retention_days == 7


def test_item_15_cleanup_interval(cfg):
    # #15 清理任务周期 24h（REQ-009）
    assert cfg.cleanup.interval_hours == 24


def test_item_16_capacity_max(cfg):
    # #16 单 namespace active 容量上限 10000 条（REQ-009）
    assert cfg.cleanup.capacity_max == 10000


def test_item_17_top_k(cfg):
    # #17 search 默认 top_k / 合法范围 10 / 1..50（REQ-010）
    assert cfg.search.top_k_default == 10
    assert cfg.search.top_k_min == 1
    assert cfg.search.top_k_max == 50


def test_item_18_core_token_budget(cfg):
    # #18 get_core token 预算 2000（REQ-011）
    assert cfg.search.core_token_budget == 2000


def test_item_19_core_importance_threshold(cfg):
    # #19 get_core 项目背景入选阈值 importance ≥ 0.7（REQ-011）
    assert cfg.search.core_importance_threshold == 0.7


def test_item_20_console_page_size(cfg):
    # #20 控制台分页 20 条/页（REQ-013）
    assert cfg.console.page_size == 20


def test_item_21_auto_tags_max(cfg):
    # #21 单条记忆自动标签数上限 5（REQ-015）
    assert cfg.extract.auto_tags_max == 5


def test_item_22_user_id_max_length(cfg):
    # #22 user_id 长度上限 128 字符（REQ-019）
    assert cfg.auth.user_id_max_length == 128


def test_item_23_scale_assumptions(cfg):
    # #23 规模假设 10000 条 / 5 QPS / P95 参考值 500ms（REQ-016 / AC-016-3，不作门禁）
    assert cfg.eval.scale_active == 10000
    assert cfg.eval.scale_qps == 5
    assert cfg.eval.search_p95_reference_ms == 500


def test_item_24_eval_cases(cfg):
    # #24 评测用例集规模 ≥50 条、每类场景 ≥10 条（REQ-020）
    assert cfg.eval.cases_min == 50
    assert cfg.eval.cases_per_scenario_min == 10


def test_item_25_judge_calibration(cfg):
    # #25 人工抽查比例 ≥10% / judge 一致率门槛 ≥80%（REQ-021）
    assert cfg.eval.manual_check_ratio_min == 0.10
    assert cfg.eval.judge_agreement_min == 0.80


def test_item_26_forget_accuracy(cfg):
    # #26 C 组遗忘场景准确率门槛 ≥90%（REQ-022）
    assert cfg.eval.forget_accuracy_min == 0.90


def test_item_27_content_hash_window(cfg):
    # #27 add 幂等去重窗口 24h（REQ-023）
    assert cfg.ingest.content_hash_window_hours == 24


def test_item_28_extracted_retention(cfg):
    # #28 extracted 任务原文保留期 90 天（REQ-024）
    assert cfg.queue.extracted_retention_days == 90


def test_item_29_lease(cfg):
    # #29 running 租约时长 5 分钟 = 300s（REQ-005 / 2.4）
    assert cfg.queue.lease_seconds == 300


def test_item_30_idempotency_retention(cfg):
    # #30 idempotency_key 保留期 7 天（REQ-023）
    assert cfg.ingest.idempotency_retention_days == 7


def test_item_31_candidate_top_n(cfg):
    # #31 合并/裁决候选集 top-N 20（REQ-004）
    assert cfg.router.candidate_top_n == 20


def test_item_32_conflict_threshold(cfg):
    # #32 矛盾检查阈值 0.6（REQ-004 / REQ-006）
    assert cfg.router.conflict_threshold == 0.6


def test_item_33_time_injection(cfg):
    # #33 时间源注入开关默认关闭（REQ-008 / REQ-009）
    assert cfg.test.time_injection is False


def test_ac016_2_all_33_items_configurable_override(tmp_path):
    """AC-016-2（00-需求文档.md:303，T4.2 补缺口）：33 项逐项经 TOML 覆盖并验证生效，
    可配置覆盖率 = 100%（每项断言加载值 == 覆盖值，非默认值）。"""
    toml_file = tmp_path / "override.toml"
    toml_file.write_text("""
[ingest]
accept_timeout_ms = 600            # #1
searchable_timeout_seconds = 40    # #2
messages_max = 50                  # #3
content_hash_window_hours = 12     # #27
idempotency_retention_days = 3     # #30
[extract]
importance_threshold = 0.5         # #4
auto_tags_max = 3                  # #21
[queue]
retry_base_seconds = 3             # #6
retry_multiplier = 3               # #6
retry_max = 4                      # #7
failed_retention_days = 5          # #8
extracted_retention_days = 60      # #28
lease_seconds = 200                # #29
[router]
merge_threshold = 0.9              # #5
candidate_top_n = 10               # #31
conflict_threshold = 0.5           # #32
[scoring]
project_half_life_days = 60        # #9
conclusion_half_life_days = 7      # #10
w1 = 0.6                           # #11（权重和仍 = 1）
w2 = 0.2
w3 = 0.2
[cleanup]
archive_threshold = 0.2            # #12
archived_retention_days = 20       # #13
deleted_retention_days = 5         # #14
interval_hours = 12                # #15
capacity_max = 5000                # #16
[search]
top_k_default = 5                  # #17（区间自洽 2 <= 5 <= 40）
top_k_min = 2
top_k_max = 40
core_token_budget = 1500           # #18
core_importance_threshold = 0.6    # #19
[console]
page_size = 10                     # #20
[auth]
user_id_max_length = 64            # #22
[eval]
scale_active = 5000                # #23
scale_qps = 3
search_p95_reference_ms = 400
cases_min = 60                     # #24
cases_per_scenario_min = 12
manual_check_ratio_min = 0.2       # #25
judge_agreement_min = 0.9
forget_accuracy_min = 0.95         # #26
[test]
time_injection = true              # #33
""", encoding="utf-8")
    c = load_config(toml_file)
    d = Config()  # 默认值对照：每项覆盖值必须 != 默认值（证明覆盖确实生效）
    assert c.ingest.accept_timeout_ms == 600 != d.ingest.accept_timeout_ms          # #1
    assert c.ingest.searchable_timeout_seconds == 40 != d.ingest.searchable_timeout_seconds  # #2
    assert c.ingest.messages_max == 50 != d.ingest.messages_max                     # #3
    assert c.extract.importance_threshold == 0.5 != d.extract.importance_threshold  # #4
    assert c.router.merge_threshold == 0.9 != d.router.merge_threshold              # #5
    assert (c.queue.retry_base_seconds, c.queue.retry_multiplier) == (3, 3)         # #6
    assert c.queue.retry_max == 4 != d.queue.retry_max                              # #7
    assert c.queue.failed_retention_days == 5 != d.queue.failed_retention_days      # #8
    assert c.scoring.project_half_life_days == 60 != d.scoring.project_half_life_days  # #9
    assert c.scoring.conclusion_half_life_days == 7 != d.scoring.conclusion_half_life_days  # #10
    assert (c.scoring.w1, c.scoring.w2, c.scoring.w3) == (0.6, 0.2, 0.2)            # #11
    assert c.cleanup.archive_threshold == 0.2 != d.cleanup.archive_threshold        # #12
    assert c.cleanup.archived_retention_days == 20 != d.cleanup.archived_retention_days  # #13
    assert c.cleanup.deleted_retention_days == 5 != d.cleanup.deleted_retention_days  # #14
    assert c.cleanup.interval_hours == 12 != d.cleanup.interval_hours               # #15
    assert c.cleanup.capacity_max == 5000 != d.cleanup.capacity_max                 # #16
    assert (c.search.top_k_default, c.search.top_k_min, c.search.top_k_max) == (5, 2, 40)  # #17
    assert c.search.core_token_budget == 1500 != d.search.core_token_budget         # #18
    assert c.search.core_importance_threshold == 0.6 != d.search.core_importance_threshold  # #19
    assert c.console.page_size == 10 != d.console.page_size                         # #20
    assert c.extract.auto_tags_max == 3 != d.extract.auto_tags_max                  # #21
    assert c.auth.user_id_max_length == 64 != d.auth.user_id_max_length             # #22
    assert (c.eval.scale_active, c.eval.scale_qps, c.eval.search_p95_reference_ms) == (5000, 3, 400)  # #23
    assert (c.eval.cases_min, c.eval.cases_per_scenario_min) == (60, 12)            # #24
    assert (c.eval.manual_check_ratio_min, c.eval.judge_agreement_min) == (0.2, 0.9)  # #25
    assert c.eval.forget_accuracy_min == 0.95 != d.eval.forget_accuracy_min         # #26
    assert c.ingest.content_hash_window_hours == 12 != d.ingest.content_hash_window_hours  # #27
    assert c.queue.extracted_retention_days == 60 != d.queue.extracted_retention_days  # #28
    assert c.queue.lease_seconds == 200 != d.queue.lease_seconds                    # #29
    assert c.ingest.idempotency_retention_days == 3 != d.ingest.idempotency_retention_days  # #30
    assert c.router.candidate_top_n == 10 != d.router.candidate_top_n               # #31
    assert c.router.conflict_threshold == 0.5 != d.router.conflict_threshold        # #32
    assert c.test.time_injection is True                                            # #33


# ---------- 模板一致性与校验行为 ----------


def test_example_toml_business_sections_match_defaults():
    """memserve.toml.example 的 33 项业务段与代码默认值逐段一致（防两处真相源漂移）。"""
    raw = tomllib.loads((REPO_ROOT / "memserve.toml.example").read_text(encoding="utf-8"))
    cfg = Config()
    assert raw["ingest"] == cfg.ingest.model_dump()
    assert raw["extract"] == cfg.extract.model_dump()
    assert raw["queue"] == cfg.queue.model_dump()
    assert raw["router"] == cfg.router.model_dump()
    assert raw["scoring"] == cfg.scoring.model_dump()
    assert raw["cleanup"] == cfg.cleanup.model_dump()
    assert raw["search"] == cfg.search.model_dump()
    assert raw["console"] == cfg.console.model_dump()
    assert raw["auth"] == cfg.auth.model_dump()
    assert raw["eval"] == cfg.eval.model_dump()
    assert raw["test"] == cfg.test.model_dump()
    assert raw["internal"] == cfg.internal.model_dump()


def test_internal_switches_separate_namespace(cfg):
    """内部开关独立命名空间，不计入 33 项业务段。"""
    assert cfg.internal.keyword_channel is True
    assert cfg.internal.mock is False
    assert cfg.internal.degrade is False
    assert cfg.internal.worker_concurrency == 2
    for section in (cfg.ingest, cfg.extract, cfg.queue, cfg.router, cfg.scoring,
                    cfg.cleanup, cfg.search, cfg.console, cfg.auth, cfg.eval, cfg.test):
        assert "keyword_channel" not in section.model_dump()
        assert "mock" not in section.model_dump()


def test_internal_eval_switches_default_true(cfg):
    """评测四开关默认全开（C 组完整 MemServe；00-需求文档.md:410-419、AC-020-2 :422）。

    T3.1 裁决 2026-12-04：入 [internal]，不计入 33 项（与 keyword_channel 同族）。
    """
    assert cfg.internal.importance_enabled is True
    assert cfg.internal.decay_enabled is True
    assert cfg.internal.conflict_enabled is True
    assert cfg.internal.forget_enabled is True


def test_internal_eval_switches_toml_override(tmp_path):
    """四开关可被 toml 覆盖为 false（B 组朴素记忆：四项全关，AC-020-2）。"""
    toml_file = tmp_path / "b_group.toml"
    toml_file.write_text(
        "[internal]\n"
        "importance_enabled = false\n"
        "decay_enabled = false\n"
        "conflict_enabled = false\n"
        "forget_enabled = false\n",
        encoding="utf-8",
    )
    cfg = load_config(toml_file)
    assert cfg.internal.importance_enabled is False
    assert cfg.internal.decay_enabled is False
    assert cfg.internal.conflict_enabled is False
    assert cfg.internal.forget_enabled is False
    # 未覆盖的内部开关不受影响
    assert cfg.internal.keyword_channel is True


def test_internal_eval_switches_env_priority_intact(tmp_path, monkeypatch):
    """新增四开关后，敏感项环境变量覆盖优先级仍生效（环境变量 > toml > 默认值）。"""
    toml_file = tmp_path / "mixed.toml"
    toml_file.write_text(
        '[llm]\napi_key = "toml-key"\n[internal]\ndecay_enabled = false\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("MEMSERVE_LLM_API_KEY", "env-key")
    cfg = load_config(toml_file)
    assert cfg.llm.api_key == "env-key"  # env 覆盖仍生效
    assert cfg.internal.decay_enabled is False  # toml 开关覆盖不受 env 机制影响
    assert cfg.internal.importance_enabled is True  # 未覆盖项取默认值


def test_env_override_priority(tmp_path, monkeypatch):
    """优先级：环境变量 > toml > 默认值（敏感项）。"""
    toml_file = tmp_path / "memserve.toml"
    toml_file.write_text('[llm]\napi_key = "toml-key"\n', encoding="utf-8")
    # 环境变量存在 → 覆盖 toml
    monkeypatch.setenv("MEMSERVE_LLM_API_KEY", "env-key")
    assert load_config(toml_file).llm.api_key == "env-key"
    # 环境变量为空 → 不生效，取 toml
    monkeypatch.setenv("MEMSERVE_LLM_API_KEY", "")
    assert load_config(toml_file).llm.api_key == "toml-key"
    # 无环境变量且 toml 未写 → 代码默认值
    monkeypatch.delenv("MEMSERVE_LLM_API_KEY")
    empty = tmp_path / "empty.toml"
    empty.write_text("", encoding="utf-8")
    assert load_config(empty).llm.api_key == ""


def test_admin_and_caller_key_env_override(tmp_path, monkeypatch):
    """MEMSERVE_ADMIN_KEY / MEMSERVE_CALLER_KEY：无对应条目时新建（caller 绑定首个声明 namespace）。"""
    empty = tmp_path / "empty.toml"
    empty.write_text("", encoding="utf-8")
    monkeypatch.setenv("MEMSERVE_ADMIN_KEY", "env-admin")
    monkeypatch.setenv("MEMSERVE_CALLER_KEY", "env-caller")
    cfg = load_config(empty)
    admins = [k for k in cfg.keys if k.role == "admin"]
    callers = [k for k in cfg.keys if k.role == "caller"]
    assert len(admins) == 1 and admins[0].key == "env-admin"
    assert len(callers) == 1 and callers[0].key == "env-caller"
    assert callers[0].namespace == "default"


def test_caller_key_env_single_override(tmp_path, monkeypatch):
    """恰有 1 个 caller 条目时环境变量覆盖（快速试跑场景，2026-12-04 裁决）。"""
    toml_file = tmp_path / "one.toml"
    toml_file.write_text(
        '[[keys]]\nkey = "toml-caller"\nrole = "caller"\nnamespace = "default"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("MEMSERVE_CALLER_KEY", "env-caller")
    cfg = load_config(toml_file)
    assert cfg.keys[0].key == "env-caller"
    assert cfg.keys[0].namespace == "default"


def test_caller_key_env_multi_fail_fast(tmp_path, monkeypatch):
    """多个 caller 条目 + 环境变量 → 拒绝启动，报错写明数量与指引（不静默覆盖第一个）。"""
    toml_file = tmp_path / "multi.toml"
    toml_file.write_text(
        '[[keys]]\nkey = "c1"\nrole = "caller"\nnamespace = "default"\n'
        '[[keys]]\nkey = "c2"\nrole = "caller"\nnamespace = "default"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("MEMSERVE_CALLER_KEY", "env-caller")
    with pytest.raises(ConfigError) as exc_info:
        load_config(toml_file)
    msg = str(exc_info.value)
    assert "声明了 2 个 caller Key" in msg
    assert "无法确定覆盖哪一个" in msg
    assert "多 Key 场景请仅使用 toml" in msg
    # 未设环境变量时多 Key 正常加载（多 Key 属生产场景，toml 更清晰）
    monkeypatch.delenv("MEMSERVE_CALLER_KEY")
    assert len(load_config(toml_file).keys) == 2


def test_error_message_names_item_expected_actual(tmp_path):
    """校验失败必须指出哪一项、期望什么、实际是什么。"""
    bad = tmp_path / "bad.toml"
    bad.write_text("[ingest]\nmessages_max = 0\n", encoding="utf-8")
    with pytest.raises(ConfigError) as exc_info:
        load_config(bad)
    msg = str(exc_info.value)
    assert "ingest.messages_max" in msg  # 哪一项
    assert "greater than or equal to 1" in msg  # 期望什么
    assert "实际值=0" in msg  # 实际是什么


def test_unknown_key_rejected(tmp_path):
    """未知配置键（笔误）加载期即报错，不静默忽略。"""
    bad = tmp_path / "bad.toml"
    bad.write_text("[ingest]\nmessage_max = 100\n", encoding="utf-8")
    with pytest.raises(ConfigError) as exc_info:
        load_config(bad)
    assert "ingest.message_max" in str(exc_info.value)


def test_weights_sum_must_be_one(tmp_path):
    """AC-008-4：权重和 ≠ 1 拒绝加载。"""
    bad = tmp_path / "bad.toml"
    bad.write_text("[scoring]\nw1 = 0.6\nw2 = 0.3\nw3 = 0.2\n", encoding="utf-8")
    with pytest.raises(ConfigError) as exc_info:
        load_config(bad)
    assert "权重和必须为 1" in str(exc_info.value)


def test_top_k_range_self_consistent(tmp_path):
    bad = tmp_path / "bad.toml"
    bad.write_text("[search]\ntop_k_default = 60\n", encoding="utf-8")
    with pytest.raises(ConfigError) as exc_info:
        load_config(bad)
    assert "top_k 区间必须自洽" in str(exc_info.value)


def test_caller_namespace_must_be_declared(tmp_path):
    """REQ-018：caller 绑定未声明 namespace 拒绝加载。"""
    bad = tmp_path / "bad.toml"
    bad.write_text(
        '[[keys]]\nkey = "k"\nrole = "caller"\nnamespace = "ghost"\n', encoding="utf-8"
    )
    with pytest.raises(ConfigError) as exc_info:
        load_config(bad)
    assert "未声明的 namespace" in str(exc_info.value)


def test_empty_key_rejected(tmp_path):
    """模板占位空 Key 在加载期报错（提示部署者填写），不静默通过。"""
    bad = tmp_path / "bad.toml"
    bad.write_text('[[keys]]\nkey = ""\nrole = "admin"\n', encoding="utf-8")
    with pytest.raises(ConfigError) as exc_info:
        load_config(bad)
    assert "keys.0.key" in str(exc_info.value)


def test_missing_file_clear_error(tmp_path):
    with pytest.raises(ConfigError) as exc_info:
        load_config(tmp_path / "nope.toml")
    assert "配置文件不存在" in str(exc_info.value)
