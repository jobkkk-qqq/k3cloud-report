'use strict';

const state = {
  user: null,
  tab: null,
  config: null,
  selectedTable: null,
  tablesCache: [],
  usersCache: [],
  dictDetail: null,
  lastReq: '',
  lastTables: [],
  lastSqlError: '',
  lastQueryId: null,
  logsTimer: null,
  execTimer: null,
  pendingQuestions: [],
};

const $ = (id) => document.getElementById(id);
const esc = (value) =>
  String(value ?? '').replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  }[ch]));

let toastTimer = null;
function toast(message, isError = false) {
  const el = $('toast');
  el.textContent = message;
  el.classList.toggle('error', isError);
  el.classList.remove('hidden');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add('hidden'), 3200);
}

function showMsg(id, type, text) {
  const el = $(id);
  el.className = 'alert ' + type;
  el.textContent = text;
  el.classList.remove('hidden');
}

function hideMsg(id) {
  const el = $(id);
  if (el) el.classList.add('hidden');
}

async function api(path, options = {}) {
  const { method = 'GET', body, silent401 = false } = options;
  const init = { method, credentials: 'same-origin', headers: {} };
  if (body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  const resp = await fetch('/api' + path, init);
  let data = null;
  const text = await resp.text();
  try {
    data = text ? JSON.parse(text) : null;
  } catch (err) {
    data = null;
  }
  if (resp.status === 401) {
    if (!silent401) showLogin();
    throw new Error((data && data.detail) || '请先登录');
  }
  if (!resp.ok) {
    let message = data && (data.detail || data.error);
    if (typeof message !== 'string') message = `请求失败（${resp.status}）`;
    const err = new Error(message);
    err.status = resp.status;
    err.data = data;
    throw err;
  }
  return data;
}

/* ------------------------------------------------------------------ */
/* 登录与导航                                                          */
/* ------------------------------------------------------------------ */

function isAdminUser() {
  return !!(state.user && state.user.role === 'admin');
}

function showLogin() {
  state.user = null;
  state.config = null;
  state.usersCache = [];
  state.dictDetail = null;
  state.pendingQuestions = [];
  state.pendingPlanPayload = null;
  state.pendingPlan = null;
  stopLogTimer();
  stopExecTimer();
  ['clarify-card', 'plan-card', 'gen-result', 'result-card'].forEach((id) => {
    const el = $(id);
    if (el) el.classList.add('hidden');
  });
  $('app-view').classList.add('hidden');
  $('pwd-modal').classList.add('hidden');
  $('login-view').classList.remove('hidden');
  $('login-password').value = '';
  document.querySelectorAll('#view-config input').forEach((el) => {
    if (el.type === 'password') el.value = '';
  });
  hideMsg('login-error');
  setTimeout(() => $('login-username').focus(), 0);
}

function enterApp(user) {
  state.user = user;
  $('login-view').classList.add('hidden');
  $('app-view').classList.remove('hidden');
  $('user-name').textContent = user.display_name && user.display_name !== user.username
    ? `${user.display_name}（${user.username}）`
    : user.username;
  const roleEl = $('user-role');
  const admin = isAdminUser();
  roleEl.textContent = admin ? '管理员' : '普通用户';
  roleEl.className = 'pill' + (admin ? ' role-admin' : '');
  document.querySelectorAll('.admin-only').forEach((el) => {
    el.classList.toggle('hidden', !admin);
  });
  renderNav();
  switchTab('generate');
  loadDbBadge();
}

function renderNav() {
  const admin = isAdminUser();
  const tabs = [
    { id: 'generate', label: '生成报表' },
    { id: 'metadata', label: '数据字典' },
    { id: 'logs', label: '运行日志' },
  ];
  if (admin) {
    tabs.push({ id: 'config', label: '系统配置' });
    tabs.push({ id: 'users', label: '用户管理' });
  }
  const nav = $('nav');
  nav.innerHTML = tabs
    .map((t) => `<button type="button" data-tab="${t.id}" class="${state.tab === t.id ? 'active' : ''}">${t.label}</button>`)
    .join('');
  nav.querySelectorAll('button').forEach((btn) => {
    btn.addEventListener('click', () => switchTab(btn.dataset.tab));
  });
}

function switchTab(tabId) {
  const adminTabs = ['config', 'users'];
  if (adminTabs.includes(tabId) && !isAdminUser()) {
    toast('需要管理员权限', true);
    tabId = 'generate';
  }
  state.tab = tabId;
  renderNav();
  ['generate', 'metadata', 'logs', 'config', 'users'].forEach((id) => {
    const view = $('view-' + id);
    if (view) view.classList.toggle('hidden', id !== tabId);
  });
  if (tabId === 'logs') {
    loadLogsTab();
  } else {
    stopLogTimer();
  }
  if (tabId === 'metadata') loadDictTab();
  if (tabId === 'config' && isAdminUser()) loadConfigTab();
  if (tabId === 'users' && isAdminUser()) loadUsers();
}

async function loadDbBadge() {
  const badge = $('db-badge');
  try {
    const st = await api('/metadata/status');
    if (!st.configured) {
      badge.textContent = '未配置数据库';
      badge.className = 'pill muted-pill';
    } else if (!st.table_count) {
      badge.textContent = `${st.database} · 字典未采集`;
      badge.className = 'pill muted-pill';
    } else {
      badge.textContent = `${st.database} · ${st.table_count} 张表`;
      badge.className = 'pill';
    }
  } catch (err) {
    badge.textContent = '状态未知';
    badge.className = 'pill muted-pill';
  }
}

/* ------------------------------------------------------------------ */
/* 生成报表                                                            */
/* ------------------------------------------------------------------ */

function collectGenPayload() {
  const requirement = $('gen-requirement').value.trim();
  if (!requirement) {
    showMsg('gen-error', 'error', '请先输入报表需求');
    return null;
  }
  const hints = $('gen-hints').value.split(/[,，\s]+/).map((s) => s.trim()).filter(Boolean);
  const force = $('gen-force').checked;
  const incremental = $('gen-incremental').checked;
  const existingSql = $('gen-sql').value.trim();
  if (incremental && !existingSql) {
    showMsg('gen-error', 'error', '已勾选“基于当前 SQL 增量修改”，请先在下方 SQL 编辑框生成或粘贴基线 SQL，或取消勾选');
    return null;
  }
  return { requirement, hints, force, base_sql: incremental ? existingSql : '' };
}

function applyGenerated(data, requirement, cachedHint) {
  state.lastReq = requirement;
  state.lastTables = data.schema_tables || data.tables || [];
  state.lastSqlError = '';
  $('gen-analysis').textContent = data.analysis || '（无补充说明）';
  $('gen-tables').innerHTML = (data.tables || []).length
    ? data.tables.map((t) => `<span class="tag">${esc(t)}</span>`).join('')
    : '<span class="muted">—</span>';
  $('gen-sql').value = data.sql;
  $('btn-execute').disabled = false;
  $('btn-fix').classList.add('hidden');
  $('clarify-card').classList.add('hidden');
  $('plan-card').classList.add('hidden');
  state.pendingQuestions = [];
  $('gen-status').textContent = data.cached || cachedHint
    ? '已生成（与上次相同需求结果一致；如需重算请勾选“强制重新生成”，再点一次）'
    : '已生成，请确认 SQL 后执行';
  $('gen-result').classList.remove('hidden');
}

function renderPlanConfirm(data, payload) {
  const plan = data.plan || {};
  const parts = [];
  const decisions = plan.logic_decisions || [];
  if (decisions.length) {
    parts.push(
      '<div class="plan-item"><div class="plan-label">系统按业务逻辑自动确定的口径</div><ul class="plan-list">' +
      decisions.map((d) => `<li>${esc(d)}</li>`).join('') +
      '</ul></div>'
    );
  }
  if (payload && payload.base_sql) {
    parts.push('<div class="plan-item"><div class="plan-label">增量基线</div><div class="muted">已启用：以 SQL 编辑框现有 SQL 为基线，只允许在其上增改。</div></div>');
  }
  const answers = payload && Array.isArray(payload.clarifications) ? payload.clarifications : [];
  if (answers.length) {
    parts.push(
      '<div class="plan-item"><div class="plan-label">已确认回答</div><ul class="plan-list">' +
      answers.map((a) => `<li>${esc(a.question || '补充说明')} → ${esc(a.answer || '')}</li>`).join('') +
      '</ul></div>'
    );
  }
  const source = plan.source || plan.analysis || '';
  if (source) {
    parts.push(`<div class="plan-item"><div class="plan-label">数据源 / 口径说明</div><div>${esc(source)}</div></div>`);
  }
  const tables = data.schema_tables || data.tables || [];
  if (tables.length) {
    parts.push(`<div class="plan-item"><div class="plan-label">涉及表（已与数据字典核对）</div><div class="tag-list">${tables.map((t) => `<span class="tag">${esc(t)}</span>`).join('')}</div></div>`);
  }
  const mapping = Array.isArray(plan.field_mapping) ? plan.field_mapping : [];
  if (mapping.length) {
    const items = mapping.map((m) => {
      if (typeof m === 'string') return `<li>${esc(m)}</li>`;
      const req = m.requirement || m.field || m.name || '';
      const target = [m.table, m.column].filter(Boolean).join('.');
      const desc = m.desc || m.description || '';
      return `<li>${esc(req)} → <code>${esc(target)}</code>${desc ? `（${esc(desc)}）` : ''}</li>`;
    }).join('');
    parts.push(`<div class="plan-item"><div class="plan-label">字段映射</div><ul class="plan-list">${items}</ul></div>`);
  }
  const filters = Array.isArray(plan.filters) ? plan.filters : (plan.filters ? [String(plan.filters)] : []);
  if (filters.length) {
    parts.push(`<div class="plan-item"><div class="plan-label">过滤条件</div><ul class="plan-list">${filters.map((f) => `<li>${esc(typeof f === 'string' ? f : JSON.stringify(f))}</li>`).join('')}</ul></div>`);
  }
  const assumptions = Array.isArray(plan.assumptions) ? plan.assumptions : (plan.assumptions ? [String(plan.assumptions)] : []);
  if (assumptions.length) {
    parts.push(`<div class="plan-item"><div class="plan-label">假设与说明</div><ul class="plan-list">${assumptions.map((a) => `<li>${esc(typeof a === 'string' ? a : JSON.stringify(a))}</li>`).join('')}</ul></div>`);
  }
  if (!parts.length) {
    parts.push(`<pre class="mono plan-raw">${esc(JSON.stringify(plan, null, 2))}</pre>`);
  }
  $('plan-body').innerHTML = parts.join('');
}

async function generateSql() {
  const payload = collectGenPayload();
  if (!payload) return;
  hideMsg('gen-error');
  hideMsg('exec-error');
  hideMsg('result-warning');
  hideMsg('plan-error');
  hideMsg('clarify-error');
  $('clarify-card').classList.add('hidden');
  $('plan-card').classList.add('hidden');
  $('gen-result').classList.add('hidden');
  $('result-card').classList.add('hidden');
  state.pendingQuestions = [];

  const btn = $('btn-generate');
  btn.disabled = true;
  $('btn-execute').disabled = true;
  $('gen-status').textContent = 'AI 正在核对表结构并分析需求，请稍候…';
  try {
    const data = await api('/sql/plan', { method: 'POST', body: payload });
    if (data.cached && data.sql) {
      applyGenerated(data, payload.requirement, true);
      return;
    }
    if (data.need_clarification || (data.questions || []).length) {
      renderClarify(data, payload);
      return;
    }
    state.pendingPlanPayload = payload;
    state.pendingPlan = data.plan || {};
    renderPlanConfirm(data, payload);
    $('plan-card').classList.remove('hidden');
    $('gen-status').textContent = '已分析口径，请确认后生成 SQL';
  } catch (err) {
    $('gen-status').textContent = '';
    showMsg('gen-error', 'error', err.message);
  } finally {
    btn.disabled = false;
    $('btn-execute').disabled = false;
  }
}

function renderClarify(data, payload) {
  const questions = data.questions || [];
  state.pendingQuestions = questions;
  state.pendingPlanPayload = payload;
  state.pendingPlan = data.plan || {};
  hideMsg('clarify-error');
  $('clarify-status').textContent = '';
  $('clarify-body').innerHTML = questions
    .map((q, idx) => {
      const type = q.type === 'multiple' ? 'checkbox' : 'radio';
      const options = Array.isArray(q.options) ? q.options : [];
      const optionsHtml = options.length
        ? options
            .map(
              (opt) => `<label class="clarify-option">
                <input type="${type}" name="clarify-${idx}" value="${esc(opt)}">
                <span>${esc(opt)}</span>
              </label>`
            )
            .join('')
        : '<div class="clarify-empty">请直接填写具体口径：</div>';
      return `<div class="clarify-item" data-qidx="${idx}">
        <div class="clarify-question">${idx + 1}. ${esc(q.question)}</div>
        <div class="clarify-options">
          ${optionsHtml}
          <input class="clarify-custom" placeholder="${options.length ? '其他补充说明（可留空）' : '请输入具体口径'}">
        </div>
      </div>`;
    })
    .join('');
  $('plan-card').classList.add('hidden');
  $('gen-result').classList.add('hidden');
  $('clarify-card').classList.remove('hidden');
  $('gen-status').textContent = `需要确认 ${questions.length} 个日期字段，请在下方选择`;
  $('clarify-card').scrollIntoView({ behavior: 'smooth', block: 'start' });
}

function collectClarifyAnswers() {
  const items = Array.from(document.querySelectorAll('#clarify-body .clarify-item'));
  const answers = [];
  for (const item of items) {
    const idx = Number(item.dataset.qidx);
    const q = state.pendingQuestions[idx] || {};
    const selected = Array.from(
      item.querySelectorAll('input[type="radio"]:checked, input[type="checkbox"]:checked')
    ).map((el) => el.value);
    const custom = (item.querySelector('.clarify-custom')?.value || '').trim();
    let answer = selected.join('、');
    if (custom) answer = answer ? `${answer}；补充：${custom}` : custom;
    if (!answer) {
      item.scrollIntoView({ behavior: 'smooth', block: 'center' });
      return { error: `请回答问题 ${idx + 1}：${q.question || ''}` };
    }
    answers.push({ question: q.question || '', answer });
  }
  return { answers };
}

async function submitClarifications() {
  const result = collectClarifyAnswers();
  if (result.error) {
    showMsg('clarify-error', 'error', result.error);
    return;
  }
  hideMsg('clarify-error');
  const payload = state.pendingPlanPayload || {};
  const merged = [...(payload.clarifications || []), ...result.answers];
  const nextPayload = { ...payload, clarifications: merged };
  const btn = $('btn-clarify-submit');
  btn.disabled = true;
  $('clarify-status').textContent = 'AI 正在根据您的回答继续分析，请稍候…';
  try {
    const data = await api('/sql/plan', { method: 'POST', body: nextPayload });
    if (data.need_clarification || (data.questions || []).length) {
      renderClarify(data, nextPayload);
      $('clarify-status').textContent = '仍有日期字段需要确认';
      return;
    }
    if (data.cached && data.sql) {
      applyGenerated(data, nextPayload.requirement, true);
      return;
    }
    state.pendingPlanPayload = nextPayload;
    state.pendingPlan = data.plan || {};
    renderPlanConfirm(data, nextPayload);
    $('clarify-card').classList.add('hidden');
    $('plan-card').classList.remove('hidden');
    $('gen-status').textContent = '已根据您的回答完成口径分析，请确认后生成 SQL';
  } catch (err) {
    $('clarify-status').textContent = '';
    showMsg('clarify-error', 'error', err.message);
  } finally {
    btn.disabled = false;
  }
}

async function confirmPlan() {
  const payload = state.pendingPlanPayload;
  if (!payload) return;
  const btn = $('btn-plan-confirm');
  btn.disabled = true;
  hideMsg('plan-error');
  $('plan-status').textContent = 'AI 正在按确认口径生成 SQL，请稍候…';
  try {
    const requestBody = {
      ...payload,
      plan: state.pendingPlan || {},
      clarifications: payload.clarifications || [],
    };
    const data = await api('/sql/generate', { method: 'POST', body: requestBody });
    state.pendingPlanPayload = null;
    state.pendingPlan = null;
    $('plan-status').textContent = '';
    applyGenerated(data, payload.requirement, false);
  } catch (err) {
    $('plan-status').textContent = '';
    showMsg('plan-error', 'error', err.message);
  } finally {
    btn.disabled = false;
  }
}

function renderFindResult(data) {
  const box = $('find-result');
  const tokens = data.tokens || [];
  const tables = data.tables || [];
  if (tables.length) {
    const html = tables.map((t) => {
      const matched = (t.matched || []).map((m) => {
        const cols = (m.columns || []).map((c) => {
          const txt = c.label ? `${c.column_name}（${c.label}）` : c.column_name;
          return `<code>${esc(txt)}</code>`;
        }).join(' / ');
        return `<span class="find-match">${esc(m.token)} → ${cols}</span>`;
      }).join('');
      return `<div class="find-item">
        <div class="find-head">
          <strong>${esc(t.name)}</strong>
          <span class="muted">${esc(t.label || '')}</span>
          <span class="muted">行数≈${esc(t.row_count)}</span>
          <button class="btn ghost small" type="button" data-add-table="${esc(t.name)}">加入限定表</button>
        </div>
        <div class="find-matches">${matched}</div>
      </div>`;
    }).join('');
    box.innerHTML = `<div class="muted find-summary">共找到 ${tables.length} 张同时包含全部 ${tokens.length} 个字段的表：</div>${html}`;
    return;
  }
  const notes = (data.token_notes || []).map((n) => `${n.token} 命中 ${n.matched_tables} 张表${n.fuzzy ? '（模糊匹配）' : ''}`).join('；');
  const partial = (data.partial || []).map((p) => (
    `<div class="find-item"><div class="find-head"><strong>${esc(p.name)}</strong><span class="muted">${esc(p.label || '')}</span>` +
    `<span class="muted">命中 ${p.matched_count}/${p.total}</span></div>` +
    `<div class="find-matches">缺失：${esc((p.missing_tokens || []).join('、'))}</div></div>`
  )).join('');
  box.innerHTML = `<div class="muted find-summary">没有表同时包含全部字段。${esc(notes)}</div>${partial}`;
}

async function findTables() {
  const fields = $('find-fields').value.trim();
  if (!fields) {
    showMsg('find-msg', 'error', '请输入字段清单');
    return;
  }
  hideMsg('find-msg');
  $('find-result').innerHTML = '';
  const btn = $('btn-find-tables');
  btn.disabled = true;
  $('find-status').textContent = '正在按数据字典匹配…';
  try {
    const data = await api('/metadata/find-tables', { method: 'POST', body: { fields } });
    renderFindResult(data);
  } catch (err) {
    showMsg('find-msg', 'error', err.message);
  } finally {
    btn.disabled = false;
    $('find-status').textContent = '';
  }
}

function stopExecTimer() {
  if (state.execTimer) {
    clearInterval(state.execTimer);
    state.execTimer = null;
  }
}

async function executeQuery() {
  const sql = $('gen-sql').value.trim();
  if (!sql) {
    showMsg('exec-error', 'error', 'SQL 不能为空');
    return;
  }
  hideMsg('exec-error');
  hideMsg('result-warning');
  const btn = $('btn-execute');
  btn.disabled = true;
  const started = Date.now();
  const timeout = Math.max(5, Math.min(Number($('exec-timeout').value) || 600, 1800));
  const updateStatus = () => {
    const sec = Math.floor((Date.now() - started) / 1000);
    $('exec-status').textContent = `正在查询数据库…已耗时 ${sec} 秒（可切换到「运行日志」页查看进度）`;
  };
  stopExecTimer();
  updateStatus();
  state.execTimer = setInterval(updateStatus, 1000);
  try {
    const data = await api('/query/execute', {
      method: 'POST',
      body: { sql, requirement: state.lastReq, timeout },
    });
    state.lastQueryId = data.query_id;
    state.lastSqlError = '';
    $('btn-fix').classList.add('hidden');
    renderResult(data);
    $('exec-status').textContent = '查询完成';
  } catch (err) {
    state.lastSqlError = err.message;
    $('exec-status').textContent = '';
    showMsg('exec-error', 'error', err.message);
    $('result-card').classList.add('hidden');
    if (state.lastReq) $('btn-fix').classList.remove('hidden');
  } finally {
    stopExecTimer();
    btn.disabled = false;
  }
}

async function fixSql() {
  const sql = $('gen-sql').value.trim();
  if (!state.lastSqlError) return;
  const btn = $('btn-fix');
  btn.disabled = true;
  hideMsg('exec-error');
  $('exec-status').textContent = 'AI 正在修复 SQL，请稍候…';
  try {
    const data = await api('/sql/fix', {
      method: 'POST',
      body: {
        requirement: state.lastReq,
        sql,
        error: state.lastSqlError,
        tables: state.lastTables,
      },
    });
    $('gen-sql').value = data.sql;
    state.lastTables = data.schema_tables || data.tables || state.lastTables;
    state.lastSqlError = '';
    if (data.analysis) $('gen-analysis').textContent = data.analysis;
    btn.classList.add('hidden');
    $('exec-status').textContent = '已修复，请确认后再次执行';
  } catch (err) {
    $('exec-status').textContent = '';
    showMsg('exec-error', 'error', '修复失败：' + err.message);
  } finally {
    btn.disabled = false;
  }
}

function renderResult(data) {
  const previewLimit = 1000;
  const total = data.row_count || 0;
  let meta = `共 ${total} 行 · 耗时 ${data.elapsed_ms} ms`;
  if (total > previewLimit) meta += `（表格仅预览前 ${previewLimit} 行，导出包含全部）`;
  $('result-meta').textContent = meta;

  const warnings = [];
  if (data.truncated) {
    warnings.push(`查询结果超过行数上限，已截断，当前只包含前 ${total} 行。请增加过滤条件后重试。`);
  }
  if (Array.isArray(data.warnings)) warnings.push(...data.warnings);
  if (warnings.length) {
    showMsg('result-warning', 'warn', warnings.join('\n'));
  }

  const exportBase = `/api/export/${encodeURIComponent(data.query_id)}`;
  $('btn-export-excel').href = `${exportBase}?format=excel`;
  $('btn-export-csv').href = `${exportBase}?format=csv`;

  const table = $('result-table');
  table.querySelector('thead').innerHTML =
    '<tr>' +
    data.columns
      .map((c) => `<th title="${esc(c.name)}">${esc(c.label || c.name)}</th>`)
      .join('') +
    '</tr>';
  const rows = data.rows || [];
  table.querySelector('tbody').innerHTML = rows
    .slice(0, previewLimit)
    .map(
      (row) =>
        '<tr>' +
        row
          .map((cell) => {
            const isNum = typeof cell === 'number';
            return `<td${isNum ? ' class="num"' : ''}>${esc(cell === null || cell === undefined ? '' : cell)}</td>`;
          })
          .join('') +
        '</tr>'
    )
    .join('');

  $('result-card').classList.remove('hidden');
}

/* ------------------------------------------------------------------ */
/* 数据字典                                                            */
/* ------------------------------------------------------------------ */

async function loadDictTab() {
  await Promise.all([loadMetaStatus(), loadTables(), loadMetaSources()]);
}

async function loadMetaSources() {
  const box = $('meta-sources');
  if (!box) return;
  try {
    const data = await api('/metadata/sources');
    const sources = data.sources || [];
    if (!sources.length) {
      box.innerHTML = '<p class="muted">暂无已采集账套。</p>';
      return;
    }
    const isAdmin = isAdminUser();
    box.innerHTML = sources
      .map((s) => {
        const current = s.is_current ? '<span class="pk">当前账套</span>' : '';
        return `
        <div class="source-item">
          <div>
            <span class="mono">${esc(s.server || '（未记录服务器）')}</span>
            <span class="muted"> / </span>
            <strong>${esc(s.database)}</strong> ${current}
            <div class="muted">表 ${Number(s.table_count || 0).toLocaleString()} 张 ｜ 字段 ${Number(s.column_count || 0).toLocaleString()} 个 ｜ 最近采集：${esc(s.updated_at || '未知')}</div>
          </div>
          ${isAdmin ? `<button class="btn danger small" type="button" data-delete-source="${esc(s.key)}">清理</button>` : ''}
        </div>`;
      })
      .join('');
    box.querySelectorAll('[data-delete-source]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const key = btn.dataset.deleteSource;
        if (!window.confirm(`确定清理「${key}」的本地数据字典？只删除本地字典，不影响金蝶数据库。`)) return;
        btn.disabled = true;
        try {
          await api('/metadata/sources?key=' + encodeURIComponent(key), { method: 'DELETE' });
          toast('已清理该账套的本地数据字典');
          state.selectedTable = null;
          state.dictDetail = null;
          $('meta-detail').innerHTML = '<p class="muted">点击左侧表名查看字段结构。</p>';
          await loadDictTab();
        } catch (err) {
          toast(err.message, true);
          btn.disabled = false;
        }
      });
    });
  } catch (err) {
    box.innerHTML = `<p class="muted">${esc(err.message)}</p>`;
  }
}

