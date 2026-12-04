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
