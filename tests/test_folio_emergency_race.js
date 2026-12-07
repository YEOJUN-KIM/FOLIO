// FOLIO-UI-FINALIZE-02 regression: response ordering around the emergency stop, and emergency-button availability when the status is unknown.
// Runs the REAL paper-mvp.js in a vm with a fake DOM and DEFERRED fetch (the test decides when/in what order each reply arrives).
// Synthetic only: no network, DB, app, server or backend. Source file can be overridden for the before/after comparison: PAPER_JS=<path>.
// Every scenario runs twice: 'ts' = replies carry distinct server checked_at; 'tie' = checked_at absent/identical (ordering cannot come from the server).
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const source = fs.readFileSync(process.env.PAPER_JS || 'auto_trader/static/paper-mvp.js', 'utf8');
const flush = async () => { for (let i = 0; i < 4; i++) await new Promise(r => setImmediate(r)); };

function make() {
  const els = new Map(), pending = [], calls = [];
  const mk = sel => ({ sel, textContent: '', innerHTML: '', className: '', disabled: false, hidden: false, value: '', dataset: {}, style: {}, open: false, tabIndex: 0, attrs: {},
    classList: { toggle() {}, add() {}, remove() {} }, setAttribute(k, v) { this.attrs[k] = v; }, removeAttribute() {}, addEventListener() {}, after() {}, focus() {}, close() {}, showModal() {},
    insertAdjacentHTML() {}, getBoundingClientRect() { return { left: 0, width: 1 }; }, clientWidth: 1, offsetWidth: 1 });
  const $ = sel => { if (!els.has(sel)) els.set(sel, mk(sel)); return els.get(sel); };
  const m = { $, pending, calls, confirmAnswer: true };
  const ctx = {
    document: { querySelector: $, querySelectorAll: () => [], createElement: () => mk('new'), hidden: false }, window: { scrollTo() {} }, location: { replace() {} },
    FolioPagination: { paper: () => '' }, setInterval: () => 0, setTimeout: () => 0, clearTimeout() {}, confirm: () => m.confirmAnswer, console,
    fetch: (path, opts = {}) => {
      const label = (opts.method || 'GET') + ' ' + path; calls.push(label);
      if (path === '/auth/me') return Promise.resolve({ ok: true, status: 200, json: async () => ({ csrf_token: 'x' }) });
      return new Promise((res, rej) => pending.push({ label, res, rej, used: false }));
    },
  };
  vm.createContext(ctx);
  vm.runInContext(source + '\n;globalThis.T = { refresh, selectTab, getSt: () => st };', ctx, { filename: 'paper-mvp.js' });
  m.T = ctx.T;
  m.take = prefix => { const p = pending.find(x => !x.used && x.label.startsWith(prefix)); if (!p) throw new Error('no pending request ' + prefix + '; have ' + pending.filter(x => !x.used).map(x => x.label)); p.used = true; return p; };
  m.ok = (p, body) => p.res({ ok: true, status: 200, json: async () => body });
  m.http = p => p.res({ ok: false, status: 500, json: async () => ({ detail: '합성 오류' }) });
  m.net = p => p.rej(new TypeError('network down'));
  return m;
}

// ---- synthetic server states
const RUN = (state, label, running) => ({ state, label, running, message: '', held_symbols: [], blocked_reason: null, stop_note: '' });
const BASE = {
  ready_reason: null, real_data_verified: false, management_scope: 'AUTO', data_source: 'SYNTHETIC', emergency: null,
  account: { total_asset: '10000000', cash: '9000000', initial_cash: '10000000', holdings_value: '0', total_profit: '0', return_percent: '0', realized_profit: '0', unrealized_profit: '0', total_fees: '0' },
  pnl: { period: 'day', gain: '0', percent: '0', basis: 'b' }, settings: { budget: 5000000 }, risk: { new_buys_allowed: true, block_reason: null, invested_amount: '0' },
  holdings: [], trades: [], decisions: [], series: [] };