async function loadMetaStatus() {
  try {
    const st = await api('/metadata/status');
    let text;
    if (!st.configured) {
      text = '尚未配置数据库，请管理员先在「系统配置」中完成 ODBC 连接与数据库实体选择。';
    } else {
      text = `数据库：${st.database} ｜ 表 ${st.table_count} 张 ｜ 字段 ${st.column_count} 个 ｜ 最近采集：${st.updated_at || '尚未采集'}`;
    }
    $('meta-status').textContent = text;
  } catch (err) {
    showMsg('meta-error', 'error', err.message);
  }
}

async function loadTables() {
  const q = $('meta-search').value.trim();
  try {
    const data = await api('/metadata/tables?q=' + encodeURIComponent(q));
    state.tablesCache = data.tables || [];
    renderTableList();
  } catch (err) {
    showMsg('meta-error', 'error', err.message);
  }
}

function renderTableList() {
  const list = $('meta-table-list');
  if (!state.tablesCache.length) {
    list.innerHTML = '<p class="muted">没有匹配的表，请确认数据字典已采集。</p>';
    return;
  }
  list.innerHTML = state.tablesCache
    .map(
      (t) => `
      <div class="table-item ${t.name === state.selectedTable ? 'active' : ''}" data-name="${esc(t.name)}">
        <div class="t-name">${esc(t.name)}</div>
        <div class="t-label"><span>${esc(t.label || '无中文说明')}</span><span>${Number(t.row_count || 0).toLocaleString()} 行</span></div>
      </div>`
    )
    .join('');
}

