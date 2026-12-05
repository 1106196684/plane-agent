// ==UserScript==
// @name         Plane 看板自动刷新（三闸静默版）
// @namespace    local-plane-agent
// @version      0.10-state-sig
// @description  只在「非我造成 + 我静默 30 秒 + 与当前项目相关 + 工单状态集合变动」时刷新：agent webhook SSE 结构化信号 + 断线轮询兜底，都走同一套闸门，避免编辑内容被刷掉
// @match        *://*/*
// @run-at       document-idle
// @grant        none
// ==/UserScript==
(function () {
  'use strict';

  // ---- 可调参数 ----
  const POLL_MS = 25000;          // SSE 断线兜底轮询间隔（20~30s）
  const SILENT_MS = 30000;        // 用户指定：连续静默 30 秒才算静默（主路径与轮询统一）
  const MAX_PENDING_MS = 5 * 60_000; // 静默阈值放宽到 30s 后，待刷队列上限相应放宽到 5 分钟
  const COOLDOWN_MS = 5000;       // 刷新冷却：刷完 5 秒内不再刷（防多事件连续刷）
  const QUEUE_TICK_MS = 2000;     // 待刷队列检查周期
  const DEBOUNCE_MS = 800;        // 真正的 reload 前置短去抖
  const SCROLL_KEY = 'plane-autorefresh:scroll';
  const ME_KEY = 'plane-autorefresh:me-id';
  const SSE_FAIL_LIMIT = 3;
  const DIAG = true;

  // SSE 端点与 token 分开配置：token 走 X-SSE-Token 头，脚本内不放任何明文 token。
  // 浏览器控制台配置一次：
  //   localStorage.setItem('plane-autorefresh:sse-token', '<你的 SSE token>');
  //   localStorage.setItem('plane-autorefresh:sse-url', 'http://127.0.0.1:8765/events');
  const SSE_URL_KEY = 'plane-autorefresh:sse-url';
  const SSE_TOKEN_KEY = 'plane-autorefresh:sse-token';
  const SSE_URL_FALLBACK = 'http://127.0.0.1:8765/events';
  // 浏览器脚本必须走前端端点 /api（session cookie 认证），/api/v1 只认 API token。
  const API_PREFIX = '/api';

  let lastSeenSig = null;   // poll 专用：数据变没变的检测基线，每轮 poll 更新，不参与刷新复核
  let lastReloadSig = null; // queueTick 专用：真正 reload 前的签名，复核只跟它比
  let pollCount = 0;
  let badge = null;
  let badgeTimer = null;
  let probeDone = false;
  let sseAbort = null;
  let sseFailures = 0;
  let pollTimer = null;
  let queueTimer = null;
  let meId = null;
  let meResolved = false;
  let lastActivityAt = Date.now();
  let pendingRefresh = null;   // { reason, project, entity, queuedAt } —— 延后不丢弃
  let lastReloadAt = 0;
  let sseLive = false;

  function log(...a) { if (DIAG) console.info('[plane-autorefresh]', ...a); }

  function setBadge(text, ok) {
    try {
      if (!badge) {
        badge = document.createElement('div');
        badge.setAttribute('data-plane-autorefresh', '1');
        badge.style.cssText = 'position:fixed;right:8px;bottom:8px;z-index:2147483647;'
          + 'font:12px/1.4 monospace;padding:4px 8px;border-radius:4px;'
          + 'color:#fff;background:#374151;box-shadow:0 1px 4px rgba(0,0,0,.3);'
          + 'pointer-events:none;max-width:340px;';
        (document.body || document.documentElement).appendChild(badge);
      }
      badge.textContent = text;
      badge.style.background = ok === false ? '#991b1b' : (ok === true ? '#065f46' : '#374151');
    } catch (_) {}
  }
  function flashBadge(text, ms) {
    setBadge(text, null);
    if (badgeTimer) clearTimeout(badgeTimer);
    badgeTimer = setTimeout(() => { if (badge) badge.remove(); badge = null; }, ms || 4000);
  }

  function refreshable() {
    return /\/(issues|cycles|modules|views)(\/|$)/.test(location.pathname)
        || /\/your-work(\/|$)/.test(location.pathname);
  }

  function parseCtx() {
    const m = location.pathname.match(/\/([^/]+)\/projects\/([^/?#]+)/i);
    return m ? { slug: decodeURIComponent(m[1]), pid: decodeURIComponent(m[2]) } : null;
  }

  // ---- 静默闸：任何用户活动都刷新时间戳；30 秒内有活动即视为忙 ----
  function touch() { lastActivityAt = Date.now(); }
  ['keydown', 'input', 'pointerdown', 'scroll', 'focusin'].forEach((evt) => {
    document.addEventListener(evt, touch, true);
  });
  function isSilent() { return Date.now() - lastActivityAt >= SILENT_MS; }

  function userIsBusy() {
    // 瞬时焦点/弹窗判断（保留原有能力）
    const el = document.activeElement;
    if (el && el !== document.body) {
      const tag = el.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true;
      if (el.isContentEditable) return true;
      if (el.closest('.ProseMirror')) return true;
      if (el.closest('[data-headlessui-state="open"]')) return true;
    }
    if (document.querySelector('[role="dialog"]:not([aria-hidden="true"])')) return true;
    // 静默闸：30 秒内有任何活动即忙
    return !isSilent();
  }

  // ---- 操作者闸：异步拿当前登录用户 ID，缓存到 localStorage ----
  async function resolveMe() {
    if (meResolved) return meId;
    meResolved = true;
    try {
      let cached = null;
      try { cached = localStorage.getItem(ME_KEY); } catch (_) {}
      if (cached) { meId = cached; return meId; }
      const r = await fetch('/api/users/me/', { credentials: 'same-origin', cache: 'no-store' });
      if (r.ok) {
        const me = await r.json();
        meId = me && me.id ? String(me.id) : null;
        if (meId) { try { localStorage.setItem(ME_KEY, meId); } catch (_) {} }
      }
    } catch (e) { log('resolveMe error', e && e.message ? e.message : e); }
    if (!meId) log('resolveMe failed: 操作者闸将保守跳过刷新');
    return meId;
  }
  resolveMe();

  function saveScroll() {
    try {
      const main = document.querySelector('main') || document.scrollingElement;
      sessionStorage.setItem(SCROLL_KEY, JSON.stringify({
        path: location.pathname,
        y: main ? main.scrollTop : window.scrollY,
        t: Date.now(),
      }));
    } catch (_) {}
  }

  function restoreScroll() {
    try {
      const raw = sessionStorage.getItem(SCROLL_KEY);
      if (!raw) return;
      const { path, y, t } = JSON.parse(raw);
      if (path !== location.pathname || Date.now() - t > 5 * 60_000) return;
      const loop = (n) => {
        const main = document.querySelector('main') || document.scrollingElement;
        if (main) { main.scrollTop = y; window.scrollTo(0, y); }
        if (n > 0) setTimeout(() => loop(n - 1), 300);
      };
      loop(5);
    } catch (_) {}
  }
  restoreScroll();

  function issuePath(ctx, prefix) {
    return `${prefix}/workspaces/${ctx.slug}/projects/${ctx.pid}/issues/`;
  }

  async function probe(ctx) {
    if (probeDone || !DIAG) return;
    probeDone = true;
    try {
      for (const p of ['/api', '/api/v1']) {
        const r = await fetch(issuePath(ctx, p) + '?per_page=1', {
          credentials: 'same-origin', cache: 'no-store',
        });
        log('probe', p, '=>', r.status);
      }
    } catch (e) { log('probe error', e && e.message ? e.message : e); }
  }

  async function fetchIssues(ctx) {
    const base = issuePath(ctx, API_PREFIX);
    const opts = { credentials: 'same-origin', cache: 'no-store' };
    const query = '?per_page=100&order_by=-updated_at';
    let r = await fetch(base + query, opts);
    if (!r.ok && (r.status === 400 || r.status === 422)) {
      r = await fetch(base + '?per_page=100', opts);
    }
    if (!r.ok) return null;
    return await r.json();
  }

  // ---- 状态签名：全脚本唯一的「变化判据」单点收口（SIG-1）----
  // 只取工单集合 + 每单的 state，按 id 排序消除 API 返回顺序抖动。
  // 刻意不含 updated_at：Plane 里写评论/改描述/改字段都会刷新它，但那些都不该触发看板刷新。
  // queueTick 复核与 poll 兜底都必须调用本函数，禁止各自内联拼串。
  function computeStateSig(list) {
    if (!Array.isArray(list)) return '';
    return list
      .map(x => ({ id: String(x.id || ''), state: String(x.state || x.state__name || '') }))
      .sort((a, b) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0))
      .map(x => `${x.id}:${x.state}`)
      .join('|');
  }

  // ---- 相关性闸：SSE 带 project 时须与当前项目一致；判不出就保守跳过 ----
  function relevantProject(projectId) {
    if (!projectId) return false;                 // 无 project 字段 → 保守跳过
    const ctx = parseCtx();
    if (!ctx) return false;                        // 当前页面解析不到项目 → 跳过
    if (String(projectId) !== String(ctx.pid)) {
      log('相关性闸：别的项目的变动，跳过', String(projectId).slice(0, 8), '!=', ctx.pid.slice(0, 8));
      return false;
    }
    return true;
  }

  // ---- 操作者闸：actor 为当前用户 → 跳过；拿不到 actor/me → 保守跳过 ----
  function actorAllowsRefresh(actor) {
    if (!actor) { log('操作者闸：无 actor，保守跳过'); return false; }
    if (!meId) { log('操作者闸：拿不到当前用户 ID，保守跳过'); return false; }
    if (String(actor) === String(meId)) {
      log('操作者闸：我自己改的，跳过');
      return false;
    }
    return true;
  }

  // ---- 挂待刷队列：不立即刷，延后到静默；超时丢弃，不堆积 ----
  function enqueueRefresh(reason, signal) {
    const project = signal && signal.project ? String(signal.project) : null;
    if (project && !relevantProject(project)) return;
    if (pendingRefresh) {
      // 已有待刷：保留最早的排队时间，只更新原因（合并为一次）
      pendingRefresh.reason = pendingRefresh.reason + '+' + reason;
      return;
    }
    pendingRefresh = { reason, project, entity: signal && signal.entity, queuedAt: Date.now() };
    log('待刷入队', reason, '静默', isSilent());
  }

  function handleSseSignal(sig) {
    if (!sig || typeof sig !== 'object') { log('SSE 非 JSON 帧，忽略'); return; }
    // 事件层早退（SIG-2）：评论只动 updated_at、不动工单状态，不入队。
    // 服务端广播逻辑不动——webhook 唤醒 agent 是另一个消费者，过滤只在前端脚本。
    if (sig.event === 'issue_comment') {
      log('事件闸：评论事件，状态未变，跳过');
      return;
    }
    if (!actorAllowsRefresh(sig.actor)) return;
    enqueueRefresh('sse-change', sig);
  }

  // ---- 队列检查：静默满 30s + !busy + 可见 + 冷却结束 → 刷一次 ----
  function queueTick() {
    if (!pendingRefresh) return;
    const age = Date.now() - pendingRefresh.queuedAt;
    if (age > MAX_PENDING_MS) {
      log('待刷超时丢弃', Math.round(age / 1000), 's');
      pendingRefresh = null;
      return;
    }
    if (!isSilent() || userIsBusy()) return;      // 用户还在操作 → 继续等待，不丢弃
    if (document.hidden) return;
    if (Date.now() - lastReloadAt < COOLDOWN_MS) return;
    if (!refreshable()) { pendingRefresh = null; return; }

    const ctx = parseCtx();
    if (!ctx) { pendingRefresh = null; return; }
    const job = pendingRefresh;
    pendingRefresh = null;

    // TOCTOU 二次检查：真正 reload 前再查一次静默与焦点
    if (!isSilent() || userIsBusy() || document.hidden) {
      log('TOCTOU：刷新瞬间用户又开始操作，取消刷新');
      return;
    }
    // 二次核对签名：事件到了但数据其实没变 → 不刷
    fetchIssues(ctx).then((rows) => {
      if (!rows) { log('签名复核：拿不到数据，放弃刷新'); return; }
      const list = Array.isArray(rows) ? rows : (rows.results || []);
      const sig = computeStateSig(list);
      if (lastReloadSig !== null && sig === lastReloadSig) {
        log('签名复核：工单状态集合相对上次刷新未变，放弃刷新');
        return;
      }
      lastReloadSig = sig;
      setTimeout(() => {
        // 三次检查（去抖后）
        if (!isSilent() || userIsBusy() || document.hidden) {
          log('去抖后用户恢复操作，取消刷新');
          return;
        }
        lastReloadAt = Date.now();
        saveScroll();
        log('reload:', job.reason);
        setBadge('检测到变化，刷新中…', true);
        location.reload();
      }, DEBOUNCE_MS);
    }).catch((e) => log('签名复核异常', e && e.message ? e.message : e));
  }
  queueTimer = setInterval(queueTick, QUEUE_TICK_MS);

  // ---- 轮询兜底：拿不到 actor，只用静默闸 + 相关性闸；签名不变不刷 ----
  let pollInFlight = false;
  async function poll() {
    if (pollInFlight) return;
    if (!refreshable()) {
      if (pollCount % 6 === 0) log('poll skipped: path not refreshable', location.pathname);
      pollCount++;
      return;
    }
    const ctx = parseCtx();
    if (!ctx) {
      log('poll skipped: cannot parse project ctx');
      pollCount++;
      return;
    }
    pollInFlight = true;
    try {
      await probe(ctx);
      const rows = await fetchIssues(ctx);
      if (!rows) { log('poll: no data'); return; }
      const list = Array.isArray(rows) ? rows : (rows.results || []);
      const sig = computeStateSig(list);
      setBadge(`AR ✓ ${list.length} 项 · ${lastSeenSig === null ? '基线' : '监测中'}`, true);
      if (lastSeenSig !== null && sig !== lastSeenSig) {
        // 轮询路径无 actor，用「静默闸 + 相关性闸 + 状态集合变动」入队，走同一队列
        if (!isSilent() || userIsBusy()) {
          log('poll: 状态变了但用户未静默，入队等待');
        }
        enqueueRefresh('poll-change', { project: ctx.pid, entity: null });
      }
      lastSeenSig = sig;
    } catch (e) {
      setBadge('AR: 请求异常 — 看 console', false);
      log('poll error:', e && e.message ? e.message : e);
    } finally {
      pollInFlight = false;
      pollCount++;
    }
  }

  function sseUrl() {
    try { return localStorage.getItem(SSE_URL_KEY) || SSE_URL_FALLBACK || ''; }
    catch (_) { return SSE_URL_FALLBACK || ''; }
  }
  function sseToken() {
    try { return localStorage.getItem(SSE_TOKEN_KEY) || ''; }
    catch (_) { return ''; }
  }
  function startPolling() {
    if (pollTimer) return;
    pollTimer = setInterval(poll, POLL_MS);
    log('polling fallback started', POLL_MS, 'ms');
  }
  function stopPolling() {
    if (!pollTimer) return;
    clearInterval(pollTimer);
    pollTimer = null;
    log('polling fallback stopped (SSE active)');
  }
  function scheduleReconnect() {
    setTimeout(() => { if (!sseAbort) connectSSE(); }, 30000);
  }

  // EventSource 不支持自定义头，改 fetch + ReadableStream 手动解析 SSE 帧。
  async function connectSSE() {
    const url = sseUrl();
    const token = sseToken();
    if (!url || !token) { startPolling(); poll(); return; }  // 未配置 = 纯轮询
    const abort = new AbortController();
    sseAbort = abort;
    try {
      const resp = await fetch(url, {
        method: 'GET', headers: { 'X-SSE-Token': token },
        signal: abort.signal, cache: 'no-store',
      });
      if (!resp.ok) throw new Error('HTTP ' + resp.status);
      if (!resp.body) throw new Error('no stream body');

      if (sseFailures > 0) flashBadge('AR ✓ SSE 已恢复', 3000);
      sseFailures = 0;
      stopPolling();
      sseLive = true;
      log('SSE connected', url);

      const reader = resp.body.getReader();
      const decoder = new TextDecoder();
      let buf = '';
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        buf = buf.replace(/\r\n/g, '\n');
        let cut;
        while ((cut = buf.indexOf('\n\n')) !== -1) {
          const frame = buf.slice(0, cut);
          buf = buf.slice(cut + 2);
          const dataLines = frame.split('\n')
            .filter((line) => line.startsWith('data:'))
            .map((line) => line.slice(5).trimStart());
          // 主路径：结构化 JSON 帧（接收器同时带 changed 兼容行）
          const jsonLine = dataLines.find((d) => d.startsWith('{'));
          if (jsonLine) {
            try { handleSseSignal(JSON.parse(jsonLine)); }
            catch (e) { log('SSE JSON 解析失败，保守跳过', e && e.message ? e.message : e); }
            continue;
          }
          // 兼容：老接收器只发 changed，无 actor → 操作者闸会保守跳过
          if (dataLines.some((d) => d === 'changed')) {
            log('SSE 兼容 changed 帧（无 actor，将保守跳过）');
            handleSseSignal(null);
          }
        }
      }
      throw new Error('stream closed');
    } catch (e) {
      if (abort.signal.aborted) return;
      sseFailures++;
      sseLive = false;
      log('SSE error', sseFailures, '/', SSE_FAIL_LIMIT, e && e.message ? e.message : e);
      sseAbort = null;
      if (sseFailures >= SSE_FAIL_LIMIT) {
        setBadge('AR: SSE 断线，回退轮询', false);
        startPolling();
        scheduleReconnect();
      } else {
        setTimeout(() => { if (!sseAbort) connectSSE(); }, 3000);
      }
    }
  }

  log('started', location.href, '| three gates: actor + silent(30s) + relevant',
      '| state-sig: id+state sorted, no updated_at',
      '| SSE first, poll fallback', POLL_MS / 1000, 's');
  flashBadge('AR v0.10 三闸+状态判据脚本已注入', 4000);
  connectSSE();
  poll();
})();