const KIND = { stopped: RUN('stopped', '일시정지', false), running: RUN('running', '자동매매 감시 중', true), emergency: RUN('emergency', '긴급정지', false) };
let MODE = 'ts';
// t = logical server time (seconds). 'ts': distinct checked_at per t. 'tie': the same checked_at for everything (ordering unknowable from the reply).
const S = (kind, t, over = {}) => Object.assign({}, BASE, { run: KIND[kind], emergency: kind === 'emergency' ? { at: 'x', unsaved: false } : null,
  checked_at: MODE === 'ts' ? new Date(Date.UTC(2026, 11, 6, 0, 0, t)).toISOString() : '2026-12-06T00:00:00Z' }, over);

async function boot(kind, t = 1, over = {}) {
  const m = make(); await flush();
  m.ok(m.take('GET /paper/mvp/status'), S(kind, t, over)); await flush();
  return m;
}
const view = m => ({ start: m.$('#start').disabled, pause: m.$('#pause').disabled, emergency: m.$('#emergency').disabled, reset: m.$('#emergency-reset').hidden,
  state: m.T.getSt() && m.T.getSt().run.state, label: m.$('#run-label').textContent + m.$('#run-label').innerHTML, label2: m.$('#emergency').textContent });
const noAuto = m => m.calls.filter(c => !c.startsWith('GET '));   // every mutation actually sent (GETs are reads)

// ---- scenarios: each returns after asserting; names are stable IDs for before/after comparison
const SC = [];
const sc = (id, fn) => SC.push({ id, fn });

