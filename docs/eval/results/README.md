# 实验数据（瘦化副本）

本目录收录 T5.2~T5.6 评测的**结果文件**，共 294 KB。

原始 `data/` 目录（79 MB）是运行时产物，未入库 —— 其中绝大部分是数据库文件和进程日志，
只有这里的结果文件具有长期保留价值。

## 文件说明

### T5.2 · A/B/C 三组环境

| 文件 | 内容 |
|---|---|
| `t52-envs-manifest.json` | 三组环境的实际生效配置（A 无记忆 / B 四开关全关 / C 全开）与不符项校验结果 |
| `t52-envs-rerun-manifest.json` | 同一份清单的重跑快照（验证 qwen4-max 配额耗尽后重建环境一致） |

`keyword_channel` 字段说明 B 组是否启用关键词通道（Q2 决议：B 组关闭）。

### T5.3 · 三组对照评测（165 格）

| 文件 | 内容 |
|---|---|
| `t53-final-results.jsonl` | **终版逐格结果**：55 用例 × 3 组 = 165 格，含回答文本、judge 判定、rubric 版本、setup 标记 |
| `t53-final-summary.json` | 汇总：三组准确率、undecidable 比例、缺失格数 |
| `t53-dryrun.jsonl` / `-summary.json` | 3 条试跑，用于验证链路 |
| `t53-observation-results.jsonl` / `-summary.json` | 10 条分层观察批（抓出 judge 规则误用与 FG setup 静默失败两个问题） |
| `t53-fg6-overlay.jsonl` / `-summary.json` | FG 6 条 setup 修复后的重跑结果（覆盖旧记录） |
| `t53-calibrated-rerun.jsonl` / `-summary.json` | rubric v2 校准后的重判结果（仅 1 格翻转） |

**注意**：终版数据是上述文件按「最新覆盖旧」合并后的结果，合并逻辑见
`memserve/eval/report.py`。单独使用某个 jsonl 不等于最终数字。

### T5.4 · 质量门禁（AC-027 三项）

| 文件 | 内容 |
|---|---|
| `t54-gate-final.json` | **最终值**：提示词修复后的三门禁结果（提取 19/20、裁决 8/10、召回 C 19/20 与 B 20/20） |
| `t54-gate-before.json` | 修复前对比批次（提取 12/20、裁决 0/10） |
| `t54-gate-ct-diagnostic.json` | CT 矛盾对的诊断批次（定位原因 A/B/提取缺失三类失败） |
| `t54-gate-dryrun.json` | 1 对话 + 1 矛盾的链路试跑 |
| `t54-gate-fix-dryrun.json` | 修复后的 dry-run |

**注意**：`t54-gate-final.json` 不含召回门禁（该批次只跑了提取与裁决），
报告中召回数据取自 `t54-gate-before.json`。这一回退逻辑在 `report.py` 里有注释。

### T5.5 / T5.6

报告与压测结果不在本目录：

- 报告：`docs/eval/report.json`、`docs/eval/report.md`
- 压测：`scripts/verify/results/T5.6.json`、`T5.6-ac002-2-recheck.json`
- AC 总账：`docs/06-verify/T5.6-AC总账.md`

## 为什么不用原始 data/

原始目录 79 MB，构成：

```
memserve.db                52.43 MB   本地开发库（含 10000 条压测注入数据）
data/eval-*/envs/*.db      ~20 MB     B/C 组的独立评测库
data/eval-*/*.log          ~6 MB      进程日志（每批几百 KB 到 1 MB）
```

这三类都能重建：本地库可用 `memserve serve` 重新初始化，评测库由 `build_envs.py` 生成，
日志只是运行记录。**只有结果文件不可重建**，所以只保留它们。

## 复现方式

```bash
# 重新生成报告（读 docs/eval/ 下的报告 + 本目录的结果，不跑评测）
python -m memserve.eval.report
```

若要从头重跑评测（需要真实 LLM 与 embedding API，成本约 ¥2）：

```bash
python -m memserve.eval.build_envs      # 建 A/B/C 三组环境
python -m memserve.eval.run_eval        # 跑 165 格
python -m memserve.eval.report          # 生成报告
```
