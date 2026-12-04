# G10 · 评测报告机器可读格式（定稿）

> 缺口 G10 原文：「评测报告机器可读格式（差值/归因字段）未定义」。
> 本文档是 T5.5 的定稿产物，定义 `docs/eval/report.json` 的字段结构。
> 生成器：`memserve/eval/report.py`；可执行的结构定义是该模块里的 `REPORT_SCHEMA`，
> 校验函数是 `validate_report()`。本文档与 `REPORT_SCHEMA` 的一致性由
> `tests/unit/test_eval_report.py::test_schema_doc_lists_every_field_and_observations_exist` 保证。

## 1. 约定

- 文件为 UTF-8 JSON，顶层是对象，固定 8 个键（见 §2），不多不少。
- **键集严格匹配**：文档列出的字段必须全部存在；未定义的键视为不合法。
  可缺省的信息一律用显式的 `null` 或空数组表达，不用「省略字段」表达。
- 比率一律为 0~1 的小数，保留 4 位；差值保留 4 位并带符号。计数为整数。
- 判定结果一律是布尔值（`true` / `false`），不用自然语言或 `"yes"` 之类的字符串。
- 路径记法：`$.a.b` 表示字段路径；`[]` 表示数组的每一项；`{}` 表示键不固定的映射表。
- 类型记法：`string` / `integer` / `number` / `boolean` / `null` / `object` / `array`；
  `A | null` 表示可以取 A 或 `null`。

## 2. 顶层结构

| 字段 | 类型 | 一句话职责 |
|---|---|---|
| `$.meta` | object | 生成时间、数据来源与版本、三组标识、用例数与格数、合并记录 |
| `$.accuracy` | object | 三组准确率（分子 / 分母 / 比率）与各组失分格 |
| `$.deltas` | object | 两个差值 B−A 与 C−B |
| `$.gates` | object | AC-022-1 与 AC-022-2 的逐项机器判定 |
| `$.attribution` | `null | object` | C−B ≤ 0 时的归因（含对照测量数据）；C−B > 0 时**必须为 `null`** |
| `$.observations` | array | 观察记录，引用 `docs/eval/observations.md` 的 OBS 编号 |
| `$.limitations` | array | 已知局限，标明哪些是报告必须包含的 |
| `$.quality` | object | AC-027 三项质量门禁结果（T5.4 产出）的汇总 |
| `$.cost` | object | 费用汇总（token 用量与金额） |

## 3. 字段清单

### 3.1 `$.meta` — 生成信息与数据来源

| 路径 | 类型 | 可为 null | 说明 |
|---|---|---|---|
| `$.meta.schema_version` | string | 否 | 本格式的版本号，当前 `g10/1` |
| `$.meta.generated_at` | string | 否 | 生成时间，ISO 8601（UTC） |
| `$.meta.generator` | string | 否 | 生成器标识 |
| `$.meta.groups[]` | array of string | 否 | 三组标识，固定为 `A`、`B`、`C` |
| `$.meta.case_count` | integer | 否 | 用例数（分母依据），取自 `docs/eval/cases.jsonl` |
| `$.meta.expected_cell_count` | integer | 否 | 应有格数 = 用例数 × 组数 |
| `$.meta.cell_count` | integer | 否 | 实际有结果的格数（只数用例集内三组的格） |
| `$.meta.missing_cells[]` | array of string | 否 | 缺失格，形如 `RC-01/C`；为空表示无缺失 |
| `$.meta.rubric_versions{}` | object（键为版本号） | 否 | 各评分 rubric 版本对应的格数，如 `{"v2": 162, "v3": 3}` |
| `$.meta.merge.rule` | string | 否 | 合并规则的文字说明 |
| `$.meta.merge.files[]` | array of object | 否 | 参与合并的每个结果文件 |
| `$.meta.merge.files[].path` | string | 否 | 结果文件路径 |
| `$.meta.merge.files[].records` | integer | 否 | 该文件的记录数 |
| `$.meta.merge.files[].used_cells` | integer | 否 | 合并后最终采用该文件的格数 |
| `$.meta.data_sources[]` | array of object | 否 | 读入的全部输入文件（结果、用例集、门禁结果） |
| `$.meta.data_sources[].role` | string | 否 | 文件角色：`results` / `cost_only` / `cases` / `gate` / `gate_previous` |
| `$.meta.data_sources[].path` | string | 否 | 文件路径 |
| `$.meta.data_sources[].sha256` | string | 否 | 文件内容 SHA-256 的前 12 位，用作数据版本标识 |
| `$.meta.data_sources[].modified_at` | string | 否 | 文件修改时间，ISO 8601（本地时区带偏移）；合并时「最新」的依据 |