// (1) delayed pre-stop GET must not overwrite a confirmed emergency
sc('R1 late pre-stop GET success AFTER confirmed stop keeps latch', async () => {
  const m = await boot('stopped', 1);
  const refreshing = m.T.refresh(); await flush(); const g1 = m.take('GET /paper/mvp/status');        // issued before the stop
  const click = m.$('#emergency').onclick(); await flush(); const p = m.take('POST /paper/mvp/emergency-stop');
  m.ok(p, S('emergency', 3)); await click; await flush();
  assert.deepEqual([view(m).state, view(m).start, view(m).reset], ['emergency', true, false], 'latched after confirmed stop');
  m.ok(g1, S('stopped', 2)); await refreshing; await flush();                                            // pre-stop snapshot arrives late
  const v = view(m); assert.deepEqual([v.state, v.start, v.reset], ['emergency', true, false], 'stale GET must not clear latch / enable Start: ' + JSON.stringify(v));
});
sc('R2 late pre-stop GET success BEFORE stop reply: Start stays locked, latch wins', async () => {
  const m = await boot('stopped', 1);
  const refreshing = m.T.refresh(); await flush(); const g1 = m.take('GET /paper/mvp/status');
  const click = m.$('#emergency').onclick(); await flush(); const p = m.take('POST /paper/mvp/emergency-stop');
  m.ok(g1, S('stopped', 2)); await refreshing; await flush();                                            // pre-stop GET lands while the stop is still in flight
  assert.equal(m.$('#start').disabled, true, 'Start must stay disabled while an emergency request is unresolved');
  assert.equal(m.$('#emergency').disabled, true, 'emergency button disabled only while its own request is in flight');
  m.ok(p, S('emergency', 3)); await click; await flush();
  const v = view(m); assert.deepEqual([v.state, v.start, v.reset], ['emergency', true, false]);
});
sc('R3 late pre-stop GET ERROR after confirmed stop is ignored (latch view kept)', async () => {
  const m = await boot('stopped', 1);
  const refreshing = m.T.refresh(); await flush(); const g1 = m.take('GET /paper/mvp/status');
  const click = m.$('#emergency').onclick(); await flush(); m.ok(m.take('POST /paper/mvp/emergency-stop'), S('emergency', 3)); await click; await flush();
  m.http(g1); await refreshing; await flush();
  const v = view(m); assert.deepEqual([v.state, v.start, v.reset], ['emergency', true, false], 'stale error must not replace the confirmed latch view: ' + JSON.stringify(v));
  assert.ok(!/상태 확인 실패/.test(v.label), 'no failure label for a stale error');
});
sc('R4 GET issued AFTER the stop that fails -> fail closed, latch kept, emergency enabled, no auto action', async () => {
  const m = await boot('stopped', 1);
  const click = m.$('#emergency').onclick(); await flush(); m.ok(m.take('POST /paper/mvp/emergency-stop'), S('emergency', 3)); await click; await flush();
  const refreshing = m.T.refresh(); await flush(); m.net(m.take('GET /paper/mvp/status')); await refreshing; await flush();
  const v = view(m); assert.deepEqual([v.start, v.pause, v.reset, v.emergency], [true, true, true, false], 'unknown: ordinary actions off, emergency available: ' + JSON.stringify(v));
  assert.equal(m.T.getSt().run.state, 'emergency', 'retained latch is not cleared by an error');
  assert.deepEqual(noAuto(m), ['POST /paper/mvp/emergency-stop'], 'no automatic start/stop/reset');
  // recovery: next valid latched status restores the latched view
  const r2 = m.T.refresh(); await flush(); m.ok(m.take('GET /paper/mvp/status'), S('emergency', 5)); await r2; await flush();
  assert.deepEqual([view(m).reset, view(m).emergency, view(m).start], [false, true, true]);
});
// (3) mutation replies
sc('R5 delayed NORMAL mutation success (start) after confirmed stop is not applied', async () => {
  const m = await boot('stopped', 1);
  m.$('#start').onclick(); await flush(); const startReq = m.take('POST /paper/mvp/start');
  const click = m.$('#emergency').onclick(); await flush(); const p = m.take('POST /paper/mvp/emergency-stop');
  m.ok(p, S('emergency', 4)); await click; await flush();
  m.ok(startReq, S('running', 3)); await flush();                                                       // server handled start BEFORE the stop
  const v = view(m); assert.deepEqual([v.state, v.start, v.reset, v.pause], ['emergency', true, false, true], 'start reply must not overwrite the latch: ' + JSON.stringify(v));
});
sc('R6 delayed settings-save success after confirmed stop is not applied', async () => {
  const m = await boot('stopped', 1);
  m.$('#settings-form').onsubmit({ preventDefault() {} }); await flush(); const put = m.take('PUT /paper/mvp/settings');
  const click = m.$('#emergency').onclick(); await flush(); m.ok(m.take('POST /paper/mvp/emergency-stop'), S('emergency', 4)); await click; await flush();
  m.ok(put, S('stopped', 3, { settings: { budget: 5000000 } })); await flush();
  const v = view(m); assert.deepEqual([v.state, v.start, v.reset], ['emergency', true, false], 'settings reply must not overwrite the latch: ' + JSON.stringify(v));
});
sc('R7 out-of-order control + settings replies: the older one never overwrites the newer', async () => {
  const m = await boot('running', 1);
  m.$('#pause').onclick(); await flush(); const pause = m.take('POST /paper/mvp/stop');
  m.$('#settings-form').onsubmit({ preventDefault() {} }); await flush(); const put = m.take('PUT /paper/mvp/settings');
  m.ok(pause, S('stopped', 3)); await flush();
  m.ok(put, S('running', 2)); await flush();                                                             // handled earlier on the server, arrives last
  assert.equal(m.T.getSt().run.state, 'stopped', 'older settings reply must not resurrect running');
});
sc('R8 explicit reset (valid current response) is accepted and clears the latch; Start is NOT triggered', async () => {
  const m = await boot('emergency', 1);
  assert.equal(m.$('#emergency-reset').hidden, false);
  const click = m.$('#emergency-reset').onclick(); await flush(); const p = m.take('POST /paper/mvp/emergency-reset');
  m.ok(p, S('stopped', 3)); await click; await flush();
  const v = view(m); assert.deepEqual([v.state, v.reset, v.start], ['stopped', true, false]);
  assert.deepEqual(noAuto(m), ['POST /paper/mvp/emergency-reset'], 'reset only; start never called');
});
sc('R9 fresh authoritative GET issued after stop showing a reset elsewhere is accepted', async () => {
  const m = await boot('stopped', 1);
  const click = m.$('#emergency').onclick(); await flush(); m.ok(m.take('POST /paper/mvp/emergency-stop'), S('emergency', 3)); await click; await flush();
  const r = m.T.refresh(); await flush(); m.ok(m.take('GET /paper/mvp/status'), S('stopped', 5)); await r; await flush();
  assert.deepEqual([view(m).state, view(m).reset], ['stopped', true]);
});
sc('R10 stale latched GET after a valid reset: server time decides when available, otherwise the latch is never dropped (fail safe)', async () => {
  const m = await boot('emergency', 1);
  const old = m.T.refresh(); await flush(); const g1 = m.take('GET /paper/mvp/status');                  // issued before the reset
  const click = m.$('#emergency-reset').onclick(); await flush(); m.ok(m.take('POST /paper/mvp/emergency-reset'), S('stopped', 4)); await click; await flush();
  m.ok(g1, S('emergency', 2)); await old; await flush();
  if (MODE === 'ts') assert.equal(m.T.getSt().run.state, 'stopped', 'older server snapshot is rejected');
  else assert.equal(m.T.getSt().run.state, 'emergency', 'without server time a latched reply is admitted (safe direction; next poll corrects)');
});
sc('R11 repeated stop while the first is in flight sends ONE request; a later retry after settle is allowed', async () => {
  const m = await boot('stopped', 1);
  const c1 = m.$('#emergency').onclick(), c2 = m.$('#emergency').onclick(); await flush();
  assert.equal(m.calls.filter(c => c === 'POST /paper/mvp/emergency-stop').length, 1, 'only one in-flight emergency request');
  m.ok(m.take('POST /paper/mvp/emergency-stop'), S('emergency', 3)); await c1; await c2; await flush();
  assert.equal(view(m).state, 'emergency');
});
// (4) recovery
sc('R12 recovery PUT in flight locks ordinary actions; stale pre-PUT GET does not re-show the repair after the fresh status', async () => {
  const m = await boot('stopped', 1, { management_scope: 'ALL' });
  assert.equal(m.$('#scope-recover').hidden, false);
  const old = m.T.refresh(); await flush(); const g1 = m.take('GET /paper/mvp/status');
  const click = m.$('#scope-recover').onclick(); await flush(); const put = m.take('PUT /paper/management');
  assert.equal(m.$('#start').disabled, true, 'Start locked while the recovery request is unresolved');
  m.ok(put, {}); await flush(); const g2 = m.take('GET /paper/mvp/status');
  m.ok(g2, S('stopped', 4, { management_scope: 'AUTO' })); await click; await flush();
  m.ok(g1, S('stopped', 2, { management_scope: 'ALL' })); await old; await flush();
  assert.deepEqual([m.$('#scope-recover').hidden, m.$('#start').disabled], [true, false], 'stale ALL ignored; repaired AUTO state kept');
});
sc('R13 failed recovery with unknown outcome (network) keeps Start locked until a fresh status', async () => {
  const m = await boot('stopped', 1, { management_scope: 'ALL' });
  const click = m.$('#scope-recover').onclick(); await flush(); m.net(m.take('PUT /paper/management')); await click; await flush();
  assert.equal(m.$('#start').disabled, true);
  const r = m.T.refresh(); await flush(); m.ok(m.take('GET /paper/mvp/status'), S('stopped', 5)); await r; await flush();
  assert.equal(m.$('#start').disabled, false, 'fresh authoritative status releases the lock');
});
// (5) normal behaviour must be unchanged
sc('R14 normal start / pause / settings flow unchanged', async () => {
  const m = await boot('stopped', 1);
  assert.deepEqual([m.$('#start').disabled, m.$('#pause').disabled], [false, true]);
  m.$('#start').onclick(); await flush(); m.ok(m.take('POST /paper/mvp/start'), S('running', 2)); await flush();
  assert.deepEqual([view(m).state, m.$('#start').disabled, m.$('#pause').disabled], ['running', true, false]);
  m.$('#pause').onclick(); await flush(); m.ok(m.take('POST /paper/mvp/stop'), S('stopped', 3)); await flush();
  assert.deepEqual([view(m).state, m.$('#start').disabled, m.$('#pause').disabled], ['stopped', false, true]);
  m.$('#settings-form').onsubmit({ preventDefault() {} }); await flush(); m.ok(m.take('PUT /paper/mvp/settings'), S('stopped', 4, { settings: { budget: 5000000 } })); await flush();
  assert.deepEqual([view(m).state, m.$('#start').disabled], ['stopped', false]);
});
sc('R15 rejected normal mutation (HTTP error) leaves state and does not lock forever', async () => {
  const m = await boot('stopped', 1);
  m.$('#start').onclick(); await flush(); m.http(m.take('POST /paper/mvp/start')); await flush(); await flush();
  assert.deepEqual([view(m).state, m.$('#start').disabled], ['stopped', false], 'definite rejection: nothing changed, Start usable again');
});
sc('R16 Start locked while its own request is unresolved; network failure keeps it locked until a fresh status', async () => {
  const m = await boot('stopped', 1);
  m.$('#start').onclick(); await flush();
  assert.equal(m.$('#start').disabled, true, 'locked while in flight (no double start)');
  m.net(m.take('POST /paper/mvp/start')); await flush(); await flush();
  assert.equal(m.$('#start').disabled, true, 'outcome unknown after a network failure');
  const r = m.T.refresh(); await flush(); m.ok(m.take('GET /paper/mvp/status'), S('stopped', 5)); await r; await flush();
  assert.equal(m.$('#start').disabled, false, 'fresh authoritative status releases the lock');
});
// (6) failClosed / emergency availability
sc('F1 status error while latched re-enables the emergency button and the real request path works', async () => {
  const m = await boot('emergency', 1);
  assert.equal(m.$('#emergency').disabled, true, 'precondition: confirmed latch disables the button');
  const r = m.T.refresh(); await flush(); m.http(m.take('GET /paper/mvp/status')); await r; await flush();
  assert.equal(m.$('#emergency').disabled, false, 'unknown status: emergency stop must be available'); assert.equal(m.$('#emergency').textContent, '긴급정지');
  assert.deepEqual([m.$('#start').disabled, m.$('#pause').disabled, m.$('#emergency-reset').hidden], [true, true, true]);
  const before = m.calls.length; const click = m.$('#emergency').onclick(); await flush();
  assert.equal(m.calls[before], 'POST /paper/mvp/emergency-stop', 'actual request path'); m.ok(m.take('POST /paper/mvp/emergency-stop'), S('emergency', 4)); await click; await flush();
  assert.equal(view(m).state, 'emergency');
});
sc('F2 invalid (run:null) reply while latched also re-enables emergency', async () => {
  const m = await boot('emergency', 1);
  const r = m.T.refresh(); await flush(); m.ok(m.take('GET /paper/mvp/status'), S('emergency', 2, { run: null })); await r; await flush();
  assert.deepEqual([m.$('#emergency').disabled, m.$('#start').disabled], [false, true]);
});
sc('F3 while the emergency request itself is in flight a status error keeps the button disabled', async () => {
  const m = await boot('stopped', 1);
  const r = m.T.refresh(); await flush(); const g = m.take('GET /paper/mvp/status');
  const click = m.$('#emergency').onclick(); await flush(); const p = m.take('POST /paper/mvp/emergency-stop');
  m.net(g); await r; await flush();
  assert.deepEqual([m.$('#emergency').disabled, m.$('#start').disabled], [true, true], 'no second request while one is pending');
  m.ok(p, S('emergency', 5)); await click; await flush();
});
sc('F4 failed emergency request (network) leaves unknown state: Start locked, emergency available, status re-read', async () => {
  const m = await boot('stopped', 1);
  const click = m.$('#emergency').onclick(); await flush(); m.net(m.take('POST /paper/mvp/emergency-stop')); await flush();
  const g = m.take('GET /paper/mvp/status'); m.net(g); await click; await flush();
  assert.deepEqual([m.$('#emergency').disabled, m.$('#start').disabled], [false, true]);
});
sc('F5 loading (no status yet): emergency button available, Start disabled, nothing sent automatically', async () => {
  const m = make(); await flush();
  assert.deepEqual([m.$('#emergency').disabled, m.$('#start').disabled], [false, true]); assert.deepEqual(noAuto(m), []);
});