async function openTable(name) {
  state.selectedTable = name;
  renderTableList();
  try {
    const detail = await api('/metadata/tables/' + encodeURIComponent(name));
    state.dictDetail = detail;
    renderTableDetail(detail);
  } catch (err) {
    toast(err.message, true);
  }
}

function renderTableDetail(d) {
  const isAdmin = state.user && state.user.role === 'admin';
  const noteText = d.note || d.description || '';
  const detail = $('meta-detail');
  detail.innerHTML = `
    <div class="detail-head">
      <div class="detail-title">${esc(d.name)}</div>
      <div class="muted">行数≈${Number(d.row_count || 0).toLocaleString()}</div>
    </div>
    ${d.description && d.description !== noteText ? `<div class="detail-note">库内说明：${esc(d.description)}</div>` : ''}
    <div class="detail-note">中文说明：<span id="table-note" class="${noteText ? '' : 'empty'}">${esc(noteText || '（点击添加说明）')}</span>${isAdmin ? '' : ' <span class="muted">（仅管理员可编辑）</span>'}</div>
    <div class="table-wrap" style="max-height:none">
      <table>
        <thead>
          <tr><th>#</th><th>字段名</th><th>类型</th><th>键</th><th>允许空</th><th>说明${isAdmin ? '（点击可编辑）' : ''}</th></tr>
        </thead>
        <tbody>
          ${d.columns
            .map(
              (c, idx) => `<tr>
                <td class="nowrap">${idx + 1}</td>
                <td class="nowrap mono">${esc(c.name)}</td>
                <td class="nowrap mono">${esc(c.type)}</td>
                <td class="nowrap">${c.is_pk ? '<span class="pk">PK</span>' : ''}</td>
                <td class="nowrap">${c.nullable ? '是' : '否'}</td>
                <td><span class="col-note ${c.label ? '' : 'empty'}" data-col="${esc(c.name)}">${esc(c.label || '（点击添加说明）')}</span></td>
              </tr>`
            )
            .join('')}
        </tbody>
      </table>
    </div>`;

  if (!isAdmin) return;

  makeEditable($('table-note'), noteText, async (val) => {
    await api('/metadata/tables/' + encodeURIComponent(d.name), { method: 'PATCH', body: { note: val } });
    d.note = val;
    toast('表说明已保存');
  });

  detail.querySelectorAll('.col-note').forEach((el) => {
    const colName = el.dataset.col;
    const col = d.columns.find((c) => c.name === colName);
    if (!col) return;
    makeEditable(el, col.label || '', async (val) => {
      await api(
        `/metadata/columns/${encodeURIComponent(d.name)}/${encodeURIComponent(colName)}`,
        { method: 'PATCH', body: { note: val } }
      );
      col.note = val;
      col.label = val || col.description || '';
      toast('字段说明已保存');
    });
  });
}