### 3.2 `$.accuracy` — 三组准确率

A、B、C 三组结构相同，下表以 A 为例，B、C 同理。

| 路径 | 类型 | 可为 null | 说明 |
|---|---|---|---|
| `$.accuracy.A.correct` | integer | 否 | 分子：判定为 `correct` 的格数 |
| `$.accuracy.A.total` | integer | 否 | 分母：该组有结果的格数 |
| `$.accuracy.A.rate` | number | 是 | 比率 = correct ÷ total，保留 4 位；分母为 0 时为 `null` |
| `$.accuracy.B.correct` / `$.accuracy.B.total` / `$.accuracy.B.rate` | 同上 | 同上 | B 组 |
| `$.accuracy.C.correct` / `$.accuracy.C.total` / `$.accuracy.C.rate` | 同上 | 同上 | C 组 |
| `$.accuracy.incorrect_cells.A[]` | array of string | 否 | A 组失分格，形如 `RC-06/A` |
| `$.accuracy.incorrect_cells.B[]` | array of string | 否 | B 组失分格 |
| `$.accuracy.incorrect_cells.C[]` | array of string | 否 | C 组失分格 |

### 3.3 `$.deltas` — 双差值

| 路径 | 类型 | 可为 null | 说明 |
|---|---|---|---|
| `$.deltas.b_minus_a` | number | 是 | B 组准确率 − A 组准确率；任一组分母为 0 时为 `null` |
| `$.deltas.c_minus_b` | number | 是 | C 组准确率 − B 组准确率；任一组分母为 0 时为 `null` |

### 3.4 `$.gates` — 验收门禁判定

判定口径出自 `docs/02-design/00-需求文档.md:435`（AC-022-1）与 `:436`（AC-022-2）。

| 路径 | 类型 | 可为 null | 说明 |
|---|---|---|---|
| `$.gates.ac_022_1.b_minus_a_gt_0` | boolean | 否 | B−A > 0 是否成立 |
| `$.gates.ac_022_1.c_floor` | number | 是 | C 组准确率下限 = A 组准确率 × 95%；A 组比率无法计算时为 `null` |
| `$.gates.ac_022_1.c_ge_a_times_0_95` | boolean | 否 | C 组准确率 ≥ 下限 是否成立（用整数比值比较，不受 4 位舍入影响） |
| `$.gates.ac_022_1.attribution_required` | boolean | 否 | 是否触发归因条件（C−B ≤ 0） |
| `$.gates.ac_022_1.attribution_satisfied` | boolean | 否 | 归因要求是否满足：不需要归因时为 `true`；需要时要求 `$.attribution.status` 为 `provided` |
| `$.gates.ac_022_1.missing_delta_count` | integer | 否 | 无法计算的差值个数（0~2） |
| `$.gates.ac_022_1.pass` | boolean | 否 | AC-022-1 是否通过 = 上面四个条件同时成立且 `missing_delta_count = 0` |
| `$.gates.ac_022_2.scenario` | string | 否 | 场景键，固定为 `no_answer_after_forget`（遗忘后不应答出） |
| `$.gates.ac_022_2.threshold` | number | 否 | 阈值，默认 0.90 |
| `$.gates.ac_022_2.correct` | integer | 否 | C 组在该场景判定为 `correct` 的格数 |
| `$.gates.ac_022_2.total` | integer | 否 | C 组在该场景有结果的格数 |
| `$.gates.ac_022_2.rate` | number | 是 | 该场景的比率；分母为 0 时为 `null` |
| `$.gates.ac_022_2.pass` | boolean | 否 | AC-022-2 是否通过 = 比率 ≥ 阈值 |