// (7) server clock regression: a confirmed latch must never be refused because its checked_at is older than the shown snapshot
sc('C1 server clock regressed: latched POST reply (older checked_at) still latches the page', async () => {
  const m = await boot('stopped', 10);
  const click = m.$('#emergency').onclick(); await flush(); m.ok(m.take('POST /paper/mvp/emergency-stop'), S('emergency', 5)); await click; await flush();
  const v = view(m); assert.deepEqual([v.state, v.start, v.reset], ['emergency', true, false], 'latched reply must be applied even when server time went backwards: ' + JSON.stringify(v));
});
sc('C2 server clock regressed: latched GET (older checked_at) latches the page', async () => {
  const m = await boot('running', 10);
  const r = m.T.refresh(); await flush(); m.ok(m.take('GET /paper/mvp/status'), S('emergency', 5)); await r; await flush();
  assert.equal(view(m).state, 'emergency', 'a latched status is never dropped for an older checked_at'); assert.equal(view(m).start, true);
});
sc('C3 server clock regressed: NON-latched older reply never clears a latch', async () => {
  const m = await boot('emergency', 10);
  const r = m.T.refresh(); await flush(); m.ok(m.take('GET /paper/mvp/status'), S('stopped', 5)); await r; await flush();
  if (MODE === 'ts') assert.equal(view(m).state, 'emergency', 'older non-latched snapshot refused'); 
});
sc('C4 missing checked_at on a latched reply is admitted (fail safe)', async () => {
  const m = await boot('running', 10);
  const click = m.$('#emergency').onclick(); await flush(); m.ok(m.take('POST /paper/mvp/emergency-stop'), S('emergency', 11, { checked_at: undefined })); await click; await flush();
  assert.equal(view(m).state, 'emergency');
});
sc('C5 unsaved latch (DB failure) keeps retry available and warning', async () => {
  const m = await boot('running', 10);
  const click = m.$('#emergency').onclick(); await flush(); m.ok(m.take('POST /paper/mvp/emergency-stop'), S('emergency', 11, { emergency: { at: 'x', unsaved: true } })); await click; await flush();
  assert.deepEqual([view(m).state, view(m).emergency, view(m).reset, view(m).start], ['emergency', false, true, true], 'unsaved: retry enabled, no reset, no start');
});

