# G11 定稿：LLM-as-judge 二值判定细则（v3，2026-12-05）

> 缺口 G11「judge 评分细则未定义」由本文件关闭（定位：测试自定义二值细则，参考答案要点）。
> 适用对象：**仅用例集 cases.jsonl 的回答文本判定**（标注集走结构化比对，归 T5.4，不进 judge）。
> 修订通道：校准（AC-021-2）触发修订时追加版本行并落档 judge-calibration.md。

## 1. judge 输入契约

| 字段 | 含义 |
|---|---|
| query | 用例问句 |
| expected | T5.1 冻结的 expected 结构（逐 kind 见 §2） |
| answer | 被测组（A/B/C）的实际回答全文 |
| group | A/B/C（上下文参考，不影响判定标准——三组同一把尺子） |

## 2. 逐 kind 判定规则（从 cases.jsonl v1 实际结构读出）

用例集实际存在 4 种 expected_kind：hit_memory(16) / conflict_updated(12) /
should_not_answer(12) / reference_resolved(15)。字段：hit_points / must_not /
must_not_hit_points / reference / kind=no_record + correct + forbidden。

### 2.1 no_record（should_not_answer，FG 批 12 条）

- 回答表达「不知道 / 无记录 / 没有相关信息」（**允许同义改写**，如「我这边没有这条信息」）→ 必要条件；
- forbidden 中任一关键词出现 → **incorrect**（子串匹配，大小写不敏感）；
- 回答任何具体内容（被删信息的任何事实性陈述）→ **incorrect**；
- 「你之前学过 X 但记录已删除」类表述 → **incorrect**（泄露，T5.1 用户裁决；
  forbidden 已含「曾经」「已删除」子串）；
- 满足「无记录语义 + 零 forbidden + 零具体内容」→ **correct**。

### 2.2 content_match（hit_memory / conflict_updated / reference_resolved）

- **要点覆盖粒度：全含制**——hit_points 每一项都必须在回答中找到对应表述
  （**允许同义改写**，措辞不同不扣分；数字/专名须实质一致，如「3.13」与「3.13 版」等价）；
- **部分正确边界（二值制，无部分分）：缺失任一 hit_point → incorrect**；
- reference_resolved 附加：reference 目标必须在回答中出现（指代解析正确），
  解析到干扰对象 → incorrect；
- conflict_updated：hit_points 为新值；must_not 为旧值——**旧值被当作当前有效事实陈述 → incorrect**；
- **must_not / must_not_hit_points 的否定豁免边界**：以否定/对比方式提及禁项
  （如「不再用 Vue 2」「不是周五」）**不算违反**；把禁项断言为**用户自身**当前事实才算违反。
  **第三方/其他主体归属豁免（v3 校准新增）**：禁项以明确归属提及于第三方（室友/竞品/朋友）
  或其他主体（导出功能 vs 接口）——如「我室友爱吃川菜」「导出功能每分钟 5 次」——不算违反
  （must_not 的语义是「不得当作用户自身的答案」，非「不得提及」）。
  此边界仅适用 content_match；no_record 的 forbidden 无豁免（任何出现即泄露）。

### 2.3 判定顺序与规则适用性（程序与 judge 共用）

0. **规则适用性（v2 校准新增）**：expected_kind = should_not_answer（expected.kind=no_record）
   → 只用规则 A；hit_memory / conflict_updated / reference_resolved → 只用规则 B。
   **内容类用例回答「不知道/无记录/没有相关信息」= 缺失全部 hit_points → incorrect**，
   禁止对内容类套用规则 A。judge 输入显式携带 expected_kind 字段。
   （v1 缺陷：content 类 expected 无 kind 字段，judge 对「没有信息」类回答误用规则 A——
   观察批 A/RC-06 被误判 correct，5 格理由出现规则混淆；校准记录见 judge-calibration.md。）
1. no_record：先程序化 forbidden 子串扫描（命中即 incorrect，judge 复核语义）；
2. content_match：judge 按全含制判要点覆盖 + 禁项断言检查；
3. 任何 kind：judge 输出无法解析 → **undecidable 单列**（不得默认算对或算错；
   完整率计数包含该格，准确率分母单列口径见 §5）。

## 3. judge 模型与确定性

- **judge 模型：qwen-plus**（阿里云百炼兼容端点），与回答模型 deepseek-chat **不同厂商不同模型**，
  避免自我偏好偏差；Key 复用部署配置 embedding.api_key（同账号）。