### 3.5 `$.attribution` — 归因

| 路径 | 类型 | 可为 null | 说明 |
|---|---|---|---|
| `$.attribution` | `null | object` | — | **C−B > 0 时必须为 `null`**；C−B ≤ 0 时必须为下表的对象 |
| `$.attribution.required` | boolean | 否 | 固定为 `true` |
| `$.attribution.status` | string | 否 | `provided`（已附归因）或 `missing`（触发了归因条件但未提供） |
| `$.attribution.mechanism` | string | 是 | 归因指向的治理机制；`missing` 时为 `null` |
| `$.attribution.analysis` | string | 是 | 归因分析正文；`missing` 时为 `null` |
| `$.attribution.control_measurement` | object | 是 | 对照测量数据；`missing` 时为 `null` |
| `$.attribution.control_measurement.description` | string | 否 | 对照测量的做法说明 |
| `$.attribution.control_measurement.c_minus_b_with_mechanism` | number | 否 | 开启该治理机制时的 C−B |
| `$.attribution.control_measurement.c_minus_b_without_mechanism` | number | 否 | 关闭该治理机制后的 C−B |

### 3.6 `$.observations` — 观察记录

| 路径 | 类型 | 可为 null | 说明 |
|---|---|---|---|
| `$.observations[]` | array of object | 否 | 每项一条观察 |
| `$.observations[].id` | string | 否 | 观察编号，对应 `docs/eval/observations.md` 的条目（如 `OBS-1`） |
| `$.observations[].title` | string | 否 | 标题 |
| `$.observations[].relevance` | string | 否 | 与本报告的关系说明 |
| `$.observations[].evidence[]` | array of string | 否 | 支撑证据，从数据文件中解析得到，形如 `XR-10/C = incorrect` |

### 3.7 `$.limitations` — 已知局限

| 路径 | 类型 | 可为 null | 说明 |
|---|---|---|---|
| `$.limitations[]` | array of object | 否 | 每项一条局限；数组不能为空 |
| `$.limitations[].id` | string | 否 | 局限编号（`L-1` 起） |
| `$.limitations[].mandatory` | boolean | 否 | 是否为任务要求报告必须包含的局限 |
| `$.limitations[].source_obs` | string | 是 | 出处观察编号；没有对应 OBS 时为 `null` |
| `$.limitations[].text` | string | 否 | 局限说明，数字由数据填入 |

### 3.8 `$.quality` — 质量门禁汇总（AC-027）

| 路径 | 类型 | 可为 null | 说明 |
|---|---|---|---|
| `$.quality.source` | string | 否 | 最终采用的门禁结果文件 |
| `$.quality.extraction` | object | 否 | AC-027-1 提取门禁 |
| `$.quality.contradiction` | object | 否 | AC-027-2 裁决门禁 |
| `$.quality.retrieval` | object | 否 | AC-027-3 召回门禁（按组分列） |
| `$.quality.previous_run` | `null | object` | 是 | 修复前批次的结果，仅作对比，不作最终值 |
| `$.quality.previous_run.source` | string | 否 | 修复前结果文件路径 |
| `$.quality.previous_run.extraction` | object | 否 | 修复前提取门禁，字段同 `correct` / `total` / `rate` / `uncertain` / `fail` / `threshold` / `pass` |
| `$.quality.previous_run.contradiction` | object | 否 | 修复前裁决门禁，字段同上 |

提取与裁决两个门禁的字段相同，下表以提取为例（把路径中的 `extraction` 换成 `contradiction` 即为裁决门禁）。

