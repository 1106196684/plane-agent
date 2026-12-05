// ==UserScript==
// @name         Plane 看板自动刷新（变更检测版）
// @namespace    local-plane-agent
// @version      0.8-no-token-in-source
// @description  优先用 agent webhook SSE 秒级刷新(token 走 X-SSE-Token 请求头)；断线时回退 10 秒轮询。走前端 /api 端点用 session cookie 认证
// @match        *://*/*
// @run-at       document-idle
// @grant        none
// ==/UserScript==
(function () {
  'use strict';

  const POLL_MS = 10000;
  const DEBOUNCE_MS = 800;
  const SCROLL_KEY = 'plane-autorefresh:scroll';
  const SSE_FAIL_LIMIT = 3;
  const DIAG = true; // 验证通过后改 false 关闭 console 日志
  // SSE 端点与 token 分开配置：token 走 X-SSE-Token 请求头，不再出现在 URL 里。
  // 两者都从 localStorage 读；token 未配置 = 纯轮询兜底模式，脚本内不放任何明文 token。
  // 配置方法（浏览器控制台执行一次）：
  //   localStorage.setItem('plane-autorefresh:sse-token', '<你的 SSE token>');
  // 若改过端口/主机，另设 localStorage.setItem('plane-autorefresh:sse-url', 'http://127.0.0.1:8765/events');
  const SSE_URL_KEY = 'plane-autorefresh:sse-url';
  const SSE_TOKEN_KEY = 'plane-autorefresh:sse-token';
  const SSE_URL_FALLBACK = 'http://127.0.0.1:8765/events';
  // 关键：浏览器脚本必须走前端端点 /api（session cookie 认证）。
  // /api/v1 是给外部 API token 用的，浏览器只带 cookie 访问会 401。
  const API_PREFIX = '/api';

  let lastSig = null;
  let pending = null;
  let inFlight = false;
  let skipOrderBy = false;
  let pollCount = 0;
  let badge = null;
  let badgeTimer = null;
  let probeDone = false;
  let sseAbort = null;
  let sseFailures = 0;
  let pollTimer = null;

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

  function userIsBusy() {
    const el = document.activeElement;
    if (el && el !== document.body) {
      const tag = el.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true;
      if (el.isContentEditable) return true;
      if (el.closest('.ProseMirror')) return true;
      if (el.closest('[data-headlessui-state="open"]')) return true;
    }
    if (document.querySelector('[role="dialog"]:not([aria-hidden="true"])')) return true;
    return false;
  }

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

  // 一次性对比探测：确认 /api（前端）与 /api/v1（agent）在该登录态下的响应差异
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
    const query = skipOrderBy ? '?per_page=100' : '?per_page=100&order_by=-updated_at';
    let r = await fetch(base + query, opts);
    if (!r.ok && !skipOrderBy && (r.status === 400 || r.status === 422)) {
      skipOrderBy = true;
      log('order_by unsupported, degrading to plain query');
      r = await fetch(base + '?per_page=100', opts);
    }
    log('fetch =>', r.status, base + query);
    if (!r.ok) return null;
    return await r.json();
  }

  async function triggerReload(reason) {
    if (pending) return;
    pending = setTimeout(() => {
      pending = null;
      if (document.hidden) { log('reload skipped: tab hidden'); return; }
      if (!refreshable()) { log('reload skipped: not refreshable'); return; }
      if (userIsBusy()) { log('reload skipped: user busy'); return; }
      saveScroll();
      log('reload:', reason);
      setBadge('检测到变化，刷新中…', true);
      location.reload();
    }, DEBOUNCE_MS);
  }

  async function poll() {
    if (inFlight) return;
    if (!refreshable()) {
      if (pollCount % 6 === 0) log('poll skipped: path not refreshable', location.pathname);
      pollCount++;
      return;
    }
    const ctx = parseCtx();
    if (!ctx) {
      log('poll skipped: cannot parse project ctx from', location.pathname);
      setBadge('AR: 路径不匹配，解析不到项目ID', false);
      pollCount++;
      return;
    }
    inFlight = true;
    try {
      await probe(ctx);
      const rows = await fetchIssues(ctx);
      if (!rows) {
        setBadge('AR: /api 仍 401 — 检查是否登录了 Plane', false);
        log('poll: no data (401/403/network)');
        return;
      }
      const list = Array.isArray(rows) ? rows : (rows.results || []);
      // /api 端点不返回顶层 state 字段（旧 /api/v1 才有），改用 state__name 优先；
      // updated_at 在任何状态/字段变化都会更新，是签名主力。
      const sig = list.map(x => `${x.id}:${x.state__name || x.state || ''}:${x.updated_at || ''}`).join('|');
      if (pollCount % 6 === 0) {
        log('poll ok: rows=', list.length, 'sig=', sig.slice(0, 80) + (sig.length > 80 ? '…' : ''),
            'lastSig=', lastSig === null ? 'null(baseline)' : 'set');
      }
      setBadge(`AR ✓ ${list.length} 项 · ${lastSig === null ? '基线' : '监测中'}`, true);
      if (lastSig !== null && sig !== lastSig) triggerReload('data-changed');
      lastSig = sig;
    } catch (e) {
      setBadge('AR: 请求异常 — 看 console', false);
      log('poll error:', e && e.message ? e.message : e);
    } finally {
      inFlight = false;
      pollCount++;
    }
  }

  function sseUrl() {
    try {
      return localStorage.getItem(SSE_URL_KEY) || SSE_URL_FALLBACK || '';
    } catch (_) { return SSE_URL_FALLBACK || ''; }
  }

  function sseToken() {
    try {
      return localStorage.getItem(SSE_TOKEN_KEY) || '';
    } catch (_) { return ''; }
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

  // EventSource 不能自定义请求头，改用 fetch + ReadableStream 手动解析 SSE 帧。
  // token 放在 X-SSE-Token 头里，URL 保持干净。
  async function connectSSE() {
    const url = sseUrl();
    const token = sseToken();
    if (!url || !token) { startPolling(); poll(); return; }  // 未配置 = 纯轮询
    const abort = new AbortController();
    sseAbort = abort;
    try {
      const resp = await fetch(url, {
        method: 'GET',
        headers: { 'X-SSE-Token': token },
        signal: abort.signal,
        cache: 'no-store',
      });
      if (!resp.ok) throw new Error('HTTP ' + resp.status);
      if (!resp.body) throw new Error('no stream body');

      if (sseFailures > 0) flashBadge('AR ✓ SSE 已恢复', 3000);
      sseFailures = 0;
      stopPolling();
      log('SSE connected', url);

      const reader = resp.body.getReader();
      const decoder = new TextDecoder();
      let buf = '';
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        // SSE 以空行分帧；按 \n\n 切（兼容 \r\n\r\n）
        buf = buf.replace(/\r\n/g, '\n');
        let cut;
        while ((cut = buf.indexOf('\n\n')) !== -1) {
          const frame = buf.slice(0, cut);
          buf = buf.slice(cut + 2);
          const dataLines = frame.split('\n')
            .filter((line) => line.startsWith('data:'))
            .map((line) => line.slice(5).trimStart());
          if (dataLines.some((d) => d === 'changed')) {
            log('SSE event: changed');
            triggerReload('sse-change');
          }
        }
      }
      throw new Error('stream closed');
    } catch (e) {
      if (abort.signal.aborted) return;  // 主动断开，不计失败
      sseFailures++;
      log('SSE error', sseFailures, '/', SSE_FAIL_LIMIT,
          e && e.message ? e.message : e);
      sseAbort = null;
      if (sseFailures >= SSE_FAIL_LIMIT) {
        setBadge('AR: SSE 断线，回退轮询', false);
        startPolling();
        scheduleReconnect();
      } else {
        // 前几次失败快速重试（服务端可能还没起来）
        setTimeout(() => { if (!sseAbort) connectSSE(); }, 3000);
      }
    }
  }

  log('started', location.href, '| SSE first, poll fallback', POLL_MS / 1000, 's', '| prefix', API_PREFIX);
  flashBadge('AR v0.8 脚本已注入', 4000);
  connectSSE();
  poll();
})();