sc('C6 refused settings reply never claims a save: neutral text, no success toast, Start locked until a fresh status', async () => {
  const m = await boot('stopped', 10);
  m.$('#settings-form').onsubmit({ preventDefault() {} }); await flush(); const put = m.take('PUT /paper/mvp/settings');
  m.ok(put, S('stopped', 5, { settings: { budget: 5000000 } })); await flush();   // older server time (non-latched) -> refused
  const txt = m.$('#settings-error').textContent;
  if (MODE === 'ts') { assert.ok(/처리되었을 수 있으나/.test(txt) && /저장되었다고 보지/.test(txt), 'neutral unknown-outcome notice: ' + txt); assert.ok(!/저장·적용했습니다/.test(m.$('#toast').textContent), 'no success toast'); }
  if (MODE === 'ts') { m.ok(m.take('GET /paper/mvp/status'), S('stopped', 11)); await flush(); }
  assert.equal(view(m).state, 'stopped');
});

sc('S1 management_scope missing / unknown / non-AUTO keeps Start disabled (fail closed); AUTO enables it', async () => {
  for (const [scope, expectDisabled] of [[undefined, true], [null, true], ['', true], ['ALL', true], ['AUTO', false]]) {
    const m = await boot('stopped', 1, { management_scope: scope });
    assert.equal(m.$('#start').disabled, expectDisabled, 'scope=' + JSON.stringify(scope));
    assert.deepEqual(noAuto(m), [], 'no automatic action');
  }
});