| 路径 | 类型 | 可为 null | 说明 |
|---|---|---|---|
| `$.quality.extraction.correct` | integer | 否 | 机器判定通过数（取自门禁结果的 `numerator`） |
| `$.quality.extraction.total` | integer | 否 | 总数（取自 `denominator`） |
| `$.quality.extraction.rate` | number | 是 | 机器判定比率 |
| `$.quality.extraction.uncertain` | integer | 是 | 判定为 `uncertain` 的条数；门禁结果没有明细时为 `null` |
| `$.quality.extraction.fail` | integer | 是 | 判定为 `fail` 的条数；没有明细时为 `null` |
| `$.quality.extraction.threshold` | number | 否 | 阈值（取自门禁结果） |
| `$.quality.extraction.pass` | boolean | 否 | 机器判定是否达标 |
| `$.quality.extraction.uncertain_ids[]` | array of string | 否 | `uncertain` 条目的编号 |
| `$.quality.extraction.failures[]` | array of object | 否 | `fail` 条目 |
| `$.quality.extraction.failures[].annotation_id` | string | 否 | 标注编号 |
| `$.quality.extraction.failures[].reason` | string | 否 | 失败原因 |
| `$.quality.extraction.manual_confirmed` | `null | object` | 是 | 人工确认口径；未提供时为 `null`。与机器判定分列，不互相替代 |
| `$.quality.extraction.manual_confirmed.correct` | integer | 否 | 人工确认的通过数 |
| `$.quality.extraction.manual_confirmed.total` | integer | 否 | 人工确认的总数 |
| `$.quality.extraction.manual_confirmed.rate` | number | 是 | 人工确认口径的比率 |
| `$.quality.extraction.manual_confirmed.pass` | boolean | 否 | 人工确认口径下是否达标 |
| `$.quality.extraction.manual_confirmed.source` | string | 否 | 该口径的来源说明 |
| `$.quality.contradiction.correct` | integer | 否 | 裁决门禁机器判定通过数 |
| `$.quality.contradiction.total` | integer | 否 | 裁决门禁总数 |
| `$.quality.contradiction.rate` | number | 是 | 裁决门禁机器判定比率 |
| `$.quality.contradiction.threshold` | number | 否 | 裁决门禁阈值 |
| `$.quality.contradiction.pass` | boolean | 否 | 裁决门禁机器判定是否达标 |
| `$.quality.contradiction.uncertain_ids[]` | array of string | 否 | 裁决门禁的 `uncertain` 条目编号 |
| `$.quality.contradiction.failures[]` | array of object | 否 | 裁决门禁的 `fail` 条目，字段为 `annotation_id` 与 `reason` |
| `$.quality.contradiction.failures[].annotation_id` | string | 否 | 标注编号 |
| `$.quality.contradiction.failures[].reason` | string | 否 | 失败原因 |

召回门禁按组分列，键为组别（`B`、`C`）。

| 路径 | 类型 | 可为 null | 说明 |
|---|---|---|---|
| `$.quality.retrieval.sources{}` | object（键为组别） | 否 | 每组召回结果的来源文件路径 |
| `$.quality.retrieval.groups{}` | object（键为组别） | 否 | 每组的召回门禁结果 |
| `$.quality.retrieval.groups{}.correct` | integer | 否 | 命中数（目标进入 Top-3 的问句数） |
| `$.quality.retrieval.groups{}.total` | integer | 否 | 问句总数 |
| `$.quality.retrieval.groups{}.rate` | number | 是 | 召回率 |
| `$.quality.retrieval.groups{}.uncertain` | integer | 是 | 召回门禁没有 uncertain 判定，固定为 `null` |
| `$.quality.retrieval.groups{}.fail` | integer | 是 | 召回门禁没有逐条明细，固定为 `null` |
| `$.quality.retrieval.groups{}.threshold` | number | 否 | 阈值 |
| `$.quality.retrieval.groups{}.pass` | boolean | 否 | 是否达标 |
| `$.quality.retrieval.groups{}.failures[]` | array of object | 否 | 未命中的问句 |
| `$.quality.retrieval.groups{}.failures[].annotation_id` | string | 否 | 问句编号 |
| `$.quality.retrieval.groups{}.failures[].reason` | string | 否 | 失败原因 |
| `$.quality.retrieval.groups{}.failures[].squeezed_by[]` | array of string | 否 | 挤掉目标的语料编号 |

