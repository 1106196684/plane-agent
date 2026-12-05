// 油猴脚本三闸行为测试：把脚本里的纯判定函数提取出来，逐场景验证。
// 运行：node tests/userscript_three_gates.test.js
//
// 为什么提取函数而不是整脚本跑：脚本是 @grant none 的 IIFE，强依赖真实 DOM 与 SSE 流，
// 在 Node 里 stub 全部 DOM 反而会测到 stub 而非脚本。这里用 vm 只执行「闸门判定」片段，
// 该片段与脚本正文逐字一致（由 assertSourceMatches 保证），既能行为验证又不失真。
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const SCRIPT = path.join(__dirname, '..', 'scripts', 'userscript', 'plane-autorefresh.user.js');
const SOURCE = fs.readFileSync(SCRIPT, 'utf8');

let passed = 0, failed = 0;
function check(name, cond) {
  if (cond) { passed++; console.log('  ok  -', name); }
  else { failed++; console.log('  FAIL-', name); console.log('        expected true, got', cond); }
}
function section(t) { console.log('\n== ' + t + ' =='); }

// 从脚本正文抠出关键常量与闸门函数（逐字），保证测试用的就是脚本里的实现。
function extract(src, startMarker, endMarker) {
  const a = src.indexOf(startMarker);
  const b = src.indexOf(endMarker, a);
  if (a < 0 || b < 0) throw new Error('marker not found: ' + startMarker + ' / ' + endMarker);
  return src.slice(a, b);
}

const CONSTS = extract(SOURCE, 'const POLL_MS =', 'let lastSeenSig');
const GATES = extract(SOURCE, 'function isSilent()', 'function saveScroll()');
const ACTOR_GATE = extract(SOURCE, 'function actorAllowsRefresh(actor)', '// ---- 挂待刷队列');

const HARNESS = `
  ${CONSTS}
  let lastActivityAt = __activityAt;
  let meId = __meId, meResolved = true; // 桩住 resolveMe，避免异步 fetch 在测试里悬空
  const localStorage = { getItem: () => null, setItem: () => {} };
  function log() {}
  function touch() { lastActivityAt = Date.now(); }
  ${GATES}
  ${ACTOR_GATE}
  globalThis.API = { isSilent, userIsBusy, actorAllowsRefresh, touch,
                     SILENT_MS, MAX_PENDING_MS, COOLDOWN_MS, setMe: (m) => { meId = m; },
                     setActivity: (t) => { lastActivityAt = t; } };
`;

function buildGates({ meId = 'me-user', activityAt = Date.now() } = {}) {
  const sandbox = { __meId: meId, __activityAt: activityAt, Date, console: { info() {} },
                    document: { activeElement: null, hidden: false, querySelector: () => null } };
  vm.createContext(sandbox);
  vm.runInContext(HARNESS, sandbox);
  return sandbox.API;
}

// P1 回归：把脚本里的 poll / enqueueRefresh / queueTick 原样抠出来，在同一 VM 上下文
// 共享 lastSeenSig / lastReloadSig / pendingRefresh，驱动真实时序。源码断言看不到
// 「poll 写基线 → 复核被掐死」的跨函数状态污染，只有把函数真跑起来才能覆盖。
const FLOW = {
  sig: extract(SOURCE, 'function computeStateSig(list)', '// ---- 相关性闸'),
  relevant: extract(SOURCE, 'function relevantProject(projectId)', '// ---- 操作者闸'),
  enqueue: extract(SOURCE, 'function enqueueRefresh(reason, signal)', 'function handleSseSignal(sig)'),
  handle: extract(SOURCE, 'function handleSseSignal(sig)', '// ---- 队列检查'),
  tick: extract(SOURCE, 'function queueTick()', '// ---- 轮询兜底'),
  poll: extract(SOURCE, 'async function poll()', 'function sseUrl()'),
};