function makeEditable(el, value, onSave, emptyText = '（点击添加说明）') {
  el.dataset.value = value || '';
  el.addEventListener('click', () => {
    if (el.querySelector('input')) return;
    const current = el.dataset.value || '';
    const input = document.createElement('input');
    input.className = 'inline-input';
    input.value = current;
    input.placeholder = '输入说明，留空清除';
    el.textContent = '';
    el.appendChild(input);
    input.focus();
    input.select();
    let finished = false;
    const finish = async (save) => {
      if (finished) return;
      finished = true;
      const next = input.value.trim();
      if (save && next !== current) {
        input.disabled = true;
        try {
          await onSave(next);
          el.dataset.value = next;
          el.textContent = next || emptyText;
          el.classList.toggle('empty', !next);
        } catch (err) {
          el.textContent = current || emptyText;
          el.classList.toggle('empty', !current);
          toast(err.message, true);
        }
      } else {
        el.textContent = current || emptyText;
        el.classList.toggle('empty', !current);
      }
    };
    input.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter') {
        ev.preventDefault();
        finish(true);
      } else if (ev.key === 'Escape') {
        ev.preventDefault();
        finish(false);
      }
    });
    input.addEventListener('blur', () => finish(true));
  });
}

async function refreshMetadata() {
  const btn = $('btn-refresh-meta');
  btn.disabled = true;
  btn.textContent = '正在采集…（含中文说明补全，约需 1 分钟）';
  hideMsg('meta-error');
  try {
    const r = await api('/metadata/refresh', { method: 'POST' });
    let summary = `采集完成：${r.table_count} 张表，${r.column_count} 个字段`;
    if (r.enrich_error) {
      summary += `；中文说明补全失败：${r.enrich_error}`;
    } else if (r.column_descriptions !== undefined) {
      summary += `；补全中文：${r.table_descriptions} 张表、${r.column_descriptions} 个字段`;
    }
    toast(summary);
    state.selectedTable = null;
    state.dictDetail = null;
    $('meta-detail').innerHTML = '<p class="muted">点击左侧表名查看字段结构。</p>';
    await loadDictTab();
    await loadDbBadge();
  } catch (err) {
    showMsg('meta-error', 'error', err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = '刷新采集数据字典';
  }
}

/* ------------------------------------------------------------------ */
/* 运行日志                                                            */
/* ------------------------------------------------------------------ */

const LOG_STATUS_LABELS = {
  running: '执行中',
  success: '完成',
  error: '失败',
  info: '步骤',
};

function formatDuration(ms) {
  const n = Math.max(0, Number(ms) || 0);
  if (n < 1000) return `${n} ms`;
  const sec = n / 1000;
  if (sec < 60) return `${sec.toFixed(1)} 秒`;
  const m = Math.floor(sec / 60);
  const s = Math.floor(sec % 60);
  if (m < 60) return `${m} 分 ${s} 秒`;
  return `${Math.floor(m / 60)} 小时 ${m % 60} 分`;
}

function stopLogTimer() {
  if (state.logsTimer) {
    clearInterval(state.logsTimer);
    state.logsTimer = null;
  }
}

function startLogTimer() {
  stopLogTimer();
  state.logsTimer = setInterval(loadLogs, 2000);
}

async function loadLogsTab() {
  await loadLogs();
  if ($('logs-auto').checked) startLogTimer();
}

async function loadLogs() {
  if (state.tab !== 'logs') return;
  const category = $('logs-category').value;
  try {
    const data = await api('/logs?limit=200&category=' + encodeURIComponent(category));
    renderLogs(data.logs || []);
    hideMsg('logs-error');
  } catch (err) {
    showMsg('logs-error', 'error', err.message);
  }
}

function renderLogs(logs) {
  const tbody = $('logs-table').querySelector('tbody');
  if (!logs.length) {
    tbody.innerHTML = '';
    $('logs-empty').classList.remove('hidden');
    return;
  }
  $('logs-empty').classList.add('hidden');
  tbody.innerHTML = logs
    .map((l) => {
      const st = LOG_STATUS_LABELS[l.status] ? l.status : 'info';
      const elapsed = l.status === 'running'
        ? `已运行 ${formatDuration(l.elapsed_ms)}`
        : (l.elapsed_ms ? formatDuration(l.elapsed_ms) : '—');
      return `<tr>
        <td class="nowrap">${esc(l.created_at)}</td>
        <td class="nowrap">${esc(l.username || '')}</td>
        <td class="nowrap">${esc(l.category || '')}</td>
        <td class="nowrap"><span class="log-chip ${st}">${LOG_STATUS_LABELS[st]}</span></td>
        <td class="nowrap">${esc(elapsed)}</td>
        <td class="log-message">${esc(l.message || '')}</td>
      </tr>`;
    })
    .join('');
}

async function clearLogs() {
  if (!window.confirm('确定清空全部运行日志？')) return;
  const btn = $('btn-logs-clear');
  btn.disabled = true;
  try {
    const r = await api('/logs', { method: 'DELETE' });
    toast(`已清空 ${r.deleted || 0} 条运行日志`);
    await loadLogs();
  } catch (err) {
    showMsg('logs-error', 'error', err.message);
  } finally {
    btn.disabled = false;
  }
}

/* ------------------------------------------------------------------ */
/* 系统配置                                                            */
/* ------------------------------------------------------------------ */

function isSetupLocked() {
  return !!(state.config && state.config.odbc && state.config.odbc.setup_locked);
}

function syncTrusted() {
  const on = $('cfg-trusted').checked;
  const locked = isSetupLocked();
  $('cfg-username').disabled = on || locked;
  $('cfg-password').disabled = on || locked;
}

function renderPermission(perm) {
  const box = $('odbc-perm');
  if (!box) return;
  if (!perm || !perm.login) {
    box.className = 'perm-box hidden';
    box.innerHTML = '';
    return;
  }
  const ok = !!perm.readonly;
  const reasons = (perm.writable_reasons || []).join('、');
  const checked = perm.checked_at ? `（体检时间：${esc(perm.checked_at)}）` : '';
  const tempNote = perm.temp_table_allowed ? 'tempdb 可建临时表' : 'tempdb 不可建临时表';
  if (ok) {
    box.className = 'perm-box perm-ok';
    box.innerHTML = `<strong>账号权限体检通过</strong>：登录名 <code>${esc(perm.login)}</code>，账套库 <code>${esc(perm.database || '')}</code> 为只读账号，${tempNote}。${checked}`;
  } else {
    box.className = 'perm-box perm-warn';
    box.innerHTML = `<strong>账号权限体检警告</strong>：登录名 <code>${esc(perm.login)}</code> 具备账套库写权限（${esc(reasons || '具备写权限')}）。建议改用专用只读账号（db_datareader）。${checked}`;
  }
}

function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    return navigator.clipboard.writeText(text);
  }
  const ta = document.createElement('textarea');
  ta.value = text;
  document.body.appendChild(ta);
  ta.select();
  document.execCommand('copy');
  document.body.removeChild(ta);
  return Promise.resolve();
}