sc('C7 (codex P1-1) emergency POST reply with regressed server time is shown even after a later-issued poll was applied', async () => {
  const m = await boot('stopped', 10);
  const click = m.$('#emergency').onclick(); await flush(); const p = m.take('POST /paper/mvp/emergency-stop');
  const r = m.T.refresh(); await flush(); m.ok(m.take('GET /paper/mvp/status'), S('stopped', 10)); await r; await flush();
  m.ok(p, S('emergency', 5)); await click; await flush();
  const v = view(m); assert.deepEqual([v.state, v.start, v.reset], ['emergency', true, false], 'confirmed stop must latch the page: ' + JSON.stringify(v));
});
sc('C8 (codex P1-2) old-issued latched GET arriving after a newer latched one does not let a stale non-latched GET clear the latch', async () => {
  for (const over of [{}, { checked_at: undefined }]) {
    const m = await boot('stopped', 1, over);
    const r1 = m.T.refresh(); await flush(); const g1 = m.take('GET /paper/mvp/status');
    const r2 = m.T.refresh(); await flush(); const g2 = m.take('GET /paper/mvp/status');
    const r3 = m.T.refresh(); await flush(); const g3 = m.take('GET /paper/mvp/status');
    m.ok(g3, S('emergency', 4, over)); await r3; await flush();
    m.ok(g1, S('emergency', 3, over)); await r1; await flush();
    m.ok(g2, S('stopped', 2, over)); await r2; await flush();
    const v = view(m); assert.deepEqual([v.state, v.start, v.reset], ['emergency', true, false], 'stale GET must not clear latch: ' + JSON.stringify(v));
  }
});

