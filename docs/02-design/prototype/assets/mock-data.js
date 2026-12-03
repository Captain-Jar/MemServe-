/* ============================================================
 * MemServe 开发者控制台原型 —— 静态 mock 数据
 * 依据：docs/02-design/00-需求文档.md v1.6（冻结版）
 * 约束：全部数据为 JS 常量，禁止任何网络请求 / fetch / import
 * ============================================================ */

var MS_DATA = (function () {
  'use strict';

  /* ---------- 登录（AC-013-4：正确 Key 200，错误 Key 401） ---------- */
  var ADMIN_KEY = 'ms-admin-demo-2026';

  /* ---------- 部署配置文件声明的 namespace（REQ-018） ---------- */
  var NAMESPACES = ['ns-demo', 'ns-prod'];

  var TYPE_LABEL = {
    preference_identity: '身份/偏好',
    project_context: '项目背景',
    conversation_conclusion: '对话结论'
  };
  var STATE_LABEL = {
    active: 'active',
    superseded: 'superseded',
    archived: 'archived',
    deleted: 'deleted'
  };

  /* ---------- 记忆条目（2.1 全字段） ---------- */
  function mem(o) {
    return {
      memory_id: o.id,
      namespace: o.ns || 'ns-demo',
      user_id: o.user || 'u_alice',
      agent_id: o.agent || 'agent-assistant',
      type: o.type,
      content: o.content,
      content_history: o.history || [],
      importance: o.imp,
      tags: o.tags || [],
      state: o.state || 'active',
      source_ref: o.src,
      source_task_id: o.task,
      created_at: o.created,
      last_seen_at: o.seen || o.created,
      conflict_ref: o.conflict || null
    };
  }
  function src(session, locator, snippet) {
    return {
      session_id: session,
      message_locator: locator,
      snippet: snippet,
      resolvable: true,
      expired_at: null
    };
  }

  var MEMORIES = [
    mem({ id: 'M-001', agent: 'agent-coder', type: 'preference_identity', state: 'superseded', imp: 0.80,
      content: '用户前端框架使用 Vue 2', tags: ['前端', '框架'],
      created: '2026-09-01T10:00:00+08:00', task: 'T-9001',
      src: src('S-20260901-01', 'msg[0]', '我一直用 Vue 2 写项目'),
      conflict: { superseded_by: 'M-014' } }),
    mem({ id: 'M-002', type: 'preference_identity', imp: 0.85,
      content: '用户偏好简洁直接的中文回复，不要冗长铺陈', tags: ['沟通风格'],
      created: '2026-09-03T14:20:00+08:00', task: 'T-9002',
      src: src('S-20260903-02', 'msg[1]', '回答先给结论，能三行说清不用十行') }),
    mem({ id: 'M-003', agent: 'agent-coder', type: 'project_context', imp: 0.75,
      content: 'MemServe 采用单机自托管部署，namespace/user/agent 逻辑隔离', tags: ['部署', '架构'],
      created: '2026-09-10T09:30:00+08:00', seen: '2026-11-28T16:40:00+08:00', task: 'T-9003',
      history: ['MemServe 采用单机部署', 'MemServe 采用单机自托管部署，多租户逻辑隔离'],
      src: src('S-20260910-01', 'msg[2]', '就单机自托管，不做分布式') }),
    mem({ id: 'M-004', agent: 'agent-coder', type: 'project_context', imp: 0.70,
      content: '项目持久化选型为 SQLite 单文件', tags: ['数据库'],
      created: '2026-09-12T11:00:00+08:00', task: 'T-9004',
      src: src('S-20260912-03', 'msg[0]', '存储就用 SQLite 单文件，别引外部服务') }),
    mem({ id: 'M-005', type: 'preference_identity', state: 'superseded', imp: 0.70,
      content: '用户偏好深色主题', tags: ['界面', '主题'],
      created: '2026-09-15T20:10:00+08:00', task: 'T-9005',
      src: src('S-20260915-01', 'msg[0]', '我一直用深色主题'),
      conflict: { superseded_by: 'M-018' } }),
    mem({ id: 'M-006', type: 'conversation_conclusion', imp: 0.60,
      content: '评测用例集确定不少于 50 条、每类场景不少于 10 条', tags: ['评测'],
      created: '2026-10-01T15:00:00+08:00', task: 'T-9006',
      src: src('S-20261001-02', 'msg[3]', '用例集至少 50 条，每类场景至少 10 条') }),
    mem({ id: 'M-007', agent: 'agent-coder', type: 'conversation_conclusion', imp: 0.55,
      content: '冲突裁决与相似合并确认为两条独立路径', tags: ['架构', '冲突'],
      created: '2026-10-05T10:30:00+08:00', task: 'T-9007',
      src: src('S-20261005-01', 'msg[1]', '合并和裁决必须分路，代码也分开') }),
    mem({ id: 'M-008', agent: 'agent-coder', type: 'project_context', imp: 0.72,
      content: '用户项目代号为 Phoenix', tags: ['项目'],
      created: '2026-08-01T09:00:00+08:00', task: 'T-9008',
      src: { session_id: 'S-20260801-02', message_locator: 'msg[1]', snippet: null,
             resolvable: false, expired_at: '2026-11-01T00:00:00+08:00' } }),
    mem({ id: 'M-009', type: 'conversation_conclusion', state: 'archived', imp: 0.14,
      content: '上次闲聊提到天气不错', tags: ['闲聊'],
      created: '2026-09-20T16:00:00+08:00', task: 'T-9009',
      src: src('S-20260920-04', 'msg[0]', '今天天气不错') }),
    mem({ id: 'M-010', type: 'preference_identity', state: 'deleted', imp: 0.65,
      content: '用户喜欢咖啡（用户已要求删除）', tags: ['饮食'],
      created: '2026-09-25T08:40:00+08:00', task: 'T-9010',
      src: src('S-20260925-01', 'msg[0]', '我每天早上都喝咖啡') }),
    mem({ id: 'M-011', agent: 'agent-coder', type: 'project_context', imp: 0.68,
      content: '接口响应默认使用 UTF-8 编码', tags: ['编码'],
      created: '2026-10-08T13:30:00+08:00', task: 'T-9011',
      src: src('S-20261008-02', 'msg[0]', '全部接口统一 UTF-8') }),
    mem({ id: 'M-012', type: 'conversation_conclusion', imp: 0.58,
      content: '终端用户界面由接入方自建，MemServe 只做开发者控制台', tags: ['产品边界'],
      created: '2026-10-10T10:00:00+08:00', task: 'T-9012',
      src: src('S-20261010-01', 'msg[2]', '终端用户界面接入方自己做，我们只做一套控制台') }),
    mem({ id: 'M-013', agent: 'agent-coder', type: 'conversation_conclusion', state: 'archived', imp: 0.12,
      content: '临时讨论：是否考虑 Redis（已否决）', tags: ['选型'],
      created: '2026-10-11T17:20:00+08:00', task: 'T-9013',
      src: src('S-20261011-03', 'msg[1]', 'Redis 就算了吧，不引外部服务') }),
    mem({ id: 'M-014', agent: 'agent-coder', type: 'preference_identity', state: 'superseded', imp: 0.85,
      content: '用户不再使用 Vue，改用 Svelte', tags: ['前端', '框架'],
      created: '2026-10-12T10:30:00+08:00', task: 'T-9014',
      src: src('S-20261012-03', 'msg[0]', 'Vue 不用了，我现在全转 Svelte 了'),
      conflict: { supersedes: 'M-001', superseded_by: 'M-022' } }),
    mem({ id: 'M-015', type: 'preference_identity', imp: 0.78,
      content: '用户时区为 Asia/Shanghai，日程按 UTC+8 安排', tags: ['时区'],
      created: '2026-10-15T09:10:00+08:00', task: 'T-9015',
      src: src('S-20261015-01', 'msg[0]', '我在上海，日程都按北京时间') }),
    mem({ id: 'M-016', agent: 'agent-coder', type: 'project_context', imp: 0.66,
      content: 'CI 使用 GitHub Actions，主分支为 main', tags: ['CI'],
      created: '2026-10-18T14:00:00+08:00', task: 'T-9016',
      src: src('S-20261018-02', 'msg[0]', 'CI 走 GitHub Actions，主分支 main') }),
    mem({ id: 'M-017', type: 'conversation_conclusion', imp: 0.52,
      content: '回答风格先结论后理由，控制在三行内说清', tags: ['沟通风格'],
      created: '2026-10-20T11:30:00+08:00', task: 'T-9017',
      src: src('S-20261020-01', 'msg[1]', '先说结论，别铺陈') }),
    mem({ id: 'M-018', type: 'preference_identity', imp: 0.80,
      content: '用户改为浅色主题（护眼模式）', tags: ['界面', '主题'],
      created: '2026-10-22T21:00:00+08:00', task: 'T-9018',
      src: src('S-20261022-02', 'msg[0]', '最近眼睛不舒服，换浅色主题了'),
      conflict: { supersedes: 'M-005' } }),
    mem({ id: 'M-019', agent: 'agent-coder', type: 'project_context', imp: 0.62,
      content: '日志级别默认 info，排障时临时开 debug', tags: ['日志'],
      created: '2026-10-25T10:20:00+08:00', task: 'T-9019',
      src: src('S-20261025-01', 'msg[0]', '日志平时 info，排障再开 debug') }),
    mem({ id: 'M-020', type: 'conversation_conclusion', imp: 0.50,
      content: '周报每周五下午提交', tags: ['流程'],
      created: '2026-11-01T15:40:00+08:00', task: 'T-9020',
      src: src('S-20261101-01', 'msg[0]', '周报周五下午交') }),
    mem({ id: 'M-021', agent: 'agent-coder', type: 'conversation_conclusion', imp: 0.57,
      content: '幂等键保留期确认为 7 天', tags: ['幂等'],
      created: '2026-11-10T09:50:00+08:00', task: 'T-9021',
      src: src('S-20261110-02', 'msg[1]', '幂等键保留 7 天，期满当新请求') }),
    mem({ id: 'M-022', agent: 'agent-coder', type: 'preference_identity', imp: 0.90,
      content: '用户前端框架回到 Vue 3（Svelte 仅用于实验项目）', tags: ['前端', '框架'],
      created: '2026-11-20T15:00:00+08:00', seen: '2026-12-03T10:10:00+08:00', task: 'T-9022',
      src: src('S-20261120-02', 'msg[0]', '实验下来还是 Vue 3 顺手，Svelte 就留着玩票'),
      conflict: { supersedes: 'M-014' } }),
    mem({ id: 'M-023', type: 'preference_identity', imp: 0.74,
      content: '用户提醒事项偏好提前 15 分钟推送', tags: ['提醒'],
      created: '2026-11-25T08:30:00+08:00', task: 'T-9023',
      src: src('S-20261125-01', 'msg[0]', '提醒提前 15 分钟推给我') }),
    mem({ id: 'M-024', ns: 'ns-prod', user: 'u_bob', type: 'preference_identity', imp: 0.82,
      content: '用户 Bob 偏好英文回复', tags: ['沟通风格'],
      created: '2026-11-02T10:00:00+08:00', task: 'T-9101',
      src: src('S-20261102-01', 'msg[0]', 'Please reply in English') }),
    mem({ id: 'M-025', ns: 'ns-prod', user: 'u_bob', agent: 'agent-coder', type: 'project_context', imp: 0.71,
      content: '生产环境部署在内部机房单机', tags: ['部署'],
      created: '2026-11-05T14:30:00+08:00', task: 'T-9102',
      src: src('S-20261105-02', 'msg[0]', '生产就在内部机房一台机器上') }),
    mem({ id: 'M-026', ns: 'ns-prod', user: 'u_bob', type: 'conversation_conclusion', imp: 0.54,
      content: '客服场景优先引用偏好类记忆', tags: ['客服'],
      created: '2026-11-08T16:10:00+08:00', task: 'T-9103',
      src: src('S-20261108-01', 'msg[1]', '客服回答先查用户偏好') }),
    mem({ id: 'M-027', ns: 'ns-prod', user: 'u_bob', agent: 'agent-coder', type: 'project_context', imp: 0.63,
      content: '备份策略：每日凌晨快照', tags: ['运维'],
      created: '2026-11-12T09:00:00+08:00', task: 'T-9104',
      src: src('S-20261112-01', 'msg[0]', '每天凌晨做一次快照备份') }),
    mem({ id: 'M-028', ns: 'ns-prod', user: 'u_bob', type: 'conversation_conclusion', state: 'deleted', imp: 0.40,
      content: '误提取的测试内容（已删除）', tags: ['测试'],
      created: '2026-11-15T13:00:00+08:00', task: 'T-9105',
      src: src('S-20261115-03', 'msg[0]', '这是一条测试消息') })
  ];

  /* ---------- 冲突链记录（2.2 四要素：新 ID / 旧 ID / 依据 source_ref / 裁决时间） ---------- */
  function byId(id) {
    for (var i = 0; i < MEMORIES.length; i++) if (MEMORIES[i].memory_id === id) return MEMORIES[i];
    return null;
  }
  var CONFLICT_RECORDS = [
    { record_id: 'C-01', new_id: 'M-014', old_id: 'M-001',
      basis_source_ref: byId('M-014').source_ref, decided_at: '2026-10-12T10:32:00+08:00' },
    { record_id: 'C-02', new_id: 'M-022', old_id: 'M-014',
      basis_source_ref: byId('M-022').source_ref, decided_at: '2026-11-20T15:04:00+08:00' },
    { record_id: 'C-03', new_id: 'M-018', old_id: 'M-005',
      basis_source_ref: byId('M-018').source_ref, decided_at: '2026-10-22T21:02:00+08:00' }
  ];
  var CHAINS = [
    { chain_id: 'CH-01', topic: '前端框架偏好：Vue 2 → Svelte → Vue 3',
      nodes: ['M-001', 'M-014', 'M-022'], records: ['C-01', 'C-02'] },
    { chain_id: 'CH-02', topic: '界面主题：深色 → 浅色',
      nodes: ['M-005', 'M-018'], records: ['C-03'] }
  ];

  /* ---------- 提取任务（2.5 字段 + REQ-026 七字段读取面） ---------- */
  var TASKS = [
    { task_id: 'T-1001', namespace: 'ns-demo', user_id: 'u_alice', agent_id: 'agent-coder',
      status: 'extracted', retry_count: 0, next_retry_at: null, error_type: null,
      created_at: '2026-12-04T09:00:00+08:00', lease_expires_at: null, last_error_at: null,
      retain_until: '2027-03-04T09:00:00+08:00' },
    { task_id: 'T-1002', namespace: 'ns-demo', user_id: 'u_alice', agent_id: 'agent-assistant',
      status: 'failed', retry_count: 0, next_retry_at: null, error_type: '400 参数错',
      created_at: '2026-12-04T09:05:00+08:00', lease_expires_at: null, last_error_at: '2026-12-04T09:05:12+08:00',
      retain_until: '2026-12-11T09:05:12+08:00' },
    { task_id: 'T-1003', namespace: 'ns-demo', user_id: 'u_alice', agent_id: 'agent-coder',
      status: 'failed', retry_count: 5, next_retry_at: null, error_type: '5xx',
      created_at: '2026-12-04T08:40:00+08:00', lease_expires_at: null, last_error_at: '2026-12-04T08:55:30+08:00',
      retain_until: '2026-12-11T08:55:30+08:00' },
    { task_id: 'T-1004', namespace: 'ns-prod', user_id: 'u_bob', agent_id: 'agent-assistant',
      status: 'failed', retry_count: 0, next_retry_at: null, error_type: '内容违规',
      created_at: '2026-12-04T09:10:00+08:00', lease_expires_at: null, last_error_at: '2026-12-04T09:10:40+08:00',
      retain_until: '2026-12-11T09:10:40+08:00' },
    { task_id: 'T-1005', namespace: 'ns-demo', user_id: 'u_alice', agent_id: 'agent-coder',
      status: 'running', retry_count: 1, next_retry_at: null, error_type: '429',
      created_at: '2026-12-04T09:20:00+08:00', lease_expires_at: '2026-12-04T09:40:00+08:00',
      last_error_at: '2026-12-04T09:22:00+08:00', retain_until: null },
    { task_id: 'T-1006', namespace: 'ns-demo', user_id: 'u_alice', agent_id: 'agent-assistant',
      status: 'pending', retry_count: 2, next_retry_at: '2026-12-04T09:35:00+08:00', error_type: '429',
      created_at: '2026-12-04T09:28:00+08:00', lease_expires_at: null, last_error_at: '2026-12-04T09:31:00+08:00',
      retain_until: null },
    { task_id: 'T-1007', namespace: 'ns-prod', user_id: 'u_bob', agent_id: 'agent-coder',
      status: 'pending', retry_count: 0, next_retry_at: null, error_type: null,
      created_at: '2026-12-04T09:32:00+08:00', lease_expires_at: null, last_error_at: null,
      retain_until: null }
  ];
  /* 记忆来源任务：均为 extracted 终态（任务记录永久保留，REQ-024） */
  MEMORIES.forEach(function (m) {
    var exists = TASKS.some(function (t) { return t.task_id === m.source_task_id; });
    if (!exists) {
      TASKS.push({
        task_id: m.source_task_id, namespace: m.namespace, user_id: m.user_id, agent_id: m.agent_id,
        status: 'extracted', retry_count: 0, next_retry_at: null, error_type: null,
        created_at: m.created_at, lease_expires_at: null, last_error_at: null,
        retain_until: '2026-12-30T00:00:00+08:00',
        messages_cleaned: !m.source_ref.resolvable
      });
    }
  });

  /* ---------- 来源会话原文（溯源视图用；仅收录部分会话，其余以片段卡片展示） ---------- */
  var TASK_MESSAGES = {
    'T-9001': [
      { role: 'user', text: '我前端一直用 Vue 2 写项目，组件库也熟。' },
      { role: 'assistant', text: '好的，已记住你的框架偏好。' },
      { role: 'user', text: '对，暂时不换。' }
    ],
    'T-9014': [
      { role: 'user', text: 'Vue 不用了，我现在全转 Svelte 了。' },
      { role: 'assistant', text: '明白，更新你的框架偏好。' }
    ],
    'T-9022': [
      { role: 'user', text: '实验下来还是 Vue 3 顺手，Svelte 就留着玩票。' },
      { role: 'assistant', text: '好的，主框架更新为 Vue 3。' }
    ],
    'T-9005': [
      { role: 'user', text: '我一直用深色主题，晚上看着舒服。' },
      { role: 'assistant', text: '已记录主题偏好。' }
    ],
    'T-9018': [
      { role: 'user', text: '最近眼睛不舒服，换浅色主题了。' },
      { role: 'assistant', text: '好的，主题偏好更新为浅色。' }
    ],
    'T-9003': [
      { role: 'user', text: '部署形态定了吗？' },
      { role: 'assistant', text: '建议单机自托管。' },
      { role: 'user', text: '就单机自托管，不做分布式，namespace 隔离就够了。' }
    ]
  };

  return {
    ADMIN_KEY: ADMIN_KEY,
    NAMESPACES: NAMESPACES,
    TYPE_LABEL: TYPE_LABEL,
    STATE_LABEL: STATE_LABEL,
    MEMORIES: MEMORIES,
    CONFLICT_RECORDS: CONFLICT_RECORDS,
    CHAINS: CHAINS,
    TASKS: TASKS,
    TASK_MESSAGES: TASK_MESSAGES,
    byId: byId,
    taskById: function (id) {
      for (var i = 0; i < TASKS.length; i++) if (TASKS[i].task_id === id) return TASKS[i];
      return null;
    },
    recordById: function (id) {
      for (var i = 0; i < CONFLICT_RECORDS.length; i++) if (CONFLICT_RECORDS[i].record_id === id) return CONFLICT_RECORDS[i];
      return null;
    }
  };
})();

/* 显式挂载全局（浏览器 classic script 下顶层 var 亦会挂 window，此处为明确性） */
if (typeof window !== 'undefined') { window.MS_DATA = MS_DATA; }