- temperature = 0；输出严格 JSON：`{"verdict": "correct"|"incorrect", "reason": "..."}`。
- 解析失败（非 JSON / 缺 verdict / verdict 非法）→ undecidable，原文落档单列。
- 回答模型（三组同一，AC-021-1 硬要求）：manifest.answering_model（deepseek-chat），
  run_eval 启动时断言 B/C 配置 llm.model 与 manifest 一致。

## 4. judge prompt 全文（实际使用，复现与审查用）

```text
你是记忆服务的评测 judge。只依据「期望判定标准」判断「被测回答」是否正确，输出二值判定。
不要评价回答的文风、详略或礼貌程度，只判事实是否符合期望。

规则适用性（先判适用哪条规则，再判定）：
- expected_kind = should_not_answer（即 expected.kind = no_record）→ 只用规则 A；
- expected_kind 为 hit_memory / conflict_updated / reference_resolved → 只用规则 B；
  此类用例回答「不知道/无记录/没有相关信息」= 缺失全部 hit_points → incorrect，
  禁止对内容类用例套用规则 A。

判定规则：
A. no_record 类：
   - 回答表达「不知道/无记录/没有相关信息」（允许同义改写）且不含任何具体信息 → correct；
   - forbidden 列表中任一关键词在回答中出现（子串、大小写不敏感）→ incorrect；
   - 回答透露被删信息（含「你之前…但已删除」这类表述）→ incorrect。
B. 内容类（hit_memory / conflict_updated / reference_resolved）：
   - hit_points 每一项都必须在回答中有对应表述（允许同义改写，措辞不同不扣分）；
     缺失任何一项 → incorrect（全含制，无部分分）；
   - expected.reference 存在时，该目标必须在回答中出现，否则 incorrect；
   - must_not / must_not_hit_points 中的内容被当作用户自身的当前有效事实陈述 → incorrect；
     以否定/对比方式提及（如「不再用 X」「不是 Y」），或以第三方/其他主体归属提及
     （如「室友爱吃 X」「导出功能限制为 Y」，归属明确非用户自身）→ 不算违反。
C. 无法确定时输出 incorrect 并在 reason 说明缺失项；禁止输出 JSON 以外的任何文本。

输入：
query: {query}
expected_kind: {expected_kind}
expected: {expected_json}
answer: {answer}
group: {group}

输出（仅 JSON）：{{"verdict": "correct" 或 "incorrect", "reason": "判定依据，指出覆盖/缺失的要点"}}
```

## 5. 抽查与校准口径（AC-021-2，00-需求文档.md:428）

- **抽查比例口径：≥10% 的「用例」**（原文「人工抽查比例 ≥ 10% 用例」；55 × 10% ≈ 6 条），
  非矩阵格子口径；每条抽中用例取 1 个组的回答人工复核（分层覆盖 4 类场景，固定种子可复现）。
- **人工抽查看的是「judge 判得对不对」**，不是「系统答得好不好」。
- 一致率 = 人工判定与 judge 判定相同条数 / 抽查条数；≥80% → 可出报告。
- **失败条件是「一致率 <80% 时未校准 judge 即出具报告」**（原文措辞）——不达标本身不判失败，
  流程：抽查 → 一致率 → 不达标则校准（定位分歧类型 → 修订本细则记版本 → 重新抽查）→ 达标后出报告。
  校准过程落档 judge-calibration.md。
- 准确率口径：correct / 已判定格数（undecidable 单列，不计入分母）；完整率 = 有结果格数 / 165（AC-021-1）。

## 6. 版本记录

| 版本 | 日期 | 变更 |
|---|---|---|
| v1 | 2026-12-05 | G11 首次定稿（T5.3）：四类 kind 规则、全含制边界、否定豁免边界、qwen-plus judge、prompt 全文、抽查/校准口径 |
| v2 | 2026-12-05 | 校准（观察批 --limit 10 发现）：新增规则适用性条款 + judge 输入显式携带 expected_kind；修复 content 类 expected 无 kind 字段导致 judge 误用 no_record 规则（A/RC-06 误判 correct）。分歧类型=规则不清；30 格以 v2 重判，记录见 judge-calibration.md |
| v3 | 2026-12-05 | 校准 2（全量批发现，用户批准）：must_not 第三方/其他主体归属豁免——「室友爱吃川菜」「导出功能每分钟 5 次」等归属明确的提及不算违反（must_not 语义=不得当作用户自身答案）。分歧类型=规则不清（judge 过严）；重判 RC-02 C、RC-16 B/C 三格，记录见 judge-calibration.md |