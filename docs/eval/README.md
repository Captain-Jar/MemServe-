# MemServe 评测数据集（docs/eval/）

依据 `00-需求文档.md` REQ-020/021/022（用例集）与 REQ-027（标注集）。
**产出方式：AI 起草 + 用户逐条复核后冻结**（复核记录见 `review-log.md`；不得以未经复核的候选直接交付）。

## 文件与版本

| 文件 | 版本 | 状态 | 变更记录 |
|---|---|---|---|
| `cases.jsonl` | **v1**（2026-12-05 冻结，55 条） | 已冻结 | `cases.CHANGELOG.md` |
| `annotations.jsonl` | **v1**（2026-12-05 冻结，51 条记录） | 已冻结 | `annotations.CHANGELOG.md` |

**修订通道**：冻结后允许修订（如 T5.3 judge 校准发现 expected 不可判定），必须走各自
CHANGELOG 追加版本行（改动条目 / 改后内容 / 理由 / 裁决日期），禁止静默修改。

## cases.jsonl 字段含义

| 字段 | 含义 |
|---|---|
| case_id | 稳定唯一标识（RC/CU/FG/XR 前缀 + 序号） |
| scenario | 场景键（英文，见下方 REQ-020 映射） |
| difficulty | simple / with_distractors / cross_session |
| setup | 前置动作序列：`{action:"add", messages:[{role,text}]}` 或 `{action:"forget", fragment}`；按序重放 |
| query | 检索问题（新会话） |
| expected_kind | hit_memory / conflict_updated / should_not_answer / reference_resolved |
| expected | **可判定的最小信息**：hit_points（应答要点）/ must_not（不得出现）/ reference（指代解析目标）；遗忘类为 no_record 结构（kind/no_record_is_correct/correct/forbidden——答「不知道/无记录」判对，出现被删信息或「曾经/已删除」类泄露表述判错） |
| notes | 设计意图 |
| memory_type_focus | 召回类的记忆类型焦点（仅 memory_recall） |

### scenario → REQ-020 四类映射（规格下限按原文 4 类断言）

| scenario 键 | REQ-020 类别 | 下限 | v1 数量 |
|---|---|---|---|
| memory_recall | 三类记忆召回 | ≥10 | 16 |
| conflict_update | 冲突更新 | ≥10 | 12 |
| no_answer_after_forget | 遗忘后不应答出 | ≥10 | 12 |
| cross_session_reference | 跨会话指代 | ≥10 | 10 |
| attribute_attribution | （附加类，设计层细化，无冻结下限） | — | 5 |

总量 ≥50（AC-020-1，00-需求文档.md:421）；v1 共 55。

## 如何重放（T5.2/T5.3 消费口径）

1. **每条用例独立重放**：用 case_id 派生独立作用域，避免用例间污染——
   `user_id = "u_" + case_id.lower().replace("-", "_")`（如 RC-01 → `u_rc_01`），
   `agent_id = "a_eval"`，namespace 用环境默认绑定值。
2. 按序执行 setup：`add` → POST /v1/add（messages 原样）；`forget` → MCP forget(fragment)
   或等价删除端点（用户主动删除，三组均生效；等待提取终态后再执行下一动作）。
3. 以 query 发起新会话检索/回答，按 expected 判定（用例集走 LLM-as-judge + 人工抽查校准，
   AC-021-2；judge 细则 G11 归 T5.3，expected 已自带可判定口径，不留自由裁量）。
4. A/B/C 三组同一用例集同一回答模型（AC-021-1）；setup 不依赖任何组特有状态。

## 如何新增 / 修订

新增用例：走 CHANGELOG 版本行 + 用户复核（AI 不得自批）；规格校验测试
`tests/unit/test_eval_dataset.py` 会在 CI 断言总数/分类下限/字段齐全/case_id 唯一/expected 非空。

## 标注者声明

cases.jsonl v1：AI 起草（2026-12-05），用户逐条复核 5 批（确认 52 / 修改 3：RC-05、CU-02、XR-01 /
删除 0；FG 12 条 expected 统一 no_record 改造；场景标签拆分），2026-12-05 冻结。
annotations.jsonl v1：AI 起草（2026-12-05），用户逐条复核 4 批（EX 确认 16 / 替换 2 / 修改 1 /
删除 1 / 新增 1；CT 确认 10 补两句口径；RT 原设计否决重构为共享池后确认 20 + 池 40 确认），
2026-12-05 冻结。

## annotations.jsonl 字段与判定口径（REQ-027，T5.4 消费）

51 条记录 = extraction 20（17 正例 + 3 边界负例）+ contradiction 10 + retrieval_pool 1 + retrieval 20。

| record_type | 关键字段 | 判定口径 |
|---|---|---|
| extraction | messages / expected_memories（type + content_points）/ importance_range（辅助观察，**不计门禁**）/ basis | 类型与内容要点正确率 ≥70%（AC-027-1）；拆合规则见 EX-05/EX-17 judgment_rule（拆多条/合一条要点全含=对，漏要点/多要点=错）；负例=最终入库记忆数 0（不区分未提取与阈值过滤） |
| contradiction | old_statement / new_statement / expected（superseded/active/adjudicate）/ basis | 裁决正确率 ≥80%（AC-027-2）；前提=同一属性当前值互斥；历史失效≠数据错误；CT-06 历史陈述（「曾…」）不构成矛盾 |
| retrieval_pool（RP-01） | items 40 条（同域近义 12 四簇 + 异域 28；target_for / distractor_for 归因标注） | 重放：池一次性 add 先于全部问句，三组共用 |
| retrieval | query / target_pool_item / expected_target / distractor_items / basis | **命中判定（写死）：target_memory_id ∈ Top-3 返回的 memory_id 集合，仅此一条**；Top-3 含其他簇条目不算错；Top-3 召回率 ≥60%（AC-027-3）。40 条+Top-3=前 7.5%，低于门禁是检索质量问题（调权重/阈值），**不降门禁** |

## 与标注集的关系（用户裁决 2026-12-05）

独立两套：用例集测**对外表现**（回答文本，judge 判定，T5.2/T5.3/T5.5）；
标注集测**内部产出**（提取类型/内容、裁决状态、Top-3 召回，结构化比对，T5.4 门禁）。
语料不共用，标注集不是用例集的答案子集；judge 校准（抽查 ≥10%/一致率 ≥80%）只针对用例集。