sc('C9 (codex P1-3) a GET issued BEFORE the latch was shown cannot clear it, whatever the delivery order', async () => {
  for (const over of [{}, { checked_at: undefined }]) {
    const m = await boot('stopped', 1, over);
    const r1 = m.T.refresh(); await flush(); const g1 = m.take('GET /paper/mvp/status');
    const r2 = m.T.refresh(); await flush(); const g2 = m.take('GET /paper/mvp/status');
    const r3 = m.T.refresh(); await flush(); const g3 = m.take('GET /paper/mvp/status');
    m.ok(g2, S('stopped', 2, over)); await r2; await flush();
    m.ok(g1, S('emergency', 3, over)); await r1; await flush();
    m.ok(g3, S('stopped', 4, over)); await r3; await flush();
    const v = view(m); assert.deepEqual([v.state, v.start, v.reset], ['emergency', true, false], 'pre-latch GET must not clear the latch: ' + JSON.stringify(v));
  }
});
sc('C10 (codex P1-4) a refused mutation reply keeps Start/Pause locked until a fresh status is applied', async () => {
  if (MODE !== 'ts') return;
  const m = await boot('stopped', 10);
  m.$('#start').onclick(); await flush(); const req = m.take('POST /paper/mvp/start');
  m.ok(req, S('running', 5)); await flush();                       // older server time -> refused
  assert.deepEqual([m.$('#start').disabled, m.$('#pause').disabled], [true, true], 'locked while the reconciliation GET is pending');
  m.ok(m.take('GET /paper/mvp/status'), S('stopped', 11)); await flush();
  assert.equal(m.$('#start').disabled, false, 'fresh status releases the lock');
});

sc('C11 (codex P1-5) a NON-latched reply to an emergency-stop request never clears a confirmed latch', async () => {
  const m = await boot('emergency', 1);
  const r = m.T.refresh(); await flush(); m.net(m.take('GET /paper/mvp/status')); await r; await flush();   // status failure re-enables the emergency button
  const click = m.$('#emergency').onclick(); await flush(); m.ok(m.take('POST /paper/mvp/emergency-stop'), S('stopped', 1)); await flush();
  assert.equal(view(m).start, true, 'Start disabled before the reconciling GET answers'); assert.equal(view(m).state, 'emergency');
  m.ok(m.take('GET /paper/mvp/status'), S('emergency', 3)); await click; await flush();
  const v = view(m); assert.deepEqual([v.state, v.start, v.reset], ['emergency', true, false], 'must keep the latch / Start disabled: ' + JSON.stringify(v));
});

sc('C12 (codex P1-6) latched GET delivered after a newer non-latched GET with a rolled-back server clock still latches', async () => {
  const m = await boot('stopped', 10);
  const rA = m.T.refresh(); await flush(); const gA = m.take('GET /paper/mvp/status');
  const rB = m.T.refresh(); await flush(); const gB = m.take('GET /paper/mvp/status');
  m.ok(gB, S('stopped', 10)); await rB; await flush();
  m.ok(gA, S('emergency', 5)); await rA; await flush();
  const v = view(m); assert.deepEqual([v.state, v.start, v.reset], ['emergency', true, false], 'latched GET must be shown: ' + JSON.stringify(v));
});

(async () => {
  const fails = []; let passed = 0, total = 0;
  for (const mode of ['ts', 'tie']) {
    MODE = mode;
    for (const { id, fn } of SC) {
      total++;
      try { await Promise.race([fn(), new Promise((_, rej) => setTimeout(() => rej(new Error('scenario stalled (request never settled)')), 1500))]); passed++; console.log('PASS [' + mode + '] ' + id); }
      catch (e) { fails.push(mode + ' ' + id); console.log('FAIL [' + mode + '] ' + id + ' :: ' + String(e.message).split('\n')[0].slice(0, 220)); }
    }
  }
  console.log('folio_emergency_race: ' + passed + '/' + total + ' scenario runs passed, ' + fails.length + ' failed' + (fails.length ? ' -> ' + fails.join('; ') : ''));
  process.exit(fails.length ? 1 : 0);
})();