function odbcForm() {
  return {
    driver: $('cfg-driver').value,
    server: $('cfg-server').value.trim(),
    database: $('cfg-database').value.trim(),
    username: $('cfg-username').value.trim(),
    password: $('cfg-password').value,
    trusted_connection: $('cfg-trusted').checked,
    auto_readonly: true,
  };
}

function llmForm() {
  const rawTemp = $('cfg-llm-temp').value.trim();
  return {
    base_url: $('cfg-llm-base').value.trim(),
    model: $('cfg-llm-model').value.trim(),
    api_key: $('cfg-llm-key').value,
    temperature: rawTemp === '' ? null : Number(rawTemp),
  };
}

async function loadConfigTab() {
  try {
    const [cfg, drivers, history] = await Promise.all([
      api('/config'),
      api('/config/drivers'),
      api('/history/settings'),
    ]);
    state.config = cfg;
    const sel = $('cfg-driver');
    const list = drivers.drivers && drivers.drivers.length ? [...drivers.drivers] : [drivers.default];
    if (cfg.odbc.driver && !list.includes(cfg.odbc.driver)) list.unshift(cfg.odbc.driver);
    sel.innerHTML = list.map((d) => `<option value="${esc(d)}">${esc(d)}</option>`).join('');
    sel.value = cfg.odbc.driver || drivers.default;

    $('cfg-server').value = cfg.odbc.server || '';
    const dbSel = $('cfg-database');
    const savedDb = cfg.odbc.database || '';
    dbSel.innerHTML =
      '<option value="">请选择数据库实体</option>' +
      (savedDb ? `<option value="${esc(savedDb)}">${esc(savedDb)}</option>` : '');
    dbSel.value = savedDb;
    $('cfg-trusted').checked = !!cfg.odbc.trusted_connection;
    const locked = !!cfg.odbc.setup_locked;
    const unameEl = $('cfg-username');
    const pwdEl = $('cfg-password');
    const restoreBtn = $('btn-odbc-restore');
    if (locked) {
      unameEl.value = cfg.odbc.username || '';
      unameEl.placeholder = '只读账号（由系统自动创建，不可编辑）';
      pwdEl.value = '';
      pwdEl.placeholder = '只读账号密码已由系统加密保存（不可修改）';
      $('cfg-trusted').disabled = true;
      if (restoreBtn) restoreBtn.classList.remove('hidden');
    } else {
      unameEl.value = cfg.odbc.admin_username || '';
      unameEl.placeholder = '请输入数据库管理员账号（如 sa）';
      pwdEl.value = '';
      pwdEl.placeholder = '请输入数据库管理员密码（仅用于后台创建只读账号）';
      $('cfg-trusted').disabled = false;
      if (restoreBtn) restoreBtn.classList.add('hidden');
    }
    syncTrusted();
    if (locked) {
      unameEl.disabled = true;
      pwdEl.disabled = true;
    }
    renderPermission(cfg.permission);

    $('cfg-llm-base').value = cfg.llm.base_url || '';
    $('cfg-llm-model').value = cfg.llm.model || '';
    $('cfg-llm-temp').value = cfg.llm.temperature == null ? '' : cfg.llm.temperature;
    $('cfg-llm-key').value = '';
    $('cfg-llm-key').placeholder = cfg.llm.has_api_key ? '已保存 Key，留空不修改' : '请输入 API Key';

    $('cfg-history-days').value = history.retention_days;
    $('cfg-history-req').checked = !!history.record_requirement;
    $('history-count').textContent = `当前历史记录：${history.history_count} 条`;
    hideMsg('history-msg');
  } catch (err) {
    toast(err.message, true);
  }
}