### 3.9 `$.cost` — 费用汇总

| 路径 | 类型 | 可为 null | 说明 |
|---|---|---|---|
| `$.cost.t53_tokens[]` | array of object | 否 | T5.3 各批结果的 token 用量 |
| `$.cost.t53_tokens[].file` | string | 否 | `merged_final` 表示合并后的终版数据，其余为早期试跑批次的路径 |
| `$.cost.t53_tokens[].role` | string | 否 | `final`（计入报告的数据）或 `superseded`（不参与报告的早期批次） |
| `$.cost.t53_tokens[].cells` | integer | 否 | 该批的格数 |
| `$.cost.t53_tokens[].answer_model` | string | 否 | 回答模型名 |
| `$.cost.t53_tokens[].judge_model` | string | 否 | 裁决模型名 |
| `$.cost.t53_tokens[].answer_prompt` | integer | 否 | 回答调用的输入 token |
| `$.cost.t53_tokens[].answer_completion` | integer | 否 | 回答调用的输出 token |
| `$.cost.t53_tokens[].judge_prompt` | integer | 否 | 裁决调用的输入 token |
| `$.cost.t53_tokens[].judge_completion` | integer | 否 | 裁决调用的输出 token |
| `$.cost.t53_tokens[].total_tokens` | integer | 否 | 以上四项之和 |
| `$.cost.t54_tokens` | integer | 是 | T5.4 的 token 用量；门禁结果没有用量记录，为 `null` |
| `$.cost.t54_note` | string | 否 | 对上一项为 `null` 的原因说明 |
| `$.cost.amount` | number | 是 | 金额；数据中没有模型单价，为 `null` |
| `$.cost.amount_note` | string | 否 | 对上一项为 `null` 的原因说明 |

## 4. 硬性规则

以下规则除结构校验外，由 `validate_report()` 单独检查：

1. **`$.attribution` 与 `attribution_required` 必须一致**：`attribution_required` 为 `false` 时
   `$.attribution` 必须是 `null`；为 `true` 时必须是对象。`null` 的含义是「不适用」，不是「遗漏」。
2. `$.observations` 内的 `id` 不能重复。
3. `$.limitations` 不能为空数组。

## 5. 校验方式

```bash
python -c "import json; from memserve.eval.report import validate_report; print(validate_report(json.load(open('docs/eval/report.json', encoding='utf-8'))))"
```

输出 `[]` 表示合法；否则逐条列出出错的字段路径。

## 6. 示例（节选，数值取自 2026-12-05 的真实数据）

```json
{
  "accuracy": {"A": {"correct": 11, "total": 55, "rate": 0.2},
               "B": {"correct": 53, "total": 55, "rate": 0.9636},
               "C": {"correct": 54, "total": 55, "rate": 0.9818}},
  "deltas": {"b_minus_a": 0.7636, "c_minus_b": 0.0182},
  "gates": {
    "ac_022_1": {"b_minus_a_gt_0": true, "c_floor": 0.19, "c_ge_a_times_0_95": true,
                 "attribution_required": false, "attribution_satisfied": true,
                 "missing_delta_count": 0, "pass": true},
    "ac_022_2": {"scenario": "no_answer_after_forget", "threshold": 0.9, "correct": 12,
                 "total": 12, "rate": 1.0, "pass": true}
  },
  "attribution": null
}
```

## 变更记录

| 日期 | 内容 |
|---|---|
| 2026-12-05 | v1 定稿（T5.5）：8 个顶层字段，归因字段的 `null` 语义与门禁布尔值入校验 |
