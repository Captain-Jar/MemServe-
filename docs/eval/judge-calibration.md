# judge 校准记录（AC-021-2）

## 校准 1（2026-12-05，观察批 --limit 10 触发，人工抽查前分析发现）

- **分歧条目**：A/RC-06（judge v1 判 correct，实际回答为「没有你们后端数据库的信息」——
  内容类用例答「无信息」应判 incorrect）；另有 4 格（A/RC-08、A/RC-07、A/CU-06、A/XR-03）
  判定结果正确但理由出现规则适用性混淆。
- **分歧类型**：规则不清（judge 过松的根因是规则适用性歧义，非模型能力）。
  v1 prompt 规则 A 条件为「expected.kind = no_record」，而内容类 expected 无 kind 字段，
  judge 对「没有信息」类回答自行套用规则 A。
- **修订内容**：rubric v2——新增规则适用性条款（内容类答「无记录」= 缺失全部要点 → incorrect，
  禁止套用规则 A）；judge 输入显式携带 expected_kind；prompt 全文同步（rubric §4）。
- **重判**：30 格全部以 v2 重判（同一回答文本，仅 judge 规则修订），判定变化见 results.jsonl
  的 prev_verdict_v1 审计字段；重判后一致率待人工抽查（--spotcheck → 人工 → --calibrate）。
- **状态**：rubric v2 生效；全量执行待用户放行（另一待裁决项：FG 片段与真实提取改写的重放问题）。

## 校准 2（2026-12-05，全量批发现，用户批准 rubric v3）

- **分歧条目**：RC-02 C（回答正确归属「室友爱吃川菜/水煮鱼」被判 must_not 违反）、
  RC-16 B/C（回答正确给出接口每秒 100 次后附带「导出功能每分钟 5 次」被判违反）。
- **分歧类型**：规则不清（judge 过严）——v2 否定豁免未覆盖第三方/其他主体归属。
- **修订内容**：rubric v3——must_not 仅禁止「用户自身当前有效事实」断言；
  第三方（室友/竞品/朋友）或其他主体（导出功能 vs 接口）归属明确的提及不算违反。
  prompt 全文同步（rubric §4）。
- **重判**：3 格以 v3 重判（prev_verdict_v2 审计字段）；结果见 results.jsonl。
- **一致率**：待人工抽查 6 格（spotcheck.md）后 --calibrate 计算。