async function saveHistorySettings() {
  const days = Number($('cfg-history-days').value);
  if (!Number.isInteger(days) || days < 1 || days > 3650) {
    showMsg('history-msg', 'error', '保留天数需为 1 ~ 3650 之间的整数');
    return;
  }
  const btn = $('btn-history-save');
  btn.disabled = true;
  hideMsg('history-msg');
  try {
    const r = await api('/history/settings', {
      method: 'PUT',
      body: { retention_days: days, record_requirement: $('cfg-history-req').checked },
    });
    $('history-count').textContent = `当前历史记录：${r.history_count} 条`;
    showMsg('history-msg', 'success', `已保存：保留 ${r.retention_days} 天，${r.record_requirement ? '记录' : '不记录'}需求描述原文`);
  } catch (err) {
    showMsg('history-msg', 'error', err.message);
  } finally {
    btn.disabled = false;
  }
}

async function clearHistory() {
  if (!confirm('确定清空所有查询历史记录吗？此操作不可恢复。')) return;
  const btn = $('btn-history-clear');
  btn.disabled = true;
  hideMsg('history-msg');
  try {
    const r = await api('/history', { method: 'DELETE' });
    $('history-count').textContent = '当前历史记录：0 条';
    toast(`已清空 ${r.deleted} 条历史记录`);
  } catch (err) {
    showMsg('history-msg', 'error', err.message);
  } finally {
    btn.disabled = false;
  }
}

