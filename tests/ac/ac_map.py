"""AC → pytest nodeid 显式追溯映射（T4.2）。

口径（代码地图 §0 记录核对结果）：
- 总 AC = 102（00-需求文档.md 全文解析）；
- 归 MS5 = 10：M18 主责 9 条（020-1/2、021-1/2、022-1/2、027-1/2/3，
  05-plan/01-任务拆解与里程碑.md T5.1~T5.5）+ AC-016-3（T5.6 压测）；
- 本任务应覆盖 = 92（05-plan:28「除 M18 主责 9 条与 AC-016-3 外的 92 条 AC 全部通过」）。

规则（任务 §一）：右侧必须是真实存在的 nodeid（元测试比对 --collect-only）；
多对多允许；参数化测试映射到基础 nodeid（元测试允许 [param] 后缀）；禁止占位。
"""

# 归 MS5 的 10 条（出处：05-plan/01-任务拆解与里程碑.md:28-29,114-119）
MS5_EXCLUDED = {
    "AC-020-1", "AC-020-2",   # T5.1/T5.2 用例集与三组环境
    "AC-021-1", "AC-021-2",   # T5.1/T5.3 judge 执行与校准
    "AC-022-1", "AC-022-2",   # T5.5 双差值报告
    "AC-027-1", "AC-027-2", "AC-027-3",  # T5.4 真实链路质量门禁
    "AC-016-3",               # T5.6 压测门禁
}