function buildFlow(overrides = {}) {
  const state = { now: 1000000, rows: [], timeouts: [], reloads: 0 };
  const sandbox = {
    __state: state,
    Date: { now: () => state.now },
    console: { info() {} },
    document: { hidden: false, activeElement: null, querySelector: () => null },
    location: { pathname: '/acme/projects/P1/issues/', reload: () => { state.reloads++; } },
    setTimeout: (fn, ms) => { state.timeouts.push({ fn, ms }); return state.timeouts.length; },
    setInterval: () => 0, // queueTick 片段附带脚本里的队列定时器注册，测试里不真跑
    Promise,
  };
  const harness = `
    ${CONSTS}
    let lastSeenSig = null, lastReloadSig = null, pendingRefresh = null;
    let lastActivityAt = __state.now, lastReloadAt = 0, pollInFlight = false, pollCount = 0;
    let meId = 'me-user', meResolved = true; // resolveMe 已被 GATES 片段带进来，桩住避免真发 fetch
    let probeDone = true, sseAbort = null, sseFailures = 0, pollTimer = null, queueTimer = null;
    let badge = null, badgeTimer = null, sseLive = false;
    const localStorage = { getItem: () => null, setItem: () => {} };
    function log() {}
    function setBadge() {}
    function saveScroll() {}
    function probe() { return Promise.resolve(); }
    function refreshable() { return true; }
    function parseCtx() { return { slug: 'acme', pid: 'P1' }; }
    function fetchIssues() { return Promise.resolve(__state.rows.slice()); }
    ${GATES}
    ${ACTOR_GATE}
    ${overrides.sig || FLOW.sig}
    ${FLOW.relevant}
    ${FLOW.enqueue}
    ${FLOW.handle}
    ${overrides.tick || FLOW.tick}
    ${overrides.poll || FLOW.poll}
    globalThis.API = {
      poll, queueTick, enqueueRefresh, handleSseSignal, computeStateSig,
      setRows: (rows) => { __state.rows = rows; },
      advance: (ms) => { __state.now += ms; },
      busy: () => { lastActivityAt = __state.now; },
      flush: () => { const q = __state.timeouts.splice(0); q.forEach((t) => t.fn()); },
      state: () => ({ lastSeenSig, lastReloadSig, pending: pendingRefresh, reloads: __state.reloads }),
    };
  `;
  vm.createContext(sandbox);
  vm.runInContext(harness, sandbox);
  return sandbox.API;
}

const ROWS_A = [{ id: 'i1', state__name: 'Ready for AI', updated_at: 't1' }];
const ROWS_B = [{ id: 'i1', state__name: 'AI Developing', updated_at: 't2' }];
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

async function main() {
  section('P0 真机字段与脚本实现一致性（源码断言）');
  check('SILENT_MS = 30s', /SILENT_MS\s*=\s*30000/.test(SOURCE));
  check('MAX_PENDING_MS = 5min', /MAX_PENDING_MS\s*=\s*5\s*\*\s*60_000/.test(SOURCE));
  check('COOLDOWN_MS = 5s', /COOLDOWN_MS\s*=\s*5000/.test(SOURCE));
  check('真实 actor 字段 activity.actor.id 在接收器收口',
    /activity\.get\(\"actor\"\)/.test(fs.readFileSync(path.join(__dirname, '..', 'plane_agent', 'adapter', 'webhook.py'), 'utf8')));
  // 只允许注释里的 <占位符> 示例；真实字面量 token 一律判失败
  const tokenWrites = [...SOURCE.matchAll(/setItem\(['"]plane-autorefresh:sse-token['"]\s*,\s*['"]([^'"]*)['"]/g)]
    .map((m) => m[1]).filter((v) => v && !v.includes('<'));
  check('无明文 token', tokenWrites.length === 0);

  section('场景 3：我自己改的 → 零刷新（操作者闸）');
  {
    const g = buildGates({ activityAt: Date.now() - 60000 });
    check('actor === 当前用户 → 拒绝', g.actorAllowsRefresh('me-user') === false);
  }
  section('场景 1/2：agent 改的 → 操作者闸放行，但静默未满 30s 不刷');
  {
    const g = buildGates({ activityAt: Date.now() });
    check('actor === agent（非我）→ 放行', g.actorAllowsRefresh('d1be38a0-agent') === true);
    check('刚活动过 → 非静默', g.isSilent() === false);
    check('非静默 → userIsBusy 为真', g.userIsBusy() === true);
    g.setActivity(Date.now() - 31000);
    check('静默满 30s → isSilent 真', g.isSilent() === true);
    check('静默满 30s → userIsBusy 假', g.userIsBusy() === false);
  }
  section('场景：拿不到 actor → 保守跳过（不误刷）');
  {
    const g = buildGates({ activityAt: Date.now() - 60000 });
    check('actor 为 null → 拒绝', g.actorAllowsRefresh(null) === false);
    g.setMe(null);
    check('拿不到当前用户 ID → 拒绝', g.actorAllowsRefresh('someone') === false);
  }
  section('场景 4/5：相关性闸');
  {
    // relevantProject 依赖 parseCtx + location；用源码断言保证「无 project 保守跳过」
    check('无 project 字段 → 跳过', /if\s*\(!projectId\)\s*return false/.test(SOURCE));
    check('当前页解析不到项目 → 跳过', /if\s*\(!ctx\)\s*return false/.test(SOURCE));
    check('项目不匹配 → 跳过', /String\(projectId\)\s*!==\s*String\(ctx\.pid\)/.test(SOURCE));
  }
  section('场景 6/7：队列合并、TOCTOU、签名复核、冷却');
  {
    const enqueue = extract(SOURCE, 'function enqueueRefresh(reason, signal)', 'function handleSseSignal(sig)');
    const tick = extract(SOURCE, 'function queueTick()', '// ---- 轮询兜底');
    check('已有待刷时合并而非重复入队', /if\s*\(pendingRefresh\)[\s\S]*pendingRefresh\.reason\s*=/.test(enqueue));
    check('超时丢弃', /age\s*>\s*MAX_PENDING_MS/.test(tick));
    check('未静默继续等待不丢弃', /if\s*\(!isSilent\(\)\s*\|\|\s*userIsBusy\(\)\)\s*return/.test(tick));
    check('TOCTOU 二次检查', /TOCTOU/.test(tick));
    check('冷却检查', /Date\.now\(\)\s*-\s*lastReloadAt\s*<\s*COOLDOWN_MS/.test(tick));
    check('签名复核用 lastReloadSig（与轮询基线隔离）', /sig === lastReloadSig/.test(tick));
    check('复核仅跟上次刷新签名比，不跟轮询基线比', !/sig === lastSig\b/.test(tick));
    check('真正 reload 前更新 lastReloadSig', /lastReloadSig = sig/.test(tick));
  }
  section('场景 8/9：轮询兜底与 agent 唤醒');
  {
    const poll = extract(SOURCE, 'async function poll()', 'function sseUrl()');
    check('轮询走静默闸', /isSilent\(\)/.test(poll));
    check('轮询签名不变不触发', /sig !== lastSeenSig/.test(poll));
    check('轮询问步到 lastSeenSig（不碰复核基线）', /lastSeenSig = sig/.test(poll));
    check('轮询不写 lastReloadSig（证明双变量隔离）', !/lastReloadSig/.test(poll));
    check('轮询入同一待刷队列', /enqueueRefresh\('poll-change'/.test(poll));
    check('SSE 结构化 JSON 主路径', /JSON\.parse\(jsonLine\)/.test(SOURCE));
    check('changed 兼容行保留', /d === 'changed'/.test(SOURCE));
  }
  section('SIG-1/SIG-2 源码断言：状态签名单点收口 + 评论事件早退');
  {
    const sigFn = FLOW.sig;
    const tick = FLOW.tick;
    const poll = FLOW.poll;
    check('computeStateSig 唯一函数存在', /function computeStateSig\(list\)/.test(sigFn));
    check('签名只取 id + state/state__name', /String\(x\.state \|\| x\.state__name \|\| ''\)/.test(sigFn));
    check('签名按 id 排序', /\.sort\(/.test(sigFn));
    check('签名函数体内无 updated_at', !/updated_at/.test(sigFn));
    check('签名函数体内无 title/desc/labels/assignee 等非状态字段',
      !/title|description|labels|assignee|priority/.test(sigFn));
    check('queueTick 复核调用 computeStateSig', /computeStateSig\(list\)/.test(tick) && !/updated_at/.test(tick));
    check('poll 检测调用 computeStateSig', /computeStateSig\(list\)/.test(poll) && !/updated_at/.test(poll));
    check('两处调用点都指向同一函数', (sigFn.match(/function computeStateSig/g) || []).length === 1);
    check('SSE 评论事件早退', /sig\.event === 'issue_comment'/.test(FLOW.handle));
    check('早退在 actor 闸之前', FLOW.handle.indexOf('issue_comment') < FLOW.handle.indexOf('actorAllowsRefresh'));
  }

  section('P1 端到端：轮询入队 → 复核 → 刷新（bug 修复验证）');
  {
    // 复现 bug 的三步：poll 发现 B、入队、poll 推进 lastSeenSig；随后复核必须仍放行
    const f = buildFlow();
    f.setRows(ROWS_A);
    await f.poll();
    check('首轮 poll 建 lastSeenSig 基线，不误入队', f.state().lastSeenSig !== null && !f.state().pending);
    f.setRows(ROWS_B);
    await f.poll();
    check('数据变化 → poll 入队 pendingRefresh', !!f.state().pending);
    check('poll 推进 lastSeenSig，不污染 lastReloadSig', f.state().lastSeenSig !== null && f.state().lastReloadSig === null);
    f.advance(31000); // 静默满 30s
    f.queueTick(); await settle();
    check('复核放行：lastReloadSig 已更新（旧 bug 下被掐在此处）', f.state().lastReloadSig !== null);
    f.flush(); // 执行去抖后的 reload 回调
    check('真实 reload 发生一次', f.state().reloads === 1);
  }
  section('P1 端到端对照：旧逻辑（poll 写复核基线）必须被本测试判失败');
  {
    // 变异体：把 poll 里的 lastSeenSig 换回 lastReloadSig，模拟修复前的写法
    const oldPoll = FLOW.poll.replace(/lastSeenSig/g, 'lastReloadSig');
    const f = buildFlow({ poll: oldPoll });
    f.setRows(ROWS_A); await f.poll();
    f.setRows(ROWS_B); await f.poll();
    f.advance(31000); f.queueTick(); await settle(); f.flush();
    check('旧逻辑下 reload 为 0（证明测试能抓到该 bug）', f.state().reloads === 0);
  }
  section('P1 端到端：签名复核仍拦截「事件到了但数据没变」');
  {
    const f = buildFlow();
    f.setRows(ROWS_A); await f.poll();
    // 先走完一次真实刷新，让复核基线 lastReloadSig 落定（null 表示本会话尚未刷过，首次应刷）
    f.enqueueRefresh('sse-change', { project: 'P1', entity: 'issue' });
    f.advance(31000); f.queueTick(); await settle(); f.flush();
    const baseline = f.state().lastReloadSig;
    check('首次刷新成功，lastReloadSig 落定', f.state().reloads === 1 && baseline !== null);
    // 数据没变，又来一个事件 → 复核应放弃
    f.enqueueRefresh('sse-change', { project: 'P1', entity: 'issue' });
    f.advance(31000); f.queueTick(); await settle(); f.flush();
    check('数据未变 → 复核放弃，reload 仍为 1', f.state().reloads === 1);
    check('复核放弃后 lastReloadSig 不被污染', f.state().lastReloadSig === baseline);
  }
  section('P1 端到端：入队 → 静默 → 复核 → 刷新 跨函数链路完整');
  {
    const f = buildFlow();
    f.enqueueRefresh('sse-change', { project: 'P1', entity: 'issue' });
    check('入队成功', !!f.state().pending);
    f.advance(31000); f.queueTick(); await settle(); f.flush();
    check('SSE 主路径也能走完刷新', f.state().reloads === 1);
    check('刷新后 lastReloadSig 落定', f.state().lastReloadSig !== null);
  }
  section('SIG-4 端到端场景 1：agent 连写 3 条评论、state 不变 → 0 次刷新');
  {
    const f = buildFlow();
    f.setRows(ROWS_A); await f.poll();
    for (let i = 0; i < 3; i++) {
      f.handleSseSignal({ event: 'issue_comment', action: 'created', actor: 'd1be38a0-agent', project: 'P1' });
    }
    check('评论事件不入队', !f.state().pending);
    f.advance(31000); f.queueTick(); await settle(); f.flush();
    check('3 条评论后零刷新', f.state().reloads === 0);
  }
  section('SIG-4 端到端场景 2：state A→B→C 中间夹评论 → 恰好刷新一次（多事件合并）');
  {
    const f = buildFlow();
    f.setRows([{ id: 'i1', state: 'Ready for AI', updated_at: 't1' }]); await f.poll();
    f.handleSseSignal({ event: 'issue', action: 'updated', actor: 'd1be38a0-agent', project: 'P1' });
    f.setRows([{ id: 'i1', state: 'AI Developing', updated_at: 't2' }]);
    f.handleSseSignal({ event: 'issue_comment', action: 'created', actor: 'd1be38a0-agent', project: 'P1' });
    f.handleSseSignal({ event: 'issue', action: 'updated', actor: 'd1be38a0-agent', project: 'P1' });
    f.setRows([{ id: 'i1', state: 'Human Review', updated_at: 't3' }]);
    f.advance(31000); f.queueTick(); await settle(); f.flush();
    check('多事件合并为恰好一次刷新', f.state().reloads === 1);
  }
  section('SIG-4 端到端场景 3：改标题/描述、state 不变 → 0 次刷新');
  {
    const f = buildFlow();
    f.setRows([{ id: 'i1', state: 'Ready for AI', title: 'old', description: 'old', updated_at: 't1' }]);
    await f.poll();
    // 先完成一次真实状态变动，让复核基线落定（null 表示尚未刷过，首次复核必然放行）
    f.setRows([{ id: 'i1', state: 'AI Developing', title: 'old', description: 'old', updated_at: 't2' }]);
    f.handleSseSignal({ event: 'issue', action: 'updated', actor: 'd1be38a0-agent', project: 'P1' });
    f.advance(31000); f.queueTick(); await settle(); f.flush();
    check('前置：state 变动已刷新一次', f.state().reloads === 1);
    // 现在只改标题/描述，state 不动
    f.advance(6000); // 越过冷却
    f.setRows([{ id: 'i1', state: 'AI Developing', title: 'new title', description: 'new desc', updated_at: 't3' }]);
    f.handleSseSignal({ event: 'issue', action: 'updated', actor: 'd1be38a0-agent', project: 'P1' });
    f.advance(31000); f.queueTick(); await settle(); f.flush();
    check('非 state 字段变化不刷新', f.state().reloads === 1);
  }
  section('SIG-4 端到端场景 4：新增工单（集合变化）→ 刷 1 次');
  {
    const f = buildFlow();
    f.setRows([{ id: 'i1', state: 'Ready for AI', updated_at: 't1' }]); await f.poll();
    f.setRows([
      { id: 'i1', state: 'Ready for AI', updated_at: 't1' },
      { id: 'i2', state: 'Ready for AI', updated_at: 't2' },
    ]);
    f.handleSseSignal({ event: 'issue', action: 'created', actor: 'd1be38a0-agent', project: 'P1' });
    f.advance(31000); f.queueTick(); await settle(); f.flush();
    check('集合新增刷一次', f.state().reloads === 1);
  }
  section('SIG-4 端到端场景 5：SSE 在线、用户自己改 state → 0 次刷新（actor 闸）');
  {
    const f = buildFlow();
    f.setRows([{ id: 'i1', state: 'Ready for AI', updated_at: 't1' }]); await f.poll();
    f.setRows([{ id: 'i1', state: 'AI Developing', updated_at: 't2' }]);
    f.handleSseSignal({ event: 'issue', action: 'updated', actor: 'me-user', project: 'P1' });
    check('自己改的 state 不入队', !f.state().pending);
    f.advance(31000); f.queueTick(); await settle(); f.flush();
    check('自己改 state 零刷新', f.state().reloads === 0);
  }
  section('SIG-4 端到端场景 6：轮询兜底、评论改 updated_at 不改 state → 0 次刷新');
  {
    const f = buildFlow();
    f.setRows([{ id: 'i1', state: 'Ready for AI', updated_at: 't1' }]); await f.poll();
    const sigBefore = f.state().lastSeenSig;
    // 模拟 agent 写评论：updated_at 与描述变了，但 state 没变
    f.setRows([{ id: 'i1', state: 'Ready for AI', updated_at: 't9', description: 'commented' }]);
    await f.poll();
    check('轮询状态签名不变', f.state().lastSeenSig === sigBefore);
    check('轮询未因评论入队', !f.state().pending);
    f.advance(31000); f.queueTick(); await settle(); f.flush();
    check('轮询路径零刷新', f.state().reloads === 0);
  }
  section('SIG-4 端到端场景 7：API 顺序因 updated_at 重排、集合与 state 不变 → 0 次刷新');
  {
    const f = buildFlow();
    const rows = [
      { id: 'i1', state: 'Ready for AI', updated_at: 't1' },
      { id: 'i2', state: 'AI Developing', updated_at: 't2' },
    ];
    f.setRows(rows); await f.poll();
    const sigBefore = f.state().lastSeenSig;
    // updated_at 翻转导致 API 顺序重排，但集合与 state 完全一致
    f.setRows([{ ...rows[1], updated_at: 't3' }, { ...rows[0], updated_at: 't4' }]);
    await f.poll();
    check('排序后状态签名不变', f.state().lastSeenSig === sigBefore);
    check('顺序重排未入队', !f.state().pending);
    f.advance(31000); f.queueTick(); await settle(); f.flush();
    check('顺序重排零刷新', f.state().reloads === 0);
  }
  section('SIG-4 端到端场景 8：state 变了但用户在打字 → 延后到静默后刷新');
  {
    const f = buildFlow();
    f.setRows([{ id: 'i1', state: 'Ready for AI', updated_at: 't1' }]); await f.poll();
    f.setRows([{ id: 'i1', state: 'AI Developing', updated_at: 't2' }]);
    f.handleSseSignal({ event: 'issue', action: 'updated', actor: 'd1be38a0-agent', project: 'P1' });
    f.busy(); // 用户开始打字
    f.queueTick(); await settle(); f.flush();
    check('打字期间不刷新', f.state().reloads === 0 && !!f.state().pending);
    f.advance(31000); // 静默满 30s
    f.queueTick(); await settle(); f.flush();
    check('静默后补刷一次', f.state().reloads === 1);
  }
  section('SIG-4 变异体对照：含 updated_at 或去 sort 的签名必须被判失败');
  {
    // 变异体 A：把「只投影 id+state」的签名恢复成含 updated_at 的旧写法。
    // 必须同时改两处：第一个 map 保留 updated_at，第二个 map 拼进签名——只改后者会因第一步投影丢字段而无效。
    const mutantA = FLOW.sig
      .replace("state: String(x.state || x.state__name || '') })",
               "state: String(x.state || x.state__name || ''), updated_at: x.updated_at })")
      .replace('.map(x => `${x.id}:${x.state}`)',
               '.map(x => `${x.id}:${x.state}:${x.updated_at}`)');
    check('变异体 A 构造成功（两处替换都命中）',
      mutantA !== FLOW.sig && /updated_at: x\.updated_at/.test(mutantA) && /\$\{x\.updated_at\}/.test(mutantA));
    const fa = buildFlow({ sig: mutantA });
    fa.setRows([{ id: 'i1', state: 'Ready for AI', updated_at: 't1' }]); await fa.poll();
    fa.setRows([{ id: 'i1', state: 'Ready for AI', updated_at: 't9' }]); await fa.poll();
    fa.advance(31000); fa.queueTick(); await settle(); fa.flush();
    check('变异体 A（含 updated_at）被抓：评论导致多刷', fa.state().reloads === 1);
    // 变异体 B：整行删掉 sort → 场景 7（顺序重排）会多刷一次
    const mutantB = FLOW.sig.replace(/\s*\.sort\(\(a, b\) => \(a\.id < b\.id \? -1 : a\.id > b\.id \? 1 : 0\)\)/, '');
    check('变异体 B 构造成功（替换命中）', mutantB !== FLOW.sig);
    const fb = buildFlow({ sig: mutantB });
    const rows = [
      { id: 'i1', state: 'Ready for AI', updated_at: 't1' },
      { id: 'i2', state: 'AI Developing', updated_at: 't2' },
    ];
    fb.setRows(rows); await fb.poll();
    fb.setRows([{ ...rows[1], updated_at: 't3' }, { ...rows[0], updated_at: 't4' }]); await fb.poll();
    fb.advance(31000); fb.queueTick(); await settle(); fb.flush();
    check('变异体 B（去 sort）被抓：顺序重排导致多刷', fb.state().reloads === 1);
  }
  // 接收器侧：wakeup 不受过滤影响（Python 单测已覆盖，这里断言脚本不含唤醒逻辑）
  check('脚本不含 agent 唤醒/过滤逻辑（职责分离）', !/wakeup/.test(SOURCE));

  console.log(`\n通过 ${passed} / 失败 ${failed}`);
  process.exit(failed ? 1 : 0);
}
main().catch((e) => { console.error(e); process.exit(1); });
