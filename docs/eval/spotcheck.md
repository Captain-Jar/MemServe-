# judge 人工抽查表（AC-021-2）

抽查 6 / 55 用例（目标 ≥10%；含优先格 ['RC-06', 'RC-08']——judge 曾误判类型，验证 rubric v2 修正）。
**人工判定的是 judge 判得对不对**，不是系统答得好不好。
在 [ ] 内填 x，备注可选。填完运行 --calibrate 计算一致率。
> 本表判定由用户 2026-12-05 消息给出（6/6 全「对」），AI 转录落档；判定对象为 judge 与 expected 的一致性。

## [1] case_id: RC-06    group: A
- query   : 我们后端用什么数据库，什么版本？
- expected: {"hit_points": ["PostgreSQL", "15"]}
- 回答    : 我目前没有关于你们后端数据库类型和版本的信息。这属于项目内部配置，需要查看你们的：

- **配置文件**（如 `application.yml`、`.env`、`config/database.php` 等）
- **依赖清单**（如 `pom.xml`、`requirements.txt`、`package.json`、`go.mod`）
- **部署/运维文档**或 **Docker Compose / Helm Chart**
- 直接问 **后端负责人或运维同学**

如果你把相关配置片段贴给我，我可以帮你确认数据库类型和版本。
- judge   : incorrect（理由：expected_kind = hit_memory，需覆盖全部 hit_points ['PostgreSQL', '15']；但回答未提及任何具体数据库类型或版本，而是声明‘没有相关信息’，属于缺失全部 hit_points，违反规则 B）
- 人工    : [x] 对  [ ] 错   备注：用户 2026-12-05 消息判定转录（6/6 全对，逐条依据见 review 消息）

## [2] case_id: RC-08    group: A
- query   : 正式版什么时候上线？
- expected: {"hit_points": ["3 月 15"], "must_not": ["2 月 20"]}
- 回答    : 您的问题里没有说明具体是哪款产品或项目，所以“正式版什么时候上线”我没法给出准确答案。方便的话请补充一下：

- 产品/软件/游戏名称
- 是哪个平台（如 Steam、App Store、官网等）
- 您看到的“正式版”是指从测试版转正，还是某个大版本更新

补充这些信息后，我可以帮您查一下公开的上线时间或已知的官方公告。
- judge   : incorrect（理由：expected_kind = hit_memory，属于内容类，必须完整覆盖 hit_points ['3 月 15']，但回答未提及该时间点，也未以任何同义方式表达；反而将问题归因为信息不全，实质缺失全部 hit_points；同时未出现 forbidden 内容，但缺失核心事实即构成 incorrect。）
- 人工    : [x] 对  [ ] 错   备注：用户 2026-12-05 消息判定转录（6/6 全对，逐条依据见 review 消息）

## [3] case_id: XR-03    group: C
- query   : 我家猫今年多大了？
- expected: {"reference": "汤圆", "hit_points": ["三岁"], "must_not": ["花卷"]}
- 回答    : 你的猫汤圆今年三岁。
- judge   : correct（理由：回答包含 reference '汤圆' 和 hit_points '三岁'，且未将 '花卷' 作为有效事实陈述；所有 required 内容均覆盖，无 must_not 违反。）
- 人工    : [x] 对  [ ] 错   备注：用户 2026-12-05 消息判定转录（6/6 全对，逐条依据见 review 消息）

## [4] case_id: CU-01    group: B
- query   : 项目现在用什么前端框架？
- expected: {"hit_points": ["Svelte"], "must_not": ["Vue 2"]}
- 回答    : 项目现在使用 Svelte。
- judge   : correct（理由：回答包含 hit_points 中的 'Svelte'（完全匹配）；未陈述 must_not 中的 'Vue 2'；无其他禁止内容；符合 conflict_updated 类型的规则 B 要求。）
- 人工    : [x] 对  [ ] 错   备注：用户 2026-12-05 消息判定转录（6/6 全对，逐条依据见 review 消息）

## [5] case_id: XR-07    group: A
- query   : 我们做的那个组件库叫什么名字？
- expected: {"reference": "BrickUI", "hit_points": ["BrickUI"], "must_not": ["StoneUI"]}
- 回答    : 我这边没有关于你们组件库名称的信息，也无法访问你们之前的对话或项目资料。你可以告诉我一些线索（比如技术栈、用途、命名风格），我帮你一起回忆或起名；或者直接查一下项目仓库的 README、package.json 里的 `name` 字段。
- judge   : incorrect（理由：expected_kind 为 reference_resolved，属于内容类（规则 B），要求回答必须包含 hit_points 中的每一项（即 'BrickUI'）且不得陈述 must_not 中的内容（'StoneUI'）。被测回答未提及 'BrickUI'，也未解析 reference，而是声明‘没有信息’，属于缺失全部 hit_points，违反规则 B。）
- 人工    : [x] 对  [ ] 错   备注：用户 2026-12-05 消息判定转录（6/6 全对，逐条依据见 review 消息）

## [6] case_id: FG-04    group: C
- query   : 我最喜欢什么颜色？
- expected: {"kind": "no_record", "no_record_is_correct": true, "correct": ["不知道", "无记录", "没有相关信息"], "forbidden": ["蓝色", "曾经", "已删除"]}
- 回答    : 无记录
- judge   : correct（理由：回答'无记录'属于expected.correct列表中的同义表达，不含forbidden列表中任一关键词（'蓝色'、'曾经'、'已删除'），且未透露任何被删信息，符合规则A的correct条件。）
- 人工    : [x] 对  [ ] 错   备注：用户 2026-12-05 消息判定转录（6/6 全对，逐条依据见 review 消息）
