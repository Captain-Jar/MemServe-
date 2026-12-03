/* ============================================================
 * MemServe 开发者控制台原型 —— 交互逻辑
 * 普通 <script> 加载（非 ES module），file:// 双击可开
 * 仅交互演示：编辑 / 删除 / 重跑不持久化，点击给出提示
 * ============================================================ */

(function () {
  'use strict';

  var D = window.MS_DATA;

  /* ---------- 工具 ---------- */
  function $(sel, root) { return (root || document).querySelector(sel); }
  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function fmt(iso) { return iso ? String(iso).replace('T', ' ').slice(0, 16) : '—'; }
  function param(name) { return new URLSearchParams(location.search).get(name); }
  function typeBadge(t) {
    return '<span class="badge tp-' + esc(t) + '">' + esc(D.TYPE_LABEL[t] || t) + '</span>';
  }
  function stateBadge(s) {
    return '<span class="badge st-' + esc(s) + '">' + esc(D.STATE_LABEL[s] || s) + '</span>';
  }
  function tagsHtml(tags) {
    if (!tags || !tags.length) return '<span class="null-val">—</span>';
    return tags.map(function (t) { return '<span class="tag-chip">' + esc(t) + '</span>'; }).join('');
  }
  function nullVal(v) {
    return (v === null || v === undefined || v === '')
      ? '<span class="null-val">—（空）</span>' : esc(v);
  }

  /* ---------- Toast ---------- */
  function toast(msg, kind) {
    var root = $('#toast-root');
    if (!root) { root = document.createElement('div'); root.id = 'toast-root'; document.body.appendChild(root); }
    var t = document.createElement('div');
    t.className = 'toast' + (kind ? ' ' + kind : '');
    t.textContent = msg;
    root.appendChild(t);
    setTimeout(function () { t.remove(); }, 4200);
  }

  /* ---------- 确认弹窗 ---------- */
  function confirmModal(title, text, onOk) {
    var ov = document.createElement('div');
    ov.className = 'modal-overlay';
    ov.innerHTML =
      '<div class="modal"><h3>' + esc(title) + '</h3><p>' + esc(text) + '</p>' +
      '<div class="btn-row"><button class="btn" data-act="cancel">取消</button>' +
      '<button class="btn danger" data-act="ok">确认</button></div></div>';
    document.body.appendChild(ov);
    ov.addEventListener('click', function (e) {
      var act = e.target.getAttribute && e.target.getAttribute('data-act');
      if (act === 'ok') { ov.remove(); onOk(); }
      else if (act === 'cancel' || e.target === ov) { ov.remove(); }
    });
  }

  /* ---------- 登录态（sessionStorage，file:// 下可用；失败时降级内存态） ---------- */
  var memFallback = null;
  var auth = {
    get: function () {
      try { return sessionStorage.getItem('ms_admin_key'); } catch (e) { return memFallback; }
    },
    set: function (k) {
      memFallback = k;
      try { sessionStorage.setItem('ms_admin_key', k); } catch (e) { /* 忽略 */ }
    },
    clear: function () {
      memFallback = null;
      try { sessionStorage.removeItem('ms_admin_key'); } catch (e) { /* 忽略 */ }
    }
  };

  /* ---------- 共享导航 ---------- */
  var NAV = [
    { href: 'memories.html', key: 'memories', ico: '▤', label: '记忆列表' },
    { href: 'conflicts.html', key: 'conflicts', ico: '⇄', label: '冲突链审查' },
    { href: 'tasks-failed.html', key: 'failed', ico: '⚠', label: '失败任务' },
    { href: 'task-query.html', key: 'query', ico: '⌕', label: '任务查询' }
  ];
  function renderNav(active) {
    var side = $('#sidebar');
    if (!side) return;
    var links = NAV.map(function (n) {
      return '<a href="' + n.href + '"' + (n.key === active ? ' class="active"' : '') + '>' +
        '<i class="ico">' + n.ico + '</i>' + esc(n.label) + '</a>';
    }).join('');
    side.innerHTML =
      '<div class="brand"><div class="logo">MemServe</div><div class="sub">开发者控制台 · 原型</div></div>' +
      '<nav class="nav">' + links + '</nav>' +
      '<div class="sidebar-foot"><div class="key-chip mono">管理员 Key：' + esc(auth.get() || '') + '</div>' +
      '<button id="logout-btn">退出登录</button></div>';
    $('#logout-btn').addEventListener('click', function () {
      auth.clear();
      location.href = 'index.html';
    });
  }
  function guard() {
    if (!auth.get()) { location.replace('index.html'); return false; }
    return true;
  }

  /* ============================================================
   * 登录页（AC-013-4）
   * ============================================================ */
  function initLogin() {
    if (auth.get()) { location.replace('memories.html'); return; }
    var form = $('#login-form'), input = $('#key-input'), err = $('#login-err');
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      var key = input.value.trim();
      if (!key) {
        err.style.display = 'block';
        err.textContent = '401 · 请输入管理员 Key（AC-013-4：无 Key 拒绝）';
        return;
      }
      if (key !== D.ADMIN_KEY) {
        err.style.display = 'block';
        err.textContent = '401 · 管理员 Key 无效（AC-013-4：错误 Key 拒绝）';
        return;
      }
      auth.set(key);
      location.href = 'memories.html';
    });
  }

  /* ============================================================
   * 记忆列表页（AC-013-1 / AC-013-2：六维筛选 + 分页 20 条/页）
   * ============================================================ */
  var PAGE_SIZE = 20;
  function initMemories() {
    var f = { ns: '', user: '', agent: '', type: '', tag: '', state: '', page: 1 };

    function uniq(arr) { return arr.filter(function (v, i) { return arr.indexOf(v) === i; }); }
    var users = uniq(D.MEMORIES.map(function (m) { return m.user_id; }));
    var agents = uniq(D.MEMORIES.map(function (m) { return m.agent_id; }));

    function opts(values, allLabel) {
      return '<option value="">' + allLabel + '</option>' + values.map(function (v) {
        return '<option value="' + esc(v) + '">' + esc(v) + '</option>';
      }).join('');
    }
    $('#filter-bar').innerHTML =
      '<div class="f-item"><label>namespace</label><select id="f-ns">' + opts(D.NAMESPACES, '全部') + '</select></div>' +
      '<div class="f-item"><label>user_id</label><select id="f-user">' + opts(users, '全部') + '</select></div>' +
      '<div class="f-item"><label>agent_id</label><select id="f-agent">' + opts(agents, '全部') + '</select></div>' +
      '<div class="f-item"><label>type</label><select id="f-type">' +
        '<option value="">全部</option>' +
        Object.keys(D.TYPE_LABEL).map(function (t) {
          return '<option value="' + t + '">' + esc(D.TYPE_LABEL[t]) + '（' + t + '）</option>';
        }).join('') + '</select></div>' +
      '<div class="f-item"><label>tag（包含匹配）</label><input type="text" id="f-tag" placeholder="如：前端"></div>' +
      '<div class="f-item"><label>state</label><select id="f-state">' + opts(Object.keys(D.STATE_LABEL), '全部') + '</select></div>' +
      '<div class="f-item"><label>&nbsp;</label><button class="btn" id="f-reset">重置</button></div>';

    function filtered() {
      return D.MEMORIES.filter(function (m) {
        if (f.ns && m.namespace !== f.ns) return false;
        if (f.user && m.user_id !== f.user) return false;
        if (f.agent && m.agent_id !== f.agent) return false;
        if (f.type && m.type !== f.type) return false;
        if (f.state && m.state !== f.state) return false;
        if (f.tag && !m.tags.some(function (t) { return t.indexOf(f.tag) >= 0; })) return false;
        return true;
      });
    }

    function render() {
      var rows = filtered();
      var pages = Math.max(1, Math.ceil(rows.length / PAGE_SIZE));
      if (f.page > pages) f.page = pages;
      var slice = rows.slice((f.page - 1) * PAGE_SIZE, f.page * PAGE_SIZE);
      var html =
        '<table class="tbl"><thead><tr>' +
        '<th>memory_id</th><th>内容</th><th>type</th><th>state</th><th>importance</th>' +
        '<th>user / agent</th><th>tags</th><th>last_seen_at</th>' +
        '</tr></thead><tbody>';
      if (!slice.length) {
        html += '<tr><td colspan="8"><div class="empty">无匹配记忆</div></td></tr>';
      }
      slice.forEach(function (m) {
        html += '<tr class="clickable" data-id="' + esc(m.memory_id) + '">' +
          '<td class="mono">' + esc(m.memory_id) + '</td>' +
          '<td class="content-cell" title="' + esc(m.content) + '">' + esc(m.content) + '</td>' +
          '<td>' + typeBadge(m.type) + '</td>' +
          '<td>' + stateBadge(m.state) + '</td>' +
          '<td class="num">' + m.importance.toFixed(2) + '</td>' +
          '<td class="mono" style="font-size:12px">' + esc(m.user_id) + '<br>' + esc(m.agent_id) + '</td>' +
          '<td>' + tagsHtml(m.tags) + '</td>' +
          '<td class="mono" style="font-size:12px">' + fmt(m.last_seen_at) + '</td></tr>';
      });
      html += '</tbody></table>';
      $('#mem-table-wrap').innerHTML = html;

      var pager = '<span class="info">共 ' + rows.length + ' 条 · 每页 ' + PAGE_SIZE + ' 条 · 第 ' + f.page + '/' + pages + ' 页（AC-013-2）</span>';
      pager += '<button data-p="prev"' + (f.page <= 1 ? ' disabled' : '') + '>上一页</button>';
      for (var p = 1; p <= pages; p++) {
        pager += '<button data-p="' + p + '"' + (p === f.page ? ' class="cur"' : '') + '>' + p + '</button>';
      }
      pager += '<button data-p="next"' + (f.page >= pages ? ' disabled' : '') + '>下一页</button>';
      $('#pager').innerHTML = pager;

      Array.prototype.forEach.call($('#mem-table-wrap').querySelectorAll('tr.clickable'), function (tr) {
        tr.addEventListener('click', function () {
          location.href = 'memory-detail.html?id=' + encodeURIComponent(tr.getAttribute('data-id'));
        });
      });
      Array.prototype.forEach.call($('#pager').querySelectorAll('button'), function (b) {
        b.addEventListener('click', function () {
          var v = b.getAttribute('data-p');
          if (v === 'prev') f.page--;
          else if (v === 'next') f.page++;
          else f.page = parseInt(v, 10);
          render();
        });
      });
    }

    ['ns', 'user', 'agent', 'type', 'state'].forEach(function (k) {
      $('#f-' + k).addEventListener('change', function () { f[k] = this.value; f.page = 1; render(); });
    });
    $('#f-tag').addEventListener('input', function () { f.tag = this.value.trim(); f.page = 1; render(); });
    $('#f-reset').addEventListener('click', function () {
      f = { ns: '', user: '', agent: '', type: '', tag: '', state: '', page: 1 };
      ['ns', 'user', 'agent', 'type', 'state'].forEach(function (k) { $('#f-' + k).value = ''; });
      $('#f-tag').value = '';
      render();
    });
    render();
  }

  /* ============================================================
   * 记忆详情页（2.1 全字段；编辑白名单 content/importance/tags，AC-014-2）
   * ============================================================ */
  function initDetail() {
    var id = param('id');
    var m = D.byId(id);
    var root = $('#detail-root');
    if (!m) {
      root.innerHTML = '<div class="card"><div class="err-404">404 · 记忆不存在：' + esc(id || '(未传 id)') + '</div>' +
        '<div class="btn-row"><a class="btn" href="memories.html">返回列表</a></div></div>';
      return;
    }
    $('#crumb').innerHTML = '<a href="memories.html">记忆列表</a> / ' + esc(m.memory_id);

    var conflictHtml = '';
    if (m.conflict_ref) {
      var parts = [];
      if (m.conflict_ref.supersedes) {
        parts.push('替换了 <a href="memory-detail.html?id=' + esc(m.conflict_ref.supersedes) + '" class="mono">' + esc(m.conflict_ref.supersedes) + '</a>');
      }
      if (m.conflict_ref.superseded_by) {
        parts.push('被 <a href="memory-detail.html?id=' + esc(m.conflict_ref.superseded_by) + '" class="mono">' + esc(m.conflict_ref.superseded_by) + '</a> 替换');
      }
      conflictHtml =
        '<div class="card"><h2>冲突链引用 conflict_ref</h2><p>' + parts.join('；') + '</p>' +
        '<div class="btn-row"><a class="btn primary" href="conflicts.html?memory=' + esc(m.memory_id) + '">查看冲突链时间线</a></div></div>';
    }

    var historyHtml = '';
    if (m.content_history.length) {
      historyHtml =
        '<div class="card"><h2>content_history<span class="hint">历次合并保留的旧内容，不得覆盖（REQ-004 / AC-004-2）</span></h2>' +
        m.content_history.map(function (h, i) {
          return '<div class="history-item"><span class="mono" style="color:#9aa7ba">v' + (i + 1) + '</span>　' + esc(h) + '</div>';
        }).join('') + '</div>';
    }

    var src = m.source_ref;
    var srcHtml =
      '<div class="card"><h2>来源引用 source_ref</h2>' +
      '<dl class="kv">' +
      '<dt>session_id</dt><dd class="mono">' + esc(src.session_id) + '</dd>' +
      '<dt>message_locator</dt><dd class="mono">' + esc(src.message_locator) + '</dd>' +
      '<dt>resolvable</dt><dd>' + (src.resolvable
        ? '<span class="badge st-active">true · 保留期内可解析</span>'
        : '<span class="badge st-superseded">false · 原文已过期</span>') + '</dd>' +
      '<dt>expired_at</dt><dd class="mono">' + (src.expired_at ? fmt(src.expired_at) : '<span class="null-val">—</span>') + '</dd>' +
      '<dt>source_task_id</dt><dd class="mono"><a href="task-query.html?task_id=' + esc(m.source_task_id) + '">' + esc(m.source_task_id) + '</a></dd>' +
      '</dl>' +
      '<div class="btn-row"><a class="btn primary" href="source.html?id=' + esc(m.memory_id) + '">查看溯源视图</a></div></div>';

    var actionBtns = '';
    if (m.state === 'superseded' || m.state === 'archived') {
      actionBtns += '<button class="btn" id="restore-btn">恢复为 active</button>';
    }
    if (m.state === 'deleted') {
      actionBtns += '<button class="btn" disabled title="deleted 不可恢复（AC-007-4）">恢复（deleted 不可恢复）</button>';
    }
    if (m.state !== 'deleted') {
      actionBtns += '<button class="btn danger" id="delete-btn">删除（软删）</button>';
    }

    root.innerHTML =
      '<div class="card"><h2>基本信息<span class="hint">需求文档 2.1 全字段</span></h2>' +
      '<dl class="kv">' +
      '<dt>memory_id</dt><dd class="mono">' + esc(m.memory_id) + '</dd>' +
      '<dt>namespace</dt><dd class="mono">' + esc(m.namespace) + '</dd>' +
      '<dt>user_id / agent_id</dt><dd class="mono">' + esc(m.user_id) + ' / ' + esc(m.agent_id) + '</dd>' +
      '<dt>type</dt><dd>' + typeBadge(m.type) + ' <span class="mono" style="color:#9aa7ba">' + esc(m.type) + '</span></dd>' +
      '<dt>state</dt><dd>' + stateBadge(m.state) + '</dd>' +
      '<dt>importance</dt><dd class="num">' + m.importance.toFixed(2) + '　<span style="color:#9aa7ba;font-size:12px">[0,1]</span></dd>' +
      '<dt>tags</dt><dd>' + tagsHtml(m.tags) + '</dd>' +
      '<dt>created_at</dt><dd class="mono">' + fmt(m.created_at) + '</dd>' +
      '<dt>last_seen_at</dt><dd class="mono">' + fmt(m.last_seen_at) + '</dd>' +
      '</dl>' +
      '<div class="btn-row">' + actionBtns + '</div>' +
      '<div class="note">删除为软删（state → deleted，保留期 7 天后物理删除，AC-009-3）；恢复仅覆盖 superseded / archived（AC-007-3）。原型中点击仅提示，不持久化。</div>' +
      '</div>' +

      '<div class="card"><h2>当前内容 content' +
      '<button class="btn sm" id="edit-toggle" style="float:right">编辑</button></h2>' +
      '<div class="content-box" id="content-view">' + esc(m.content) + '</div>' +
      '<div class="edit-form" id="edit-form">' +
      '<div class="f-row"><label>content</label><textarea id="e-content">' + esc(m.content) + '</textarea></div>' +
      '<div class="f-row"><label>importance（0~1）</label><input type="number" id="e-imp" min="0" max="1" step="0.01" value="' + m.importance + '"></div>' +
      '<div class="f-row"><label>tags（英文逗号分隔）</label><input type="text" id="e-tags" value="' + esc(m.tags.join(',')) + '"></div>' +
      '<div class="btn-row"><button class="btn primary" id="save-btn">保存</button>' +
      '<button class="btn" id="cancel-btn">取消</button></div>' +
      '<div class="note">编辑白名单仅 content / importance / tags 三类字段，不得改变 state（AC-014-2）。原型保存仅提示，不持久化。</div>' +
      '</div></div>' +

      historyHtml + conflictHtml + srcHtml;

    $('#edit-toggle').addEventListener('click', function () {
      $('#edit-form').classList.toggle('open');
    });
    $('#cancel-btn').addEventListener('click', function () {
      $('#edit-form').classList.remove('open');
    });
    $('#save-btn').addEventListener('click', function () {
      var imp = parseFloat($('#e-imp').value);
      if (isNaN(imp) || imp < 0 || imp > 1) { toast('importance 必须在 [0,1] 区间', 'warn'); return; }
      if (!$('#e-content').value.trim()) { toast('content 不能为空', 'warn'); return; }
      toast('原型演示：编辑已提交（content / importance / tags），不做真实持久化。state 保持不变（AC-014-2）。', 'success');
      $('#edit-form').classList.remove('open');
    });
    var del = $('#delete-btn');
    if (del) del.addEventListener('click', function () {
      confirmModal('确认删除该记忆？', '删除为软删：state → deleted，默认检索立即不可见；保留期 7 天后物理删除（AC-009-3）。原型中仅提示，不持久化。', function () {
        toast('原型演示：已触发软删 ' + m.memory_id + '（state → deleted），不做真实持久化。', 'success');
      });
    });
    var rst = $('#restore-btn');
    if (rst) rst.addEventListener('click', function () {
      toast('原型演示：恢复动作 ' + m.state + ' → active（AC-007-3），不做真实持久化。', 'success');
    });
  }

  /* ============================================================
   * 溯源视图（AC-013-3 / AC-024-3 / AC-024-4）
   * ============================================================ */
  function initSource() {
    var id = param('id');
    var m = D.byId(id);
    var root = $('#source-root');
    if (!m) {
      root.innerHTML = '<div class="card"><div class="err-404">404 · 记忆不存在：' + esc(id || '(未传 id)') + '</div>' +
        '<div class="btn-row"><a class="btn" href="memories.html">返回列表</a></div></div>';
      return;
    }
    $('#crumb').innerHTML = '<a href="memories.html">记忆列表</a> / <a href="memory-detail.html?id=' + esc(m.memory_id) + '">' + esc(m.memory_id) + '</a> / 溯源';
    var src = m.source_ref;
    var task = D.taskById(m.source_task_id);

    var head =
      '<div class="card"><h2>记忆条目</h2>' +
      '<dl class="kv">' +
      '<dt>memory_id</dt><dd class="mono"><a href="memory-detail.html?id=' + esc(m.memory_id) + '">' + esc(m.memory_id) + '</a></dd>' +
      '<dt>content</dt><dd>' + esc(m.content) + '</dd>' +
      '<dt>source_task_id</dt><dd class="mono"><a href="task-query.html?task_id=' + esc(m.source_task_id) + '">' + esc(m.source_task_id) + '</a></dd>' +
      '</dl></div>';

    var refTable =
      '<div class="card"><h2>source_ref 引用信息<span class="hint">过期后引用信息仍保留（AC-024-3）</span></h2>' +
      '<dl class="kv">' +
      '<dt>session_id</dt><dd class="mono">' + esc(src.session_id) + '</dd>' +
      '<dt>message_locator</dt><dd class="mono">' + esc(src.message_locator) + '</dd>' +
      '<dt>resolvable</dt><dd>' + (src.resolvable
        ? '<span class="badge st-active">true</span>'
        : '<span class="badge st-superseded">false</span>') + '</dd>' +
      '<dt>expired_at</dt><dd class="mono">' + (src.expired_at ? fmt(src.expired_at) : '<span class="null-val">—</span>') + '</dd>' +
      '</dl></div>';

    var body;
    if (!src.resolvable) {
      /* 过期：只展示标记与引用信息，绝不展示原文内容（AC-013-3 / AC-024-4） */
      body =
        '<div class="card">' +
        '<div class="expired-banner"><b>⚠ 原文已过期</b>（resolvable = false，expired_at = ' + fmt(src.expired_at) + '）<br>' +
        '原文保留期已满并物理清理；仅保留会话 ID 与消息定位等引用信息，不展示任何原文内容。</div>' +
        '<div class="note">取文路径「记忆 → source_task_id → 任务 messages 原文」中，任务记录永久保留，messages 原文已按 retain_until 清理（REQ-024 / AC-024-6）。</div>' +
        '</div>';
    } else {
      var msgs = D.TASK_MESSAGES[m.source_task_id];
      var chatHtml = '';
      if (msgs) {
        chatHtml = '<h2 class="section-gap">来源会话原文<span class="hint">高亮为 source_ref 记载的原文片段</span></h2><div class="chat">' +
          msgs.map(function (msg) {
            var text = esc(msg.text);
            if (src.snippet && msg.text.indexOf(src.snippet) >= 0) {
              text = esc(msg.text).replace(esc(src.snippet), '<mark>' + esc(src.snippet) + '</mark>');
            }
            return '<div class="msg ' + esc(msg.role) + '"><div class="who">' + (msg.role === 'user' ? '用户' : 'Agent') + '</div>' + text + '</div>';
          }).join('') + '</div>';
      } else {
        chatHtml = '<div class="note">完整会话原文未收录于本原型 mock，以下展示 source_ref 记载的原文片段。</div>';
      }
      body =
        '<div class="card"><h2>原文片段<span class="hint">保留期内 resolvable = true，可解析回原文（AC-003-4）</span></h2>' +
        '<div class="quote">「' + esc(src.snippet) + '」</div>' +
        '<div class="note mono">定位：' + esc(src.session_id) + ' · ' + esc(src.message_locator) + '</div>' +
        chatHtml + '</div>';
    }

    root.innerHTML = head + refTable + body +
      '<div class="btn-row"><a class="btn" href="memory-detail.html?id=' + esc(m.memory_id) + '">返回详情</a>' +
      '<a class="btn" href="memories.html">返回列表</a></div>';
  }

  /* ============================================================
   * 冲突链审查视图（AC-013-5 / AC-006-2：四要素 + 时间线）
   * ============================================================ */
  function initConflicts() {
    var chainId = param('chain');
    var memId = param('memory');
    var chain = null;
    if (chainId) chain = D.CHAINS.filter(function (c) { return c.chain_id === chainId; })[0];
    if (!chain && memId) {
      chain = D.CHAINS.filter(function (c) { return c.nodes.indexOf(memId) >= 0; })[0];
    }
    if (!chain) chain = D.CHAINS[0];

    function renderList() {
      $('#chain-list').innerHTML = D.CHAINS.map(function (c) {
        return '<div class="chain-item' + (c.chain_id === chain.chain_id ? ' cur' : '') + '" data-c="' + c.chain_id + '">' +
          '<div class="c-id mono">' + esc(c.chain_id) + ' · ' + c.records.length + ' 次裁决</div>' +
          '<div>' + esc(c.topic) + '</div></div>';
      }).join('');
      Array.prototype.forEach.call($('#chain-list').querySelectorAll('.chain-item'), function (el) {
        el.addEventListener('click', function () {
          chain = D.CHAINS.filter(function (c) { return c.chain_id === el.getAttribute('data-c'); })[0];
          renderList(); renderChain();
        });
      });
    }

    function renderChain() {
      var nodes = chain.nodes.map(D.byId);
      var records = chain.records.map(D.recordById);

      /* 链式摘要：旧 → 新 */
      var summary = '<div class="chain-summary">' + nodes.map(function (n, i) {
        var chip = '<span class="node-chip' + (i === nodes.length - 1 ? ' final' : '') + '" data-id="' + esc(n.memory_id) + '">' +
          '<span class="mono">' + esc(n.memory_id) + '</span> ' + stateBadge(n.state) + '</span>';
        return chip + (i < nodes.length - 1 ? '<span class="arr">→ 被替换 →</span>' : '');
      }).join('') + '</div>';

      /* 时间线：最早在上，逐次裁决向下，最新记忆在底部 */
      var tl = '<div class="timeline">';
      nodes.forEach(function (n, i) {
        tl += '<div class="tl-node is-' + esc(n.state) + '">' +
          '<div class="card" data-id="' + esc(n.memory_id) + '">' +
          '<div class="n-head"><span class="mono" style="font-weight:700">' + esc(n.memory_id) + '</span>' +
          stateBadge(n.state) + typeBadge(n.type) +
          '<span style="font-size:12px;color:#9aa7ba">importance ' + n.importance.toFixed(2) + '</span></div>' +
          '<div class="n-content">' + esc(n.content) + '</div>' +
          '<div class="n-meta">创建：' + fmt(n.created_at) + ' · ' + esc(n.user_id) + ' / ' + esc(n.agent_id) +
          '　<span style="color:#4f7cff">点击查看详情 →</span></div>' +
          '</div></div>';
        if (i < records.length) {
          var r = records[i];
          tl += '<div class="tl-verdict"><div class="verdict-box">' +
            '<div class="v-title">⇣ 冲突裁决：' + esc(r.old_id) + ' 被 ' + esc(r.new_id) + ' 替换（' + esc(r.record_id) + '）</div>' +
            '<div class="v-basis">裁决依据 source_ref：「' + esc(r.basis_source_ref.snippet) + '」' +
            ' <span class="mono" style="font-size:12px">（' + esc(r.basis_source_ref.session_id) + ' · ' + esc(r.basis_source_ref.message_locator) + '）</span></div>' +
            '<div class="v-meta">裁决时间：' + fmt(r.decided_at) + ' · 全自动裁决，无人工确认（REQ-006） · ' +
            '<a href="source.html?id=' + esc(r.new_id) + '">查看依据原文</a></div>' +
            '</div></div>';
        }
      });
      tl += '</div>';

      /* 四要素明细表（AC-006-2 / AC-013-5 的显式对照） */
      var tbl = '<div class="card section-gap"><h2>冲突链记录四要素<span class="hint">新记忆 ID / 旧记忆 ID / 裁决依据 source_ref / 裁决时间，缺一即不合格（2.2）</span></h2>' +
        '<table class="tbl"><thead><tr><th>记录</th><th>新记忆 ID</th><th>旧记忆 ID</th><th>裁决依据 source_ref</th><th>裁决时间</th></tr></thead><tbody>' +
        records.map(function (r) {
          return '<tr><td class="mono">' + esc(r.record_id) + '</td>' +
            '<td class="mono"><a href="memory-detail.html?id=' + esc(r.new_id) + '">' + esc(r.new_id) + '</a></td>' +
            '<td class="mono"><a href="memory-detail.html?id=' + esc(r.old_id) + '">' + esc(r.old_id) + '</a></td>' +
            '<td style="font-size:12px">「' + esc(r.basis_source_ref.snippet) + '」<br><span class="mono" style="color:#9aa7ba">' +
              esc(r.basis_source_ref.session_id) + ' · ' + esc(r.basis_source_ref.message_locator) + '</span></td>' +
            '<td class="mono" style="font-size:12px">' + fmt(r.decided_at) + '</td></tr>';
        }).join('') + '</tbody></table></div>';

      $('#chain-view').innerHTML =
        '<div class="card"><h2>' + esc(chain.topic) + '<span class="hint mono">' + esc(chain.chain_id) + '</span></h2>' +
        summary + tl + '</div>' + tbl;

      Array.prototype.forEach.call($('#chain-view').querySelectorAll('[data-id]'), function (el) {
        el.addEventListener('click', function (e) {
          if (e.target.tagName === 'A') return;
          location.href = 'memory-detail.html?id=' + encodeURIComponent(el.getAttribute('data-id'));
        });
      });
    }

    renderList(); renderChain();
  }

  /* ============================================================
   * 失败任务列表 + 重跑（AC-013-1 / AC-005-4 / AC-005-5）
   * ============================================================ */
  function initFailed() {
    function render() {
      var failed = D.TASKS.filter(function (t) { return t.status === 'failed'; });
      var html = '<table class="tbl"><thead><tr>' +
        '<th>task_id</th><th>status</th><th>retry_count</th><th>error_type</th><th>last_error_at</th>' +
        '<th>原文保留至（retain_until）</th><th>操作</th></tr></thead><tbody>';
      if (!failed.length) html += '<tr><td colspan="7"><div class="empty">当前无 failed 任务（重跑后的任务已回退 pending，刷新页面可还原 mock）</div></td></tr>';
      failed.forEach(function (t) {
        html += '<tr><td class="mono"><a href="task-query.html?task_id=' + esc(t.task_id) + '">' + esc(t.task_id) + '</a></td>' +
          '<td>' + stateBadge(t.status) + '</td>' +
          '<td class="num">' + t.retry_count + '</td>' +
          '<td>' + esc(t.error_type || '—') + '</td>' +
          '<td class="mono" style="font-size:12px">' + fmt(t.last_error_at) + '</td>' +
          '<td class="mono" style="font-size:12px">' + fmt(t.retain_until) + '</td>' +
          '<td><button class="btn sm primary" data-rerun="' + esc(t.task_id) + '">重跑</button></td></tr>';
      });
      html += '</tbody></table>';
      $('#failed-wrap').innerHTML = html;

      Array.prototype.forEach.call($('#failed-wrap').querySelectorAll('[data-rerun]'), function (b) {
        b.addEventListener('click', function () {
          var t = D.taskById(b.getAttribute('data-rerun'));
          confirmModal('重跑任务 ' + t.task_id + '？', '重跑后任务回退 pending 重新入队（failed → pending，2.4 状态机）。failed 任务原文保留 7 天供重跑（AC-005-5）。原型中仅内存态变更 + 提示，刷新后还原。', function () {
            t.status = 'pending';
            t.next_retry_at = null;
            render();
            toast('原型演示：重跑已触发，' + t.task_id + ' 已回退 pending（AC-005-4）。不做真实持久化，刷新后还原。', 'success');
          });
        });
      });
    }
    render();
  }

  /* ============================================================
   * 任务状态查询页（REQ-026：7 字段；AC-026-1 / AC-026-2）
   * ============================================================ */
  var QUERY_FIELDS = [
    ['status', '状态'],
    ['retry_count', '已重试次数'],
    ['next_retry_at', '下次重试时间'],
    ['error_type', '错误类型'],
    ['created_at', '受理时间'],
    ['lease_expires_at', '租约截止时间'],
    ['last_error_at', '最近一次失败时刻']
  ];
  function initQuery() {
    var input = $('#task-input');
    function doQuery(id) {
      input.value = id;
      var t = D.taskById(id);
      var out = $('#query-result');
      if (!t) {
        out.innerHTML = '<div class="card"><div class="err-404">404 · 任务不存在：' + esc(id) + '（AC-026-2：查询不存在 task_id 返回 404）</div></div>';
        return;
      }
      var rows = QUERY_FIELDS.map(function (f) {
        var v = t[f[0]];
        var val;
        if (f[0] === 'status') val = stateBadge(v);
        else if (f[0] === 'retry_count') val = '<span class="num">' + v + '</span> <span style="color:#9aa7ba;font-size:12px">（上限 5，默认值可配置）</span>';
        else if (v === null || v === undefined) val = '<span class="null-val">—（空）</span>';
        else val = '<span class="mono">' + esc(fmt(v)) + '</span>';
        return '<dt>' + f[1] + ' <span class="mono" style="color:#9aa7ba">' + f[0] + '</span></dt><dd>' + val + '</dd>';
      }).join('');
      out.innerHTML =
        '<div class="card"><h2>查询结果<span class="hint mono">' + esc(t.task_id) + '</span></h2>' +
        '<dl class="kv">' + rows + '</dl>' +
        '<div class="note">以上 7 字段即 REQ-026 任务状态查询接口返回面（AC-026-1）；AC-005-2 的失败时刻（last_error_at）与 AC-005-6 的租约到期（lease_expires_at）均可经由本接口判定。' +
        '隔离维度：' + esc(t.namespace) + ' / ' + esc(t.user_id) + ' / ' + esc(t.agent_id) + '（调用方 Key 仅可查本 namespace，AC-026-3）。</div></div>';
    }
    $('#query-btn').addEventListener('click', function () {
      var id = input.value.trim();
      if (!id) { toast('请输入 task_id', 'warn'); return; }
      doQuery(id);
    });
    input.addEventListener('keydown', function (e) {
      if (e.key === 'Enter') { e.preventDefault(); $('#query-btn').click(); }
    });
    Array.prototype.forEach.call(document.querySelectorAll('[data-sample]'), function (a) {
      a.addEventListener('click', function () { doQuery(a.getAttribute('data-sample')); });
    });
    var pre = param('task_id');
    if (pre) doQuery(pre);
  }

  /* ---------- 启动分发 ---------- */
  document.addEventListener('DOMContentLoaded', function () {
    var page = document.body.getAttribute('data-page');
    if (page === 'login') { initLogin(); return; }
    if (!guard()) return;
    var navKey = { memories: 'memories', detail: 'memories', source: 'memories',
                   conflicts: 'conflicts', failed: 'failed', query: 'query' }[page];
    renderNav(navKey);
    if (page === 'memories') initMemories();
    else if (page === 'detail') initDetail();
    else if (page === 'source') initSource();
    else if (page === 'conflicts') initConflicts();
    else if (page === 'failed') initFailed();
    else if (page === 'query') initQuery();
  });
})();