async function fetchDatabaseList() {
  const btn = $('btn-db-list');
  btn.disabled = true;
  $('odbc-status').textContent = '正在获取数据库列表…';
  try {
    const r = await api('/config/odbc/databases', { method: 'POST', body: odbcForm() });
    const dbs = r.databases || [];
    const sel = $('cfg-database');
    const current = sel.value;
    const options = ['<option value="">请选择数据库实体</option>'];
    dbs.forEach((d) => options.push(`<option value="${esc(d)}">${esc(d)}</option>`));
    if (current && !dbs.includes(current)) {
      options.push(`<option value="${esc(current)}">${esc(current)}（当前已保存）</option>`);
    }
    sel.innerHTML = options.join('');
    if (current) {
      sel.value = current;
    } else if (dbs.length) {
      sel.value = dbs[0];
    }
    showMsg(
      'odbc-msg',
      'success',
      dbs.length
        ? `已获取 ${dbs.length} 个数据库：${dbs.join('、')}。请在「数据库实体」下拉框中选择。`
        : '未获取到可用的用户数据库。',
    );
  } catch (err) {
    showMsg('odbc-msg', 'error', err.message);
  } finally {
    btn.disabled = false;
    $('odbc-status').textContent = '';
  }
}

async function testOdbc() {
  const btn = $('btn-odbc-test');
  btn.disabled = true;
  $('odbc-status').textContent = '正在测试连接…';
  try {
    const r = await api('/config/odbc/test', { method: 'POST', body: odbcForm() });
    if (r.ok) {
      renderPermission(r.permission);
      const perm = r.permission || {};
      const bad = perm.login && perm.readonly === false;
      const permNote = perm.login
        ? `\n账号权限：${bad ? `可写（${(perm.writable_reasons || []).join('、')}），建议改用只读账号` : '只读，体检通过'}`
        : '';
      showMsg('odbc-msg', bad ? 'warn' : 'success', `连接成功\n服务器：${r.server}\n当前库：${r.database}\n版本：${r.version}${permNote}`);
    } else {
      showMsg('odbc-msg', 'error', r.error || '连接失败');
    }
  } catch (err) {
    showMsg('odbc-msg', 'error', err.message);
  } finally {
    btn.disabled = false;
    $('odbc-status').textContent = '';
  }
}

async function restoreOdbcSetup() {
  const ok = confirm(
    '恢复后将回到初始设置状态：清除已保存的数据库管理员账号密码，需要重新录入管理员账号（如 sa）和密码。\n\n当前只读连接在重新保存前仍可正常查询。确定恢复吗？',
  );
  if (!ok) return;
  const btn = $('btn-odbc-restore');
  btn.disabled = true;
  hideMsg('odbc-msg');
  try {
    await api('/config/odbc/restore-setup', { method: 'POST' });
    toast('已恢复为初始设置状态');
    await loadConfigTab();
    showMsg(
      'odbc-msg',
      'success',
      '已恢复：请填写数据库管理员账号和密码，点击“保存连接”后系统会重新创建/校验只读账号并切换到只读连接。',
    );
  } catch (err) {
    showMsg('odbc-msg', 'error', err.message);
  } finally {
    btn.disabled = false;
  }
}

async function saveOdbc() {
  const btn = $('btn-odbc-save');
  btn.disabled = true;
  try {
    const form = odbcForm();
    if (!isSetupLocked()) {
      if (!form.trusted_connection && (!form.username || !form.password)) {
        showMsg('odbc-msg', 'error', '请填写数据库管理员账号（如 sa）和密码');
        return;
      }
    }
    let r;
    try {
      r = await api('/config/odbc', { method: 'PUT', body: form });
    } catch (err) {
      if (err.status === 409) {
        const ok = confirm(`${err.message}\n\n确定仍要使用该账号保存吗？`);
        if (!ok) {
          showMsg('odbc-msg', 'error', '已取消保存：请改用只读账号（db_datareader）。');
          return;
        }
        r = await api('/config/odbc', { method: 'PUT', body: { ...form, allow_writable: true } });
      } else {
        throw err;
      }
    }
    renderPermission(r.permission);
    toast('数据库连接已保存');
    await loadConfigTab();
    await loadDbBadge();
    if (r.readonly_username) {
      showMsg(
        'odbc-msg',
        'success',
        `连接保存成功：只读账号（${r.readonly_username}）创建/校验成功，已切换为只读连接。`,
      );
    }
  } catch (err) {
    showMsg('odbc-msg', 'error', err.message);
  } finally {
    btn.disabled = false;
  }
}

async function testLlm() {
  const btn = $('btn-llm-test');
  btn.disabled = true;
  $('llm-status').textContent = '正在测试大模型连接…';
  try {
    const r = await api('/config/llm/test', { method: 'POST', body: llmForm() });
    if (r.ok) {
      showMsg('llm-msg', 'success', `大模型连接成功，返回：${r.reply}`);
    } else {
      showMsg('llm-msg', 'error', r.error || '大模型连接失败');
    }
  } catch (err) {
    showMsg('llm-msg', 'error', err.message);
  } finally {
    btn.disabled = false;
    $('llm-status').textContent = '';
  }
}

async function saveLlm() {
  const btn = $('btn-llm-save');
  btn.disabled = true;
  try {
    await api('/config/llm', { method: 'PUT', body: llmForm() });
    toast('大模型配置已保存');
    await loadConfigTab();
  } catch (err) {
    showMsg('llm-msg', 'error', err.message);
  } finally {
    btn.disabled = false;
  }
}

/* ------------------------------------------------------------------ */
/* 用户管理                                                            */
/* ------------------------------------------------------------------ */

async function loadUsers() {
  try {
    const data = await api('/users');
    state.usersCache = data.users || [];
    const selfId = state.user ? state.user.id : -1;
    const rows = state.usersCache
      .map(
        (u) => `<tr>
          <td class="nowrap mono">${esc(u.username)}</td>
          <td>${esc(u.display_name)}</td>
          <td><span class="pill ${u.role === 'admin' ? 'role-admin' : ''}">${u.role === 'admin' ? '管理员' : '普通用户'}</span></td>
          <td>${u.is_active ? '启用' : '<span class="muted">已停用</span>'}</td>
          <td class="nowrap">${esc(u.created_at || '')}</td>
          <td>
            <div class="ops">
              <button type="button" class="btn ghost small" data-op="reset" data-id="${u.id}">重置密码</button>
              ${
                u.id === selfId
                  ? '<span class="muted">当前登录</span>'
                  : `<button type="button" class="btn ghost small" data-op="toggle" data-id="${u.id}">${u.is_active ? '停用' : '启用'}</button>
                     <button type="button" class="btn danger small" data-op="delete" data-id="${u.id}">删除</button>`
              }
            </div>
          </td>
        </tr>`
      )
      .join('');
    $('users-table').querySelector('tbody').innerHTML =
      rows || '<tr><td colspan="6" class="muted">暂无用户</td></tr>';
  } catch (err) {
    toast(err.message, true);
  }
}

