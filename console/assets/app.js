/* ============================================================
 * MemServe 开发者控制台 —— 真实 API 交互逻辑（T4.1，自原型迁移）
 * 普通 <script> 加载（非 ES module），纯静态、无构建链、无 CDN
 * 数据源：真实管理员 API（相对路径，同源）；mock-data.js 已删除
 * 安全边界（T3.8/T4.1 任务 §三）：
 *   - Key 仅存 sessionStorage（禁持久化存储残留）
 *   - 每请求带 Authorization: Bearer <key>；Key 不出现在任何 URL 参数
 *   - 收到 401 立即清空 sessionStorage 并跳回登录页
 *   - 侧栏 Key 脱敏展示（不回显完整 Key，api_rules §6.9 精神）
 * 每页三态：加载态 / 空态 / 错误态（错误展示后端 code + message，不吞错）
 * ============================================================ */

(function () {
  'use strict';

  /* ---------- 契约常量（枚举来自 openapi.yaml，非 mock 数据） ---------- */
  var TYPE_LABEL = {
    preference_identity: '身份/偏好',
    project_context: '项目背景',
    conversation_conclusion: '对话结论'
  };
  var STATE_LABEL = { active: 'active', superseded: 'superseded', archived: 'archived', deleted: 'deleted' };

  /* ---------- 工具 ---------- */
  function $(sel, root) { return (root || document).querySelector(sel); }
  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  /* API 时间戳为 Unix 毫秒（03 §2 口径）→ 本地时间展示 */
  function fmt(ms) {
    if (ms === null || ms === undefined || ms === '') return '—';
    var d = new Date(Number(ms));
    if (isNaN(d.getTime())) return esc(ms);
    function p(n) { return n < 10 ? '0' + n : '' + n; }
    return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) +
      ' ' + p(d.getHours()) + ':' + p(d.getMinutes());
  }
  function param(name) { return new URLSearchParams(location.search).get(name); }
  function typeBadge(t) {
    return '<span class="badge tp-' + esc(t) + '">' + esc(TYPE_LABEL[t] || t) + '</span>';
  }
  function stateBadge(s) {
    return '<span class="badge st-' + esc(s) + '">' + esc(STATE_LABEL[s] || s) + '</span>';
  }
  function tagsHtml(tags) {
    if (!tags || !tags.length) return '<span class="null-val">—</span>';
    return tags.map(function (t) { return '<span class="tag-chip">' + esc(t) + '</span>'; }).join('');
  }
  function loading(el) { el.innerHTML = '<div class="empty">加载中…</div>'; }
  /* 错误态：展示后端 status + code + message（唯一排查线索，不吞错） */
  function errBox(e) {
    return '<div class="err-404">' + esc(e.status || '网络错误') + ' · ' + esc(e.code || 'network') +
      ' · ' + esc(e.message || '请求失败，请检查服务是否运行') + '</div>';
  }

  /* ---------- Toast / 确认弹窗（原型交互保留） ---------- */
  function toast(msg, kind) {
    var root = $('#toast-root');
    if (!root) { root = document.createElement('div'); root.id = 'toast-root'; document.body.appendChild(root); }
    var t = document.createElement('div');
    t.className = 'toast' + (kind ? ' ' + kind : '');
    t.textContent = msg;
    root.appendChild(t);
    setTimeout(function () { t.remove(); }, 4200);
  }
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

  /* ---------- 登录态：仅 sessionStorage（禁持久化存储） ---------- */
  var auth = {
    get: function () { try { return sessionStorage.getItem('ms_admin_key'); } catch (e) { return null; } },
    set: function (k) { try { sessionStorage.setItem('ms_admin_key', k); } catch (e) { /* 忽略 */ } },
    clear: function () { try { sessionStorage.removeItem('ms_admin_key'); } catch (e) { /* 忽略 */ } }
  };

  /* ---------- API 层：相对路径 + Bearer + 统一错误转换 ---------- */
  function api(method, path, body, keyOverride) {
    var key = keyOverride || auth.get();
    var headers = { 'Authorization': 'Bearer ' + key };
    var opts = { method: method, headers: headers };
    if (body !== undefined && body !== null) {
      headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(body);
    }
    return fetch(path, opts).then(function (resp) {
      return resp.json().catch(function () { return {}; }).then(function (data) {
        if (resp.status === 401) {
          /* Key 失效/被停用：立即清空并跳回登录页（任务 §三） */
          auth.clear();
          location.replace('index.html');
          throw { status: 401, code: (data.error && data.error.code) || 'unauthorized',
                  message: (data.error && data.error.message) || 'Key 无效或已停用' };
        }
        if (!resp.ok) {
          throw { status: resp.status, code: (data.error && data.error.code) || 'unknown',
                  message: (data.error && data.error.message) || ('HTTP ' + resp.status) };
        }
        return data.data;
      });
    }, function () {
      throw { status: 0, code: 'network', message: '网络请求失败：无法连接服务（相对路径 ' + path + '）' };
    });
  }
  function qs(params) {
    var parts = [];
    Object.keys(params).forEach(function (k) {
      var v = params[k];
      if (v !== '' && v !== null && v !== undefined) parts.push(encodeURIComponent(k) + '=' + encodeURIComponent(v));
    });
    return parts.length ? '?' + parts.join('&') : '';
  }

  /* ---------- 共享导航 ---------- */
  var NAV = [
    { href: 'memories.html', key: 'memories', ico: '▤', label: '记忆列表' },
    { href: 'conflicts.html', key: 'conflicts', ico: '⇄', label: '冲突链审查' },
    { href: 'tasks-failed.html', key: 'failed', ico: '⚠', label: '失败任务' },
    { href: 'task-query.html', key: 'query', ico: '⌕', label: '任务查询' }
  ];
  function maskKey(k) { return k ? k.slice(0, 4) + '***（已脱敏）' : ''; }
  function renderNav(active) {
    var side = $('#sidebar');
    if (!side) return;
    var links = NAV.map(function (n) {
      return '<a href="' + n.href + '"' + (n.key === active ? ' class="active"' : '') + '>' +
        '<i class="ico">' + n.ico + '</i>' + esc(n.label) + '</a>';
    }).join('');
    side.innerHTML =
      '<div class="brand"><div class="logo">MemServe</div><div class="sub">开发者控制台</div></div>' +
      '<nav class="nav">' + links + '</nav>' +
      '<div class="sidebar-foot"><div class="key-chip mono">管理员 Key：' + esc(maskKey(auth.get())) + '</div>' +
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
   * 登录页（AC-013-4）：调 /admin/whoami 真实校验，成功才进入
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
      err.style.display = 'none';
      api('GET', '/admin/whoami', null, key).then(function () {
        auth.set(key);
        location.href = 'memories.html';
      }).catch(function (e) {
        if (e.status === 401) {
          err.style.display = 'block';
          err.textContent = '401 · ' + esc(e.code) + ' · ' + esc(e.message) + '（AC-013-4：错误 Key 拒绝）';
        } else {
          err.style.display = 'block';
          err.textContent = (e.status || '网络错误') + ' · ' + esc(e.code) + ' · ' + esc(e.message);
        }
      });
    });
  }

  /* ============================================================
   * 记忆列表页（AC-013-1 / AC-013-2）：GET /admin/memories 六维筛选 + 服务端分页
   * ============================================================ */
  var PAGE_SIZE = 20;
  function initMemories() {
    var f = { ns: '', user: '', agent: '', type: '', tag: '', state: '', page: 1 };
    var wrap = $('#mem-table-wrap'), pager = $('#pager');

    /* namespace 候选来自 /admin/namespaces（真实部署声明）；
       user/agent 无 distinct 枚举端点 → 文本输入精确匹配（SQL 下推，代码地图 §0 记录） */
    api('GET', '/admin/namespaces').then(function (data) {
      var nsOpts = '<option value="">全部</option>' + data.namespaces.map(function (n) {
        return '<option value="' + esc(n) + '">' + esc(n) + '</option>';
      }).join('');
      $('#filter-bar').innerHTML =
        '<div class="f-item"><label>namespace</label><select id="f-ns">' + nsOpts + '</select></div>' +
        '<div class="f-item"><label>user_id（精确）</label><input type="text" id="f-user" placeholder="如 u_alice"></div>' +
        '<div class="f-item"><label>agent_id（精确）</label><input type="text" id="f-agent" placeholder="如 agent-coder"></div>' +
        '<div class="f-item"><label>type</label><select id="f-type">' +
          '<option value="">全部</option>' +
          Object.keys(TYPE_LABEL).map(function (t) {
            return '<option value="' + t + '">' + esc(TYPE_LABEL[t]) + '（' + t + '）</option>';
          }).join('') + '</select></div>' +
        '<div class="f-item"><label>tag（精确匹配）</label><input type="text" id="f-tag" placeholder="如：前端"></div>' +
        '<div class="f-item"><label>state</label><select id="f-state">' +
          '<option value="">全部</option>' +
          Object.keys(STATE_LABEL).map(function (s) { return '<option value="' + s + '">' + s + '</option>'; }).join('') +
          '</select></div>' +
        '<div class="f-item"><label>&nbsp;</label><button class="btn" id="f-reset">重置</button></div>';
      bindFilters();
      fetchList();
    }).catch(function (e) {
      $('#filter-bar').innerHTML = errBox(e);
    });

    function fetchList() {
      loading(wrap);
      pager.innerHTML = '';
      api('GET', '/admin/memories' + qs({
        namespace: f.ns, user_id: f.user, agent_id: f.agent, type: f.type,
        tag: f.tag, state: f.state, page: f.page, page_size: PAGE_SIZE
      })).then(function (data) {
        render(data.items, data.pagination);
      }).catch(function (e) {
        wrap.innerHTML = errBox(e);
      });
    }

    function render(items, pg) {
      var pages = Math.max(1, Math.ceil(pg.total / pg.page_size));
      var html =
        '<table class="tbl"><thead><tr>' +
        '<th>memory_id</th><th>内容</th><th>type</th><th>state</th><th>importance</th>' +
        '<th>user / agent</th><th>tags</th><th>last_seen_at</th>' +
        '</tr></thead><tbody>';
      if (!items.length) {
        html += '<tr><td colspan="8"><div class="empty">无匹配记忆</div></td></tr>';
      }
      items.forEach(function (m) {
        html += '<tr class="clickable" data-id="' + esc(m.memory_id) + '">' +
          '<td class="mono">' + esc(m.memory_id) + '</td>' +
          '<td class="content-cell" title="' + esc(m.content) + '">' + esc(m.content) + '</td>' +
          '<td>' + typeBadge(m.type) + '</td>' +
          '<td>' + stateBadge(m.state) + '</td>' +
          '<td class="num">' + Number(m.importance).toFixed(2) + '</td>' +
          '<td class="mono" style="font-size:12px">' + esc(m.user_id) + '<br>' + esc(m.agent_id) + '</td>' +
          '<td>' + tagsHtml(m.tags) + '</td>' +
          '<td class="mono" style="font-size:12px">' + fmt(m.last_seen_at) + '</td></tr>';
      });
      html += '</tbody></table>';
      wrap.innerHTML = html;

      var phtml = '<span class="info">共 ' + pg.total + ' 条 · 每页 ' + pg.page_size + ' 条 · 第 ' + pg.page + '/' + pages + ' 页（AC-013-2）</span>';
      phtml += '<button data-p="prev"' + (pg.page <= 1 ? ' disabled' : '') + '>上一页</button>';
      for (var p = 1; p <= pages && p <= 20; p++) {
        phtml += '<button data-p="' + p + '"' + (p === pg.page ? ' class="cur"' : '') + '>' + p + '</button>';
      }
      phtml += '<button data-p="next"' + (pg.page >= pages ? ' disabled' : '') + '>下一页</button>';
      pager.innerHTML = phtml;

      Array.prototype.forEach.call(wrap.querySelectorAll('tr.clickable'), function (tr) {
        tr.addEventListener('click', function () {
          location.href = 'memory-detail.html?id=' + encodeURIComponent(tr.getAttribute('data-id'));
        });
      });
      Array.prototype.forEach.call(pager.querySelectorAll('button'), function (b) {
        b.addEventListener('click', function () {
          var v = b.getAttribute('data-p');
          if (v === 'prev') f.page--;
          else if (v === 'next') f.page++;
          else f.page = parseInt(v, 10);
          fetchList();
        });
      });
    }

    function bindFilters() {
      ['ns', 'type', 'state'].forEach(function (k) {
        $('#f-' + k).addEventListener('change', function () { f[k] = this.value; f.page = 1; fetchList(); });
      });
      ['user', 'agent', 'tag'].forEach(function (k) {
        var timer = null;
        $('#f-' + k).addEventListener('input', function () {
          var v = this.value.trim();
          clearTimeout(timer);
          timer = setTimeout(function () { f[k] = v; f.page = 1; fetchList(); }, 350);
        });
      });
      $('#f-reset').addEventListener('click', function () {
        f = { ns: '', user: '', agent: '', type: '', tag: '', state: '', page: 1 };
        ['ns', 'type', 'state'].forEach(function (k) { $('#f-' + k).value = ''; });
        ['user', 'agent', 'tag'].forEach(function (k) { $('#f-' + k).value = ''; });
        fetchList();
      });
    }
  }

  /* ============================================================
   * 记忆详情页：GET /admin/memories/{id}（16 字段）
   * 编辑 PATCH（白名单在 M10）/ 删除 DELETE / 恢复 POST restore
   * ============================================================ */
  function initDetail() {
    var id = param('id');
    var root = $('#detail-root');
    if (!id) {
      root.innerHTML = '<div class="card"><div class="err-404">400 · 未传 id 参数</div>' +
        '<div class="btn-row"><a class="btn" href="memories.html">返回列表</a></div></div>';
      return;
    }
    loading(root);
    api('GET', '/admin/memories/' + encodeURIComponent(id)).then(function (m) {
      renderDetail(m);
    }).catch(function (e) {
      root.innerHTML = '<div class="card">' + errBox(e) +
        '<div class="btn-row"><a class="btn" href="memories.html">返回列表</a></div></div>';
    });

    function renderDetail(m) {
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
      if (m.content_history && m.content_history.length) {
        historyHtml =
          '<div class="card"><h2>content_history<span class="hint">历次合并保留的旧内容，不得覆盖（REQ-004 / AC-004-2）</span></h2>' +
          m.content_history.map(function (h, i) {
            return '<div class="history-item"><span class="mono" style="color:#9aa7ba">v' + (i + 1) + '</span>　' + esc(h) + '</div>';
          }).join('') + '</div>';
      }
      var src = m.source_ref || {};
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
        '<div class="card"><h2>基本信息<span class="hint">需求文档 2.1 全字段 + state_changed_at（Q3）</span></h2>' +
        '<dl class="kv">' +
        '<dt>memory_id</dt><dd class="mono">' + esc(m.memory_id) + '</dd>' +
        '<dt>namespace</dt><dd class="mono">' + esc(m.namespace) + '</dd>' +
        '<dt>user_id / agent_id</dt><dd class="mono">' + esc(m.user_id) + ' / ' + esc(m.agent_id) + '</dd>' +
        '<dt>type</dt><dd>' + typeBadge(m.type) + ' <span class="mono" style="color:#9aa7ba">' + esc(m.type) + '</span></dd>' +
        '<dt>state</dt><dd>' + stateBadge(m.state) + '</dd>' +
        '<dt>importance</dt><dd class="num">' + Number(m.importance).toFixed(2) + '　<span style="color:#9aa7ba;font-size:12px">[0,1]</span></dd>' +
        '<dt>tags</dt><dd>' + tagsHtml(m.tags) + '</dd>' +
        '<dt>created_at</dt><dd class="mono">' + fmt(m.created_at) + '</dd>' +
        '<dt>last_seen_at</dt><dd class="mono">' + fmt(m.last_seen_at) + '</dd>' +
        '<dt>state_changed_at</dt><dd class="mono">' + fmt(m.state_changed_at) + '</dd>' +
        '</dl>' +
        '<div class="btn-row">' + actionBtns + '</div>' +
        '<div class="note">删除为软删（state → deleted，默认检索立即不可见，保留期 7 天后物理删除，AC-009-3）；恢复仅覆盖 superseded / archived（AC-007-3）。操作真实生效。</div>' +
        '</div>' +

        '<div class="card"><h2>当前内容 content' +
        '<button class="btn sm" id="edit-toggle" style="float:right">编辑</button></h2>' +
        '<div class="content-box" id="content-view">' + esc(m.content) + '</div>' +
        '<div class="edit-form" id="edit-form">' +
        '<div class="f-row"><label>content</label><textarea id="e-content">' + esc(m.content) + '</textarea></div>' +
        '<div class="f-row"><label>importance（0~1）</label><input type="number" id="e-imp" min="0" max="1" step="0.01" value="' + m.importance + '"></div>' +
        '<div class="f-row"><label>tags（英文逗号分隔）</label><input type="text" id="e-tags" value="' + esc((m.tags || []).join(',')) + '"></div>' +
        '<div class="btn-row"><button class="btn primary" id="save-btn">保存</button>' +
        '<button class="btn" id="cancel-btn">取消</button></div>' +
        '<div class="note">编辑白名单仅 content / importance / tags 三类字段，不得改变 state（AC-014-2，服务端 M10 判定）。</div>' +
        '</div></div>' +

        historyHtml + conflictHtml + srcHtml;

      $('#edit-toggle').addEventListener('click', function () { $('#edit-form').classList.toggle('open'); });
      $('#cancel-btn').addEventListener('click', function () { $('#edit-form').classList.remove('open'); });
      $('#save-btn').addEventListener('click', function () {
        var imp = parseFloat($('#e-imp').value);
        if (isNaN(imp) || imp < 0 || imp > 1) { toast('importance 必须在 [0,1] 区间', 'warn'); return; }
        if (!$('#e-content').value.trim()) { toast('content 不能为空', 'warn'); return; }
        var tags = $('#e-tags').value.split(',').map(function (t) { return t.trim(); }).filter(Boolean);
        api('PATCH', '/admin/memories/' + encodeURIComponent(m.memory_id),
            { content: $('#e-content').value, importance: imp, tags: tags }).then(function (updated) {
          toast('编辑已保存（content / importance / tags），state 保持不变（AC-014-2）。', 'success');
          renderDetail(updated);
        }).catch(function (e) {
          toast('编辑失败：' + e.status + ' ' + e.code + ' · ' + e.message, 'warn');
        });
      });
      var del = $('#delete-btn');
      if (del) del.addEventListener('click', function () {
        confirmModal('确认删除该记忆？', '删除为软删：state → deleted，默认检索立即不可见；保留期 7 天后物理删除（AC-009-3）。操作真实生效。', function () {
          api('DELETE', '/admin/memories/' + encodeURIComponent(m.memory_id)).then(function (updated) {
            toast('已软删 ' + updated.memory_id + '（state → deleted，AC-009-3）。', 'success');
            renderDetail(updated);
          }).catch(function (e) {
            toast('删除失败：' + e.status + ' ' + e.code + ' · ' + e.message, 'warn');
          });
        });
      });
      var rst = $('#restore-btn');
      if (rst) rst.addEventListener('click', function () {
        api('POST', '/admin/memories/' + encodeURIComponent(m.memory_id) + '/restore').then(function (updated) {
          toast('已恢复 ' + updated.memory_id + '：' + m.state + ' → active（AC-007-3）。', 'success');
          renderDetail(updated);
        }).catch(function (e) {
          toast('恢复失败：' + e.status + ' ' + e.code + ' · ' + e.message, 'warn');
        });
      });
    }
  }

  /* ============================================================
   * 溯源视图：GET /admin/memories/{id}/source（SourceData）
   * 三分支：可解析 / 已过期（标记+无原文）/ 原文清理但任务仍在
   * ============================================================ */
  function initSource() {
    var id = param('id');
    var root = $('#source-root');
    if (!id) {
      root.innerHTML = '<div class="card"><div class="err-404">400 · 未传 id 参数</div>' +
        '<div class="btn-row"><a class="btn" href="memories.html">返回列表</a></div></div>';
      return;
    }
    loading(root);
    /* source 端点不含记忆 content → 并发取详情（真实数据，代码地图 §0 记录） */
    Promise.all([
      api('GET', '/admin/memories/' + encodeURIComponent(id) + '/source'),
      api('GET', '/admin/memories/' + encodeURIComponent(id))
    ]).then(function (results) {
      renderSource(results[0], results[1]);
    }).catch(function (e) {
      root.innerHTML = '<div class="card">' + errBox(e) +
        '<div class="btn-row"><a class="btn" href="memories.html">返回列表</a></div></div>';
    });

    function renderSource(s, m) {
      var src = s.source_ref || {};
      $('#crumb').innerHTML = '<a href="memories.html">记忆列表</a> / <a href="memory-detail.html?id=' + esc(m.memory_id) + '">' + esc(m.memory_id) + '</a> / 溯源';
      var head =
        '<div class="card"><h2>记忆条目</h2>' +
        '<dl class="kv">' +
        '<dt>memory_id</dt><dd class="mono"><a href="memory-detail.html?id=' + esc(m.memory_id) + '">' + esc(m.memory_id) + '</a></dd>' +
        '<dt>content</dt><dd>' + esc(m.content) + '</dd>' +
        '<dt>source_task_id</dt><dd class="mono"><a href="task-query.html?task_id=' + esc(s.source_task_id) + '">' + esc(s.source_task_id) + '</a></dd>' +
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
        '<dt>任务状态 task_status</dt><dd>' + stateBadge(s.task_status) + '</dd>' +
        '<dt>原文保留至 retain_until</dt><dd class="mono">' + fmt(s.retain_until) + '</dd>' +
        '</dl></div>';

      var body;
      if (s.expired || !src.resolvable) {
        /* 过期/原文清理：只展示标记与引用信息，绝不展示原文（AC-013-3 / AC-024-4） */
        body =
          '<div class="card">' +
          '<div class="expired-banner"><b>⚠ 原文已过期</b>（resolvable = ' + esc(src.resolvable) +
          '，expired_at = ' + fmt(src.expired_at) + '）<br>' +
          '原文保留期已满并物理清理；仅保留会话 ID 与消息定位等引用信息，不展示任何原文内容。</div>' +
          '<div class="note">取文路径「记忆 → source_task_id → 任务 messages 原文」中，任务记录永久保留（当前状态 ' +
          esc(s.task_status) + '），messages 原文已按 retain_until 清理（REQ-024 / AC-024-6）。</div>' +
          '</div>';
      } else {
        var msgs = s.messages || [];
        var chatHtml = '<h2 class="section-gap">来源会话原文<span class="hint">高亮为 source_ref 记载的原文片段</span></h2><div class="chat">' +
          msgs.map(function (msg) {
            var text = esc(msg.text);
            if (src.snippet && msg.text.indexOf(src.snippet) >= 0) {
              text = esc(msg.text).replace(esc(src.snippet), '<mark>' + esc(src.snippet) + '</mark>');
            }
            return '<div class="msg ' + esc(msg.role) + '"><div class="who">' + (msg.role === 'user' ? '用户' : 'Agent') + '</div>' + text + '</div>';
          }).join('') + '</div>';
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
  }

  /* ============================================================
   * 冲突链审查：GET /admin/memories/{id}/conflicts（per-memory）
   * 左侧入口列表 = superseded 记忆（真实数据；无全局链枚举端点，代码地图 §0）
   * ============================================================ */
  function initConflicts() {
    var memId = param('memory');
    var listView = $('#chain-list'), chainView = $('#chain-view');

    loading(listView);
    api('GET', '/admin/memories' + qs({ state: 'superseded', page_size: 100 })).then(function (data) {
      if (!data.items.length) {
        listView.innerHTML = '<div class="empty">暂无被替换（superseded）记忆</div>';
      } else {
        listView.innerHTML = data.items.map(function (m) {
          return '<div class="chain-item' + (m.memory_id === memId ? ' cur' : '') + '" data-c="' + esc(m.memory_id) + '">' +
            '<div class="c-id mono">' + esc(m.memory_id) + '</div>' +
            '<div>' + esc(m.content.slice(0, 40)) + '</div></div>';
        }).join('');
        Array.prototype.forEach.call(listView.querySelectorAll('.chain-item'), function (el) {
          el.addEventListener('click', function () {
            memId = el.getAttribute('data-c');
            Array.prototype.forEach.call(listView.querySelectorAll('.chain-item'), function (x) {
              x.classList.toggle('cur', x.getAttribute('data-c') === memId);
            });
            loadChain(memId);
          });
        });
      }
      if (memId) loadChain(memId);
      else chainView.innerHTML = '<div class="card"><div class="empty">从左侧选择一条被替换记忆，或从记忆详情页进入冲突链时间线</div></div>';
    }).catch(function (e) {
      listView.innerHTML = errBox(e);
    });

    function loadChain(mid) {
      loading(chainView);
      api('GET', '/admin/memories/' + encodeURIComponent(mid) + '/conflicts').then(function (chain) {
        if (!chain.records.length) {
          chainView.innerHTML = '<div class="card"><div class="empty">该记忆无冲突链记录（合并不产生冲突记录，AC-004-3）</div></div>';
          return;
        }
        /* 节点详情并发补齐（related_memories 仅 state/content/purged；
           时间线需要 type/importance/created_at 等 → 逐节点取详情，purged 节点 404 → 清理占位） */
        var nodeIds = chain.related_memories.map(function (n) { return n.memory_id; });
        Promise.all(nodeIds.map(function (nid) {
          return api('GET', '/admin/memories/' + encodeURIComponent(nid)).catch(function () { return null; });
        })).then(function (details) {
          var byId = {};
          chain.related_memories.forEach(function (n, i) { byId[n.memory_id] = { rel: n, detail: details[i] }; });
          renderChain(chain, byId);
        });
      }).catch(function (e) {
        chainView.innerHTML = '<div class="card">' + errBox(e) + '</div>';
      });
    }

    function renderChain(chain, byId) {
      /* 节点顺序：按 records（decided_at 升序）推导 旧→新 链 */
      var ordered = [];
      chain.records.forEach(function (r) {
        if (ordered.indexOf(r.old_memory_id) < 0) ordered.push(r.old_memory_id);
        if (ordered.indexOf(r.new_memory_id) < 0) ordered.push(r.new_memory_id);
      });
      var nodes = ordered.map(function (nid) { return byId[nid]; }).filter(Boolean);

      function nodeCard(n) {
        var d = n.detail, rel = n.rel;
        if (!d) {
          return '<div class="card"><div class="n-head"><span class="mono" style="font-weight:700">' + esc(rel.memory_id) + '</span>' +
            '<span class="badge st-deleted">已物理清理</span></div>' +
            '<div class="n-content null-val">节点已按保留期物理删除（冲突链记录永久保留，03 D-4）</div></div>';
        }
        return '<div class="card" data-id="' + esc(d.memory_id) + '">' +
          '<div class="n-head"><span class="mono" style="font-weight:700">' + esc(d.memory_id) + '</span>' +
          stateBadge(d.state) + typeBadge(d.type) +
          '<span style="font-size:12px;color:#9aa7ba">importance ' + Number(d.importance).toFixed(2) + '</span></div>' +
          '<div class="n-content">' + esc(d.content) + '</div>' +
          '<div class="n-meta">创建：' + fmt(d.created_at) + ' · ' + esc(d.user_id) + ' / ' + esc(d.agent_id) +
          '　<span style="color:#4f7cff">点击查看详情 →</span></div></div>';
      }

      var summary = '<div class="chain-summary">' + nodes.map(function (n, i) {
        var nid = n.rel.memory_id;
        var chip = '<span class="node-chip' + (i === nodes.length - 1 ? ' final' : '') + '" data-id="' + esc(nid) + '">' +
          '<span class="mono">' + esc(nid) + '</span> ' + stateBadge(n.rel.state || 'purged') + '</span>';
        return chip + (i < nodes.length - 1 ? '<span class="arr">→ 被替换 →</span>' : '');
      }).join('') + '</div>';

      var tl = '<div class="timeline">';
      nodes.forEach(function (n, i) {
        tl += '<div class="tl-node is-' + esc(n.rel.state || 'deleted') + '">' + nodeCard(n) + '</div>';
        var r = chain.records[i];
        if (r) {
          var basis = r.basis_source_ref || {};
          tl += '<div class="tl-verdict"><div class="verdict-box">' +
            '<div class="v-title">⇣ 冲突裁决：' + esc(r.old_memory_id) + ' 被 ' + esc(r.new_memory_id) + ' 替换（' + esc(r.record_id) + '）</div>' +
            '<div class="v-basis">裁决依据 source_ref：「' + esc(basis.snippet) + '」' +
            ' <span class="mono" style="font-size:12px">（' + esc(basis.session_id) + ' · ' + esc(basis.message_locator) + '）</span></div>' +
            '<div class="v-meta">裁决时间：' + fmt(r.decided_at) + ' · 全自动裁决，无人工确认（REQ-006） · ' +
            '<a href="source.html?id=' + esc(r.new_memory_id) + '">查看依据原文</a></div>' +
            '</div></div>';
        }
      });
      tl += '</div>';

      var tbl = '<div class="card section-gap"><h2>冲突链记录四要素<span class="hint">新记忆 ID / 旧记忆 ID / 裁决依据 source_ref / 裁决时间，缺一即不合格（2.2）</span></h2>' +
        '<table class="tbl"><thead><tr><th>记录</th><th>新记忆 ID</th><th>旧记忆 ID</th><th>裁决依据 source_ref</th><th>裁决时间</th></tr></thead><tbody>' +
        chain.records.map(function (r) {
          var basis = r.basis_source_ref || {};
          return '<tr><td class="mono">' + esc(r.record_id) + '</td>' +
            '<td class="mono"><a href="memory-detail.html?id=' + esc(r.new_memory_id) + '">' + esc(r.new_memory_id) + '</a></td>' +
            '<td class="mono"><a href="memory-detail.html?id=' + esc(r.old_memory_id) + '">' + esc(r.old_memory_id) + '</a></td>' +
            '<td style="font-size:12px">「' + esc(basis.snippet) + '」<br><span class="mono" style="color:#9aa7ba">' +
              esc(basis.session_id) + ' · ' + esc(basis.message_locator) + '</span></td>' +
            '<td class="mono" style="font-size:12px">' + fmt(r.decided_at) + '</td></tr>';
        }).join('') + '</tbody></table></div>';

      chainView.innerHTML =
        '<div class="card"><h2>冲突链时间线<span class="hint mono">入口记忆 ' + esc(chain.memory_id) + '</span></h2>' +
        summary + tl + '</div>' + tbl;

      Array.prototype.forEach.call(chainView.querySelectorAll('[data-id]'), function (el) {
        el.addEventListener('click', function (e) {
          if (e.target.tagName === 'A') return;
          location.href = 'memory-detail.html?id=' + encodeURIComponent(el.getAttribute('data-id'));
        });
      });
    }
  }

  /* ============================================================
   * 失败任务列表 + 重跑：GET /admin/tasks?status=failed / POST rerun
   * ============================================================ */
  function initFailed() {
    var wrap = $('#failed-wrap');
    function fetchFailed() {
      loading(wrap);
      api('GET', '/admin/tasks' + qs({ status: 'failed', page_size: 100 })).then(function (data) {
        var failed = data.items;
        var html = '<table class="tbl"><thead><tr>' +
          '<th>task_id</th><th>status</th><th>retry_count</th><th>error_type</th><th>last_error_at</th>' +
          '<th>原文保留至（retain_until）</th><th>操作</th></tr></thead><tbody>';
        if (!failed.length) html += '<tr><td colspan="7"><div class="empty">当前无 failed 任务</div></td></tr>';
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
        wrap.innerHTML = html;
        Array.prototype.forEach.call(wrap.querySelectorAll('[data-rerun]'), function (b) {
          b.addEventListener('click', function () {
            var tid = b.getAttribute('data-rerun');
            confirmModal('重跑任务 ' + tid + '？', '重跑后任务回退 pending 重新入队（failed → pending，2.4 状态机）。failed 任务原文保留 7 天供重跑（AC-005-5）；原文已清理的任务将被服务端拒绝（409 + 可操作提示）。操作真实生效。', function () {
              api('POST', '/admin/tasks/' + encodeURIComponent(tid) + '/rerun').then(function (out) {
                toast('重跑已触发：' + out.task_id + ' → ' + out.status + '（AC-005-4）。', 'success');
                fetchFailed();
              }).catch(function (e) {
                toast('重跑失败：' + e.status + ' ' + e.code + ' · ' + e.message, 'warn');
              });
            });
          });
        });
      }).catch(function (e) {
        wrap.innerHTML = errBox(e);
      });
    }
    fetchFailed();
  }

  /* ============================================================
   * 任务状态查询：GET /v1/tasks/{id}（恰 7 字段；404 展示）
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
    var input = $('#task-input'), out = $('#query-result');
    function doQuery(id) {
      input.value = id;
      loading(out);
      api('GET', '/v1/tasks/' + encodeURIComponent(id)).then(function (t) {
        var rows = QUERY_FIELDS.map(function (f) {
          var v = t[f[0]];
          var val;
          if (f[0] === 'status') val = stateBadge(v);
          else if (f[0] === 'retry_count') val = '<span class="num">' + v + '</span> <span style="color:#9aa7ba;font-size:12px">（上限默认 5，可配置）</span>';
          else if (f[0] === 'error_type') val = v ? '<span class="mono">' + esc(v) + '</span> <span style="color:#9aa7ba;font-size:12px">（存储码）</span>' : '<span class="null-val">—（空）</span>';
          else if (v === null || v === undefined) val = '<span class="null-val">—（空）</span>';
          else val = '<span class="mono">' + esc(fmt(v)) + '</span>';
          return '<dt>' + f[1] + ' <span class="mono" style="color:#9aa7ba">' + f[0] + '</span></dt><dd>' + val + '</dd>';
        }).join('');
        out.innerHTML =
          '<div class="card"><h2>查询结果<span class="hint mono">' + esc(id) + '</span></h2>' +
          '<dl class="kv">' + rows + '</dl>' +
          '<div class="note">以上 7 字段即 REQ-026 任务状态查询接口返回面（AC-026-1）；AC-005-2 的失败时刻（last_error_at）与 AC-005-6 的租约到期（lease_expires_at）均可经由本接口判定。' +
          '隔离口径：调用方 Key 仅可查本 namespace 任务，跨 namespace 返回 404（AC-026-3，服务端判定）。</div></div>';
      }).catch(function (e) {
        out.innerHTML = '<div class="card">' + errBox(e) + '</div>';
      });
    }
    $('#query-btn').addEventListener('click', function () {
      var id = input.value.trim();
      if (!id) { toast('请输入 task_id', 'warn'); return; }
      doQuery(id);
    });
    input.addEventListener('keydown', function (e) {
      if (e.key === 'Enter') { e.preventDefault(); $('#query-btn').click(); }
    });
    /* 示例 chips：真实最近任务（/admin/tasks）+ 固定不存在示例（404 演示输入，非假数据） */
    var chips = $('#sample-chips');
    api('GET', '/admin/tasks' + qs({ page_size: 5 })).then(function (data) {
      var html = '示例（真实最近任务）：';
      data.items.forEach(function (t) {
        html += '<a data-sample="' + esc(t.task_id) + '">' + esc(t.task_id.slice(0, 8)) + '…（' + esc(t.status) + '）</a>';
      });
      html += '<a data-sample="XXXXXXXXXXXXXXXXXXXXXXXXXX">不存在示例（404）</a>';
      chips.innerHTML = html;
      Array.prototype.forEach.call(chips.querySelectorAll('[data-sample]'), function (a) {
        a.addEventListener('click', function () { doQuery(a.getAttribute('data-sample')); });
      });
    }).catch(function (e) {
      chips.innerHTML = '示例加载失败：' + esc(e.code) + ' · ' + esc(e.message);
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