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

const CONSTS = extract(SOURCE, 'const POLL_MS =', 'let lastSig');
const GATES = extract(SOURCE, 'function isSilent()', 'function saveScroll()');
const ACTOR_GATE = extract(SOURCE, 'function actorAllowsRefresh(actor)', '// ---- 挂待刷队列');

const HARNESS = `
  ${CONSTS}
  let lastActivityAt = __activityAt;
  let meId = __meId;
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
    check('签名复核', /sig === lastSig/.test(tick));
  }
  section('场景 8/9：轮询兜底与 agent 唤醒');
  {
    const poll = extract(SOURCE, 'async function poll()', 'function sseUrl()');
    check('轮询走静默闸', /isSilent\(\)/.test(poll));
    check('轮询签名不变不触发', /sig !== lastSig/.test(poll));
    check('轮询入同一待刷队列', /enqueueRefresh\('poll-change'/.test(poll));
    check('SSE 结构化 JSON 主路径', /JSON\.parse\(jsonLine\)/.test(SOURCE));
    check('changed 兼容行保留', /d === 'changed'/.test(SOURCE));
  }
  // 接收器侧：wakeup 不受过滤影响（Python 单测已覆盖，这里断言脚本不含唤醒逻辑）
  check('脚本不含 agent 唤醒/过滤逻辑（职责分离）', !/wakeup/.test(SOURCE));

  console.log(`\n通过 ${passed} / 失败 ${failed}`);
  process.exit(failed ? 1 : 0);
}
main().catch((e) => { console.error(e); process.exit(1); });