async function handleUserOp(ev) {
  const btn = ev.target.closest('button[data-op]');
  if (!btn) return;
  const id = Number(btn.dataset.id);
  const user = state.usersCache.find((u) => u.id === id);
  if (!user) return;
  const op = btn.dataset.op;
  try {
    if (op === 'reset') {
      const pwd = prompt(`为用户「${user.username}」设置新密码（至少 6 位）：`);
      if (!pwd) return;
      await api('/users/' + id, { method: 'PATCH', body: { password: pwd } });
      toast('密码已重置');
    } else if (op === 'toggle') {
      await api('/users/' + id, { method: 'PATCH', body: { is_active: !user.is_active } });
      toast(user.is_active ? '用户已停用' : '用户已启用');
    } else if (op === 'delete') {
      if (!confirm(`确定删除用户「${user.username}」吗？此操作不可恢复。`)) return;
      await api('/users/' + id, { method: 'DELETE' });
      toast('用户已删除');
    }
    await loadUsers();
  } catch (err) {
    toast(err.message, true);
  }
}

async function createUser() {
  const payload = {
    username: $('new-user-username').value.trim(),
    display_name: $('new-user-display').value.trim(),
    password: $('new-user-password').value,
    role: $('new-user-role').value,
  };
  if (!payload.username || !payload.password) {
    toast('请填写用户名和初始密码', true);
    return;
  }
  const btn = $('btn-create-user');
  btn.disabled = true;
  try {
    await api('/users', { method: 'POST', body: payload });
    toast(`已创建用户：${payload.username}`);
    $('new-user-username').value = '';
    $('new-user-display').value = '';
    $('new-user-password').value = '';
    await loadUsers();
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
}

/* ------------------------------------------------------------------ */
/* 修改密码 / 退出                                                     */
/* ------------------------------------------------------------------ */

function openPwdModal() {
  $('pwd-form').reset();
  hideMsg('pwd-error');
  $('pwd-modal').classList.remove('hidden');
  setTimeout(() => $('pwd-old').focus(), 0);
}

function closePwdModal() {
  $('pwd-modal').classList.add('hidden');
}

async function submitPassword(ev) {
  ev.preventDefault();
  const oldPwd = $('pwd-old').value;
  const newPwd = $('pwd-new').value;
  const confirmPwd = $('pwd-confirm').value;
  if (newPwd !== confirmPwd) {
    showMsg('pwd-error', 'error', '两次输入的新密码不一致');
    return;
  }
  try {
    await api('/auth/change-password', {
      method: 'POST',
      body: { old_password: oldPwd, new_password: newPwd },
    });
    closePwdModal();
    toast('密码已修改');
  } catch (err) {
    showMsg('pwd-error', 'error', err.message);
  }
}

async function logout() {
  try {
    await api('/auth/logout', { method: 'POST' });
  } catch (err) {
    /* 忽略退出异常 */
  }
  showLogin();
}

/* ------------------------------------------------------------------ */
/* 事件绑定与初始化                                                    */
/* ------------------------------------------------------------------ */

function bindEvents() {
  $('login-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    hideMsg('login-error');
    const btn = $('login-submit');
    btn.disabled = true;
    try {
      const data = await api('/auth/login', {
        method: 'POST',
        body: {
          username: $('login-username').value.trim(),
          password: $('login-password').value,
        },
        silent401: true,
      });
      $('login-password').value = '';
      enterApp(data.user);
    } catch (err) {
      showMsg('login-error', 'error', err.message);
    } finally {
      btn.disabled = false;
    }
  });

  $('btn-logout').addEventListener('click', logout);
  $('btn-change-pwd').addEventListener('click', openPwdModal);
  $('pwd-cancel').addEventListener('click', closePwdModal);
  $('pwd-form').addEventListener('submit', submitPassword);
  $('pwd-modal').addEventListener('click', (ev) => {
    if (ev.target === $('pwd-modal')) closePwdModal();
  });

  $('btn-generate').addEventListener('click', generateSql);
  $('btn-execute').addEventListener('click', executeQuery);
  $('btn-fix').addEventListener('click', fixSql);
  $('btn-plan-confirm').addEventListener('click', confirmPlan);
  $('btn-clarify-submit').addEventListener('click', submitClarifications);
  $('btn-find-tables').addEventListener('click', findTables);
  $('find-result').addEventListener('click', (ev) => {
    const btn = ev.target.closest('[data-add-table]');
    if (!btn) return;
    const name = btn.dataset.addTable;
    const input = $('gen-hints');
    const current = input.value.split(/[,，\s]+/).map((s) => s.trim()).filter(Boolean);
    if (!current.some((t) => t.toLowerCase() === name.toLowerCase())) {
      current.push(name);
      input.value = current.join(',');
      toast(`已加入限定表：${name}`);
    } else {
      toast('该表已在限定表中');
    }
  });

  $('meta-table-list').addEventListener('click', (ev) => {
    const item = ev.target.closest('.table-item');
    if (item) openTable(item.dataset.name);
  });
  let searchTimer = null;
  $('meta-search').addEventListener('input', () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(loadTables, 250);
  });
  $('btn-refresh-meta').addEventListener('click', refreshMetadata);

  $('btn-logs-refresh').addEventListener('click', loadLogs);
  $('btn-logs-clear').addEventListener('click', clearLogs);
  $('logs-category').addEventListener('change', loadLogs);
  $('logs-auto').addEventListener('change', () => {
    if (state.tab !== 'logs') return;
    if ($('logs-auto').checked) startLogTimer();
    else stopLogTimer();
  });

  $('cfg-trusted').addEventListener('change', syncTrusted);
  $('btn-db-list').addEventListener('click', fetchDatabaseList);
  $('btn-odbc-test').addEventListener('click', testOdbc);
  $('btn-odbc-save').addEventListener('click', saveOdbc);
  const restoreOdbcBtn = $('btn-odbc-restore');
  if (restoreOdbcBtn) restoreOdbcBtn.addEventListener('click', restoreOdbcSetup);
  $('btn-llm-test').addEventListener('click', testLlm);
  $('btn-llm-save').addEventListener('click', saveLlm);
  $('btn-history-save').addEventListener('click', saveHistorySettings);
  $('btn-history-clear').addEventListener('click', clearHistory);

  $('btn-create-user').addEventListener('click', createUser);
  $('users-table').querySelector('tbody').addEventListener('click', handleUserOp);
}

document.addEventListener('DOMContentLoaded', async () => {
  bindEvents();
  try {
    const data = await api('/auth/me', { silent401: true });
    enterApp(data.user);
  } catch (err) {
    showLogin();
  }
});