AC_MAP = {
    # ---------- REQ-001 三端对等（T3.6/T3.7） ----------
    "AC-001-1": [
        "tests/integration/test_three_way_parity.py::test_matrix_add_three_ends",
        "tests/integration/test_three_way_parity.py::test_matrix_search_three_ends_field_sets_equal",
        "tests/integration/test_three_way_parity.py::test_matrix_get_core_three_ends",
        "tests/integration/test_three_way_parity.py::test_matrix_delete_three_ends",
    ],
    "AC-001-2": ["tests/integration/test_mcp_dual.py::test_ac001_2_tools_list_exactly_five_no_governance"],
    "AC-001-3": [
        "tests/integration/test_mcp_dual.py::test_ac001_3_add_parity_mcp_vs_http",
        "tests/integration/test_three_way_parity.py::test_matrix_add_three_ends",
    ],
    "AC-001-6": [
        "tests/integration/test_mcp_dual.py::test_ac001_6_fragment_zero_hit_404",
        "tests/integration/test_mcp_dual.py::test_ac001_6_fragment_one_hit_deleted",
        "tests/integration/test_mcp_dual.py::test_ac001_6_fragment_multi_hit_candidates_no_delete",
        "tests/integration/test_mcp_dual.py::test_ac001_6_both_params_rejected",
        "tests/unit/test_lifecycle.py::test_forget_fragment_zero_404",
        "tests/unit/test_lifecycle.py::test_forget_fragment_one_deletes",
        "tests/unit/test_lifecycle.py::test_forget_fragment_many_candidates_not_error",
    ],
    "AC-001-7": ["tests/integration/test_mcp_dual.py::test_ac001_7_stdio_tools_and_calls"],
    "AC-001-8": [
        "tests/integration/test_three_way_parity.py::test_matrix_search_three_ends_field_sets_equal",
        "tests/integration/test_mcp_dual.py::test_ac001_8_search_six_fields",
        "tests/integration/test_http_endpoints.py::test_search_happy_six_fields",
    ],
    # ---------- REQ-002 受理（T2.3/T2.9） ----------
    "AC-002-1": [
        "tests/unit/test_intake.py::test_accept_latency_and_zero_model_calls",
        "tests/unit/test_http.py::test_add_latency_and_zero_model_calls",
    ],
    "AC-002-2": ["tests/integration/test_write_chain.py::test_ac002_2_full_chain_segmented"],
    "AC-002-3": [
        "tests/unit/test_intake.py::test_messages_count_boundaries",
        "tests/unit/test_intake.py::test_messages_validation_points_to_index",
    ],
    "AC-002-4": [
        "tests/integration/test_write_chain.py::test_ac002_4_readable_during_retry",
        "tests/unit/test_queue.py::test_status_queryable_through_lifecycle",
    ],
    # ---------- REQ-003 提取契约（T2.6） ----------
    "AC-003-1": [
        "tests/unit/test_extract_worker.py::test_ac003_1_five_candidates_one_valid",
        "tests/unit/test_extract_worker.py::test_worker_five_candidates_one_memory",
    ],
    "AC-003-2": [
        "tests/unit/test_extract_worker.py::test_ac003_2_threshold_boundary",
        "tests/unit/test_extract_worker.py::test_threshold_configurable",
    ],
    "AC-003-3": [
        "tests/unit/test_extract_worker.py::test_ac003_3_valid_types",
        "tests/unit/test_extract_worker.py::test_ac003_3_invalid_type_rejected",
    ],
    "AC-003-4": [
        "tests/unit/test_extract_worker.py::test_ac003_4_source_ref_from_quote",
        "tests/integration/test_http_endpoints.py::test_source_happy_expired_caller_403",
        "tests/integration/test_read_isolation.py::test_seam_source_three_branches",
    ],
    # ---------- REQ-004 合并（T2.7） ----------
    "AC-004-1": [
        "tests/unit/test_router.py::test_merge_at_threshold_boundary",
        "tests/unit/test_router.py::test_merge_threshold_configurable",
    ],
    "AC-004-2": ["tests/unit/test_router.py::test_merge_at_threshold_boundary"],
    "AC-004-3": [
        "tests/unit/test_router.py::test_merge_at_threshold_boundary",
        "tests/unit/test_router.py::test_merge_revectorizes_and_fts",
    ],
    "AC-004-4": [
        "tests/unit/test_router.py::test_adjudicate_high_similarity_conflict",
        "tests/integration/test_write_chain.py::test_ac004_4_conflict_routes_adjudication",
        "tests/integration/test_write_chain.py::test_ac004_4_counterexample_no_conflict_merges",
    ],
    # ---------- REQ-005 队列与重试（T2.4/T2.9） ----------
    "AC-005-1": [
        "tests/unit/test_queue.py::test_startup_recovery_unconditional",
        "tests/unit/test_bootstrap.py::test_startup_recovery_before_listening",
    ],
    "AC-005-2": [
        "tests/unit/test_queue.py::test_backoff_full_sequence",
        "tests/integration/test_write_chain.py::test_ac005_2_backoff_sequence_via_read_face",
    ],
    "AC-005-3": ["tests/unit/test_queue.py::test_non_retryable_immediate_failed"],
    "AC-005-4": [
        "tests/integration/test_write_chain.py::test_ac005_4_requeue_to_worker",
        "tests/integration/test_http_endpoints.py::test_rerun_happy_non_failed_409_caller_403_bad_ulid_400",
    ],
    "AC-005-5": [
        "tests/unit/test_cleanup.py::test_ac024_2_failed_6d_intact_8d_cleaned",
        "tests/unit/test_queue.py::test_requeue_purged_409_actionable_message",
    ],
    "AC-005-6": [
        "tests/unit/test_queue.py::test_lease_exact_and_expiry_recovery",
        "tests/unit/test_queue.py::test_lease_renewal_extends",
        "tests/unit/test_queue.py::test_two_recovery_paths_distinct",
    ],
    # ---------- REQ-006 冲突裁决（T2.7/T3.8） ----------
    "AC-006-1": [
        "tests/unit/test_router.py::test_adjudicate_high_similarity_conflict",
        "tests/integration/test_write_chain.py::test_ac004_4_conflict_routes_adjudication",
    ],
    "AC-006-2": [
        "tests/unit/test_router.py::test_conflict_record_four_elements",
        "tests/integration/test_http_endpoints.py::test_conflicts_happy_four_elements_caller_403",
        "tests/integration/test_read_isolation.py::test_seam_conflict_chain_http_matches_db",
    ],
    "AC-006-3": [
        "tests/unit/test_router.py::test_superseded_invisible_data_plane",
        "tests/unit/test_search.py::test_ac010_2_counterexample_non_active_never_leaks",
        "tests/integration/test_read_isolation.py::test_seam_state_visibility_default_and_admin",
    ],
    "AC-006-4": ["tests/unit/test_router.py::test_cross_user_no_adjudication"],
    "AC-006-5": [
        "tests/unit/test_router.py::test_adjudicate_mid_band_conflict",
        "tests/integration/test_write_chain.py::test_ac006_5_mid_band_conflict_adjudicated",
        "tests/integration/test_write_chain.py::test_ac006_5_counterexample_mid_band_no_conflict_creates",
    ],
    # ---------- REQ-007 状态机（T2.5） ----------
    "AC-007-1": ["tests/unit/test_lifecycle.py::test_state_enum_closure"],
    "AC-007-2": [
        "tests/unit/test_lifecycle.py::test_matrix_12_combinations",
        "tests/unit/test_lifecycle.py::test_purge_cascade_boundary",
    ],
    "AC-007-3": [
        "tests/unit/test_lifecycle.py::test_restore_zero_rebuild_and_searchable",
        "tests/integration/test_http_endpoints.py::test_restore_happy_deleted_409_caller_403",
    ],
    "AC-007-4": ["tests/unit/test_lifecycle.py::test_deleted_restore_409_keeps_state"],
    # ---------- REQ-008 打分与衰减（T3.1） ----------
    "AC-008-1": [
        "tests/unit/test_scoring.py::test_ac008_1_identity_freshness_90d_diff_zero",
        "tests/unit/test_scoring.py::test_ac008_1_counterexample_other_types_do_decay",
    ],
    "AC-008-2": [
        "tests/unit/test_scoring.py::test_ac008_2_project_90d_is_half",
        "tests/unit/test_scoring.py::test_ac008_2_boundaries_0_1x_2x_half_life",
        "tests/unit/test_scoring.py::test_ac008_2_counterexample_not_linear_decay",
    ],
    "AC-008-3": [
        "tests/unit/test_scoring.py::test_ac008_3_conclusion_14d_is_half",
        "tests/unit/test_scoring.py::test_ac008_3_boundaries_0_1x_2x_half_life",
        "tests/unit/test_scoring.py::test_ac008_3_counterexample_types_differentiated",
    ],
    "AC-008-4": [
        "tests/unit/test_scoring.py::test_ac008_4_ten_sample_ranking_matches_formula",
        "tests/unit/test_scoring.py::test_ac008_4_weights_sum_not_one_rejected",
        "tests/unit/test_scoring.py::test_ac008_4_counterexample_raw_cos_order_differs",
    ],
    "AC-008-5": [
        "tests/unit/test_scoring.py::test_ac008_5_fake_clock_advance_90d_no_real_wait",
        "tests/unit/test_scoring.py::test_ac008_5_counterexample_without_advance_stays_fresh",
    ],
    # ---------- REQ-009 遗忘与容量（T3.5） ----------
    "AC-009-1": [
        "tests/unit/test_cleanup.py::test_ac009_1_low_score_archived_in_one_cycle",
        "tests/unit/test_cleanup.py::test_ac009_1_boundary_015_not_archived",
    ],
    "AC-009-2": [
        "tests/unit/test_cleanup.py::test_ac009_2_archived_day29_zero_day31_purged",
        "tests/unit/test_cleanup.py::test_archived_day30_exact_purged",
    ],
    "AC-009-3": [
        "tests/unit/test_cleanup.py::test_ac009_3_deleted_day6_zero_day8_purged",
        "tests/unit/test_cleanup.py::test_ac009_3_deleted_invisible_to_search_immediately",
        "tests/integration/test_read_isolation.py::test_seam_soft_delete_invisible_immediately",
    ],
    "AC-009-4": [
        "tests/unit/test_cleanup.py::test_cleanup_loop_interval_from_config",
        "tests/unit/test_cleanup.py::test_cleanup_loop_periodic_execution",
        "tests/unit/test_cleanup.py::test_cleanup_loop_start_stop_idempotent",
    ],
    "AC-009-5": ["tests/unit/test_cleanup.py::test_ac009_5_identity_exempt_90d"],
    "AC-009-6": [
        "tests/unit/test_cleanup.py::test_ac009_6_capacity_10001_evicts_exactly_lowest",
        "tests/unit/test_cleanup.py::test_capacity_eviction_order_ascending",
        "tests/unit/test_cleanup.py::test_capacity_per_namespace",
        "tests/unit/test_cleanup.py::test_capacity_identity_not_exempt_small",
    ],
    # ---------- REQ-010 混合检索（T3.3） ----------
    "AC-010-1": [
        "tests/unit/test_search.py::test_ac010_1_default_top_k_10",
        "tests/unit/test_search.py::test_ac010_1_boundaries_1_50_valid",
        "tests/unit/test_search.py::test_ac010_1_counterexample_invalid_top_k_400",
        "tests/unit/test_search.py::test_ac010_1_descending_order",
        "tests/unit/test_search.py::test_ac010_1_tie_order_deterministic_by_memory_id",
    ],
    "AC-010-2": [
        "tests/unit/test_search.py::test_ac010_2_exactly_six_fields",
        "tests/unit/test_search.py::test_ac010_2_counterexample_non_active_never_leaks",
    ],
    "AC-010-3": [
        "tests/unit/test_search.py::test_ac010_3_keyword_hit_far_semantics_enters_results",
        "tests/unit/test_search.py::test_ac010_3_no_artificial_boost_truncation",
    ],
    "AC-010-4": [
        "tests/unit/test_search.py::test_ac010_4_type_filter",
        "tests/unit/test_search.py::test_ac010_4_tag_filter_json_each",
        "tests/unit/test_search.py::test_ac010_4_type_tag_combined",
        "tests/unit/test_search.py::test_ac010_4_counterexample_user_isolation",
        "tests/unit/test_search.py::test_ac010_4_counterexample_namespace_isolation",
        "tests/unit/test_search.py::test_ac010_4_counterexample_agent_isolation",
    ],
    "AC-010-5": [
        "tests/unit/test_search.py::test_ac010_5_admin_explicit_state_filter",
        "tests/unit/test_search.py::test_ac010_5_counterexample_caller_explicit_state_403",
        "tests/integration/test_http_endpoints.py::test_search_caller_explicit_state_403",
    ],
    # ---------- REQ-011 核心包（T3.3） ----------
    "AC-011-1": [
        "tests/unit/test_search.py::test_ac011_1_budget_prefix_truncation",
        "tests/unit/test_search.py::test_ac011_1_counterexample_no_skip_and_continue",
        "tests/unit/test_search.py::test_ac011_1_project_threshold_default_and_configurable",
    ],
    "AC-011-2": ["tests/unit/test_search.py::test_ac011_2_counterexample_no_conclusion_no_non_active"],
    "AC-011-3": ["tests/unit/test_search.py::test_ac011_3_empty_store_empty_pack"],
    # ---------- REQ-012 降级（T3.2/T3.3） ----------
    "AC-012-1": [
        "tests/unit/test_search.py::test_ac012_1_embed_fault_degraded_with_results",
        "tests/unit/test_search.py::test_ac012_1_degraded_semantic_invariance",
        "tests/unit/test_search.py::test_ac012_1_degraded_score_matches_formula",
    ],
    "AC-012-2": ["tests/unit/test_search.py::test_ac012_2_degrade_switch_no_embed_attempt"],
    "AC-012-3": ["tests/unit/test_search.py::test_ac012_3_not_sticky_three_states"],
    # ---------- REQ-013 控制台（T3.4/T4.1） ----------
    "AC-013-1": [
        "tests/unit/test_console_static.py::test_migration_seven_pages_and_assets",
        "tests/unit/test_console_static.py::test_static_serving_pages",
        "tests/integration/test_http_endpoints.py::test_openapi_20_operations_all_implemented",
        # 7/7 功能可操作性：容器真链实测证据 docs/06-verify/T4.1-控制台容器实测.md
    ],
    "AC-013-2": [
        "tests/unit/test_governance.py::test_ac013_2_filter_namespace",
        "tests/unit/test_governance.py::test_ac013_2_filter_user",
        "tests/unit/test_governance.py::test_ac013_2_filter_agent",
        "tests/unit/test_governance.py::test_ac013_2_filter_type",
        "tests/unit/test_governance.py::test_ac013_2_filter_tag_json_each",
        "tests/unit/test_governance.py::test_ac013_2_filter_state",
        "tests/unit/test_governance.py::test_ac013_2_combined_ns_type_tag",
        "tests/unit/test_governance.py::test_ac013_2_pagination_default_20_and_total",
        "tests/unit/test_governance.py::test_ac013_2_counterexample_pagination_bounds_400",
    ],
    "AC-013-3": [
        "tests/unit/test_governance.py::test_ac013_3_denominator_excludes_expired",
        "tests/unit/test_governance.py::test_source_branch1_resolvable_returns_messages",
        "tests/unit/test_governance.py::test_source_branch2_expired_marker_no_content",
        "tests/integration/test_read_isolation.py::test_seam_source_three_branches",
    ],
    "AC-013-4": [
        "tests/unit/test_auth.py::test_console_auth_three_branches",
        "tests/integration/test_http_endpoints.py::test_whoami_happy_and_caller_403",
    ],
    "AC-013-5": [
        "tests/unit/test_governance.py::test_ac013_5_four_elements_and_timeline",
        "tests/unit/test_governance.py::test_conflict_chain_bidirectional",
        "tests/integration/test_read_isolation.py::test_seam_conflict_chain_http_matches_db",
    ],
    # ---------- REQ-014 用户维度（T3.4/T3.7） ----------
    "AC-014-1": [
        "tests/unit/test_governance.py::test_ac014_1_four_operations_via_caller",
        "tests/integration/test_http_endpoints.py::test_user_list_happy",
        "tests/integration/test_http_endpoints.py::test_user_get_happy",
        "tests/integration/test_http_endpoints.py::test_user_edit_happy_state_unchanged",
        "tests/integration/test_http_endpoints.py::test_user_delete_happy_and_repeat_409",
    ],
    "AC-014-2": [
        "tests/unit/test_governance.py::test_ac014_2_edit_state_unchanged",
        "tests/unit/test_governance.py::test_ac014_2_counterexample_whitelist_400_passthrough",
        "tests/unit/test_lifecycle.py::test_edit_whitelist_fields",
        "tests/unit/test_lifecycle.py::test_edit_rejects_state_and_unknown",
    ],
    "AC-014-3": [
        "tests/unit/test_governance.py::test_ac014_3_caller_cross_user_list_zero",
        "tests/unit/test_governance.py::test_ac014_3_counterexample_cross_user_edit_delete_404",
        "tests/unit/test_auth.py::test_context_consumed_cross_user_isolation",
        "tests/integration/test_read_isolation.py::test_matrix_user_get_cross_user",
    ],
    # ---------- REQ-015 标签（T2.5/T2.6/T4.2 补） ----------
    "AC-015-1": [
        "tests/unit/test_extract_worker.py::test_ac015_1_tags_truncation",
        "tests/unit/test_extract_worker.py::test_tags_dedup_and_validation",
    ],
    "AC-015-2": [
        "tests/unit/test_lifecycle.py::test_tags_add_remove_set",
        "tests/integration/test_http_endpoints.py::test_ac015_2_tag_edit_hit_within_one_request",  # T4.2 补
    ],
    # ---------- REQ-016 部署与配置（T1.7/T4.2 补） ----------
    "AC-016-1": [
        "tests/unit/test_bootstrap.py::test_startup_recovery_before_listening",
        "tests/unit/test_bootstrap.py::test_readyz_200_after_lifespan",
        # 单命令零额外进程：容器形态证据 docs/06-verify/T1.7-bootstrap启动验收.md / T2.8 / T4.1
    ],
    "AC-016-2": [
        "tests/unit/test_config_defaults.py::test_ac016_2_all_33_items_configurable_override",  # T4.2 补
        "tests/unit/test_config_defaults.py::test_example_toml_business_sections_match_defaults",
    ],
    "AC-016-4": [
        "tests/unit/test_auth.py::test_context_consumed_cross_namespace_isolation",
        "tests/unit/test_store_repositories.py::test_cross_namespace_invisible",
        "tests/integration/test_read_isolation.py::test_matrix_search_cross_ns",
        "tests/integration/test_read_isolation.py::test_matrix_get_core_cross_ns",
        "tests/integration/test_read_isolation.py::test_matrix_user_list_cross_ns",
    ],
    # ---------- REQ-017 两级权限（T2.2） ----------
    "AC-017-1": [
        "tests/unit/test_auth.py::test_caller_admin_only_403",
        "tests/unit/test_auth.py::test_admin_admin_only_passes",
    ],
    "AC-017-2": [
        "tests/unit/test_auth.py::test_missing_key_401",
        "tests/unit/test_auth.py::test_empty_key_401",
        "tests/unit/test_auth.py::test_forged_key_401",
        "tests/unit/test_auth.py::test_disabled_key_401_indistinguishable",
        "tests/unit/test_auth.py::test_malformed_authorization_401",
    ],
    # ---------- REQ-018 namespace（T2.2） ----------
    "AC-018-1": [
        "tests/unit/test_auth.py::test_namespace_mismatch_403_zero_side_effects",
        "tests/unit/test_http.py::test_namespace_mismatch_403_zero_side_effects",
    ],
    "AC-018-2": [
        "tests/unit/test_auth.py::test_caller_omitted_namespace_falls_back",
        "tests/unit/test_http.py::test_caller_omitted_namespace_falls_back",
    ],
    "AC-018-3": [
        "tests/unit/test_auth.py::test_admin_cross_declared_namespaces",
        "tests/unit/test_auth.py::test_admin_undeclared_namespace_400",
    ],
    # ---------- REQ-019 信任边界（T2.2/T3.8/T4.2 补） ----------
    "AC-019-1": [
        "tests/unit/test_auth.py::test_user_id_valid_accepted",
        "tests/unit/test_auth.py::test_user_id_129_chars_400",
        "tests/unit/test_auth.py::test_user_id_empty_or_missing_400",
    ],
    "AC-019-2": [
        "tests/integration/test_read_isolation.py::test_matrix_search_cross_user",
        "tests/integration/test_read_isolation.py::test_matrix_get_core_cross_user",
        "tests/integration/test_read_isolation.py::test_matrix_user_list_cross_user",
        "tests/integration/test_read_isolation.py::test_matrix_mcp_search_isolation",
        "tests/unit/test_store_repositories.py::test_cross_user_invisible",
    ],
    "AC-019-3": [
        "tests/unit/test_doc_path_refs.py::test_ac019_3_security_model_declarations",  # T4.2 补（文档审查类）
    ],
    # ---------- REQ-023 幂等与去重（T2.3） ----------
    "AC-023-1": [
        "tests/unit/test_intake.py::test_idempotent_resubmit_same_task",
        "tests/unit/test_http.py::test_idempotent_replay_same_task",
    ],
    "AC-023-2": [
        "tests/unit/test_intake.py::test_content_hash_dedup_different_keys",
        "tests/unit/test_intake.py::test_content_hash_dedup_no_keys",
        "tests/unit/test_intake.py::test_failed_task_hash_hit_intercepted",
    ],
    "AC-023-3": [
        "tests/unit/test_intake.py::test_window_expiry_allows_new_task",
        "tests/unit/test_intake.py::test_window_boundary_inclusive",
    ],
    "AC-023-4": [
        "tests/unit/test_intake.py::test_key_retention_6d_hit_8d_new",
        "tests/unit/test_intake.py::test_restart_persistence",
    ],
    # ---------- REQ-024 原文生命周期（T3.5/T3.4） ----------
    "AC-024-1": [
        "tests/unit/test_cleanup.py::test_ac024_1_extracted_89d_intact_91d_cleaned",
        "tests/unit/test_cleanup.py::test_retention_configurable",
    ],
    "AC-024-2": ["tests/unit/test_cleanup.py::test_ac024_2_failed_6d_intact_8d_cleaned"],
    "AC-024-3": [
        "tests/unit/test_cleanup.py::test_ac024_3_source_ref_reference_preserved",
        "tests/integration/test_read_isolation.py::test_seam_expired_mark_after_cleanup",
    ],
    "AC-024-4": [
        "tests/unit/test_governance.py::test_source_branch2_expired_marker_no_content",
        "tests/integration/test_http_endpoints.py::test_source_happy_expired_caller_403",
        "tests/integration/test_read_isolation.py::test_seam_source_three_branches",
    ],
    "AC-024-5": [
        "tests/unit/test_queue.py::test_retain_until_recomputed_after_rerun",
        "tests/unit/test_cleanup.py::test_ac024_5_rerun_recalculates_90d",
    ],
    "AC-024-6": [
        "tests/unit/test_cleanup.py::test_ac024_6_task_record_remains_resolvable",
        "tests/unit/test_governance.py::test_source_branch3_messages_purged_task_resolves",
    ],
    # ---------- REQ-025 并发（T2.6/T2.7/T2.9） ----------
    "AC-025-1": [
        "tests/unit/test_router.py::test_concurrent_merges_no_lost_update",
        "tests/integration/test_write_chain.py::test_ac025_1_concurrent_merges",
        "tests/unit/test_extract_worker.py::test_concurrent_workers_distinct_tasks",
    ],
    "AC-025-2": [
        "tests/unit/test_router.py::test_concurrent_adjudication_serial_equivalence",
        "tests/integration/test_write_chain.py::test_ac025_2_serial_equivalence",
    ],
    "AC-025-3": [
        "tests/unit/test_router.py::test_ten_concurrent_no_deadlock",
        "tests/integration/test_write_chain.py::test_ac025_3_ten_concurrent_all_terminal",
    ],
    # ---------- REQ-026 任务查询（T2.8/T3.4/T3.6） ----------
    "AC-026-1": [
        "tests/unit/test_http.py::test_task_status_seven_fields_contract",
        "tests/unit/test_governance.py::test_ac026_1_exactly_seven_fields",
        "tests/integration/test_mcp_dual.py::test_task_status_seven_fields_via_mcp",
    ],
    "AC-026-2": [
        "tests/unit/test_governance.py::test_ac026_2_counterexample_nonexistent_404",
        "tests/unit/test_http.py::test_task_status_404_and_400",
    ],
    "AC-026-3": [
        "tests/unit/test_governance.py::test_ac026_3_counterexample_caller_cross_ns_404",
        "tests/unit/test_http.py::test_task_status_cross_namespace_404_admin_ok",
        "tests/integration/test_read_isolation.py::test_matrix_task_status_cross_ns",
    ],
}