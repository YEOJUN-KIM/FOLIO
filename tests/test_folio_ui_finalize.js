// FOLIO-UI-FINALIZE-01 regression: null/stale transitions, legacy quantity escaping, exact backend ready_reason, entry labels, emergency path.
// Runs the REAL paper-mvp.js in a vm with a fake DOM and scripted fetch. Synthetic only: no network, DB, app or server.
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const source = fs.readFileSync('auto_trader/static/paper-mvp.js', 'utf8');

function make() {
  const els = new Map();
  const mk = sel => ({ sel, textContent: '', innerHTML: '', className: '', disabled: false, hidden: false, value: '', dataset: {}, style: {}, open: false, tabIndex: 0, attrs: {},
    classList: { toggle() {}, add() {}, remove() {} }, setAttribute(k, v) { this.attrs[k] = v; }, removeAttribute() {}, addEventListener() {}, after() {}, focus() {}, close() {}, showModal() {},
    insertAdjacentHTML() {}, getBoundingClientRect() { return { left: 0, width: 1 }; }, clientWidth: 1, offsetWidth: 1 });
  const $ = sel => { if (!els.has(sel)) els.set(sel, mk(sel)); return els.get(sel); };
  const q = { queue: [], calls: [] };
  const ctx = {
    document: { querySelector: $, querySelectorAll: () => [], createElement: () => mk('new'), hidden: false }, window: { scrollTo() {} }, location: { replace() {} },
    FolioPagination: { paper: () => '' }, setInterval: () => 0, setTimeout: () => 0, clearTimeout() {}, confirm: () => false, console,
    fetch: async (path, opts = {}) => {
      q.calls.push((opts.method || 'GET') + ' ' + path);
      if (path === '/auth/me') return { ok: true, status: 200, json: async () => ({ csrf_token: 'x' }) };
      const next = q.queue.shift();
      if (next instanceof Promise) return next;
      if (next === 'FAIL') return { ok: false, status: 500, json: async () => ({ detail: '합성 오류' }) };
      return { ok: true, status: 200, json: async () => next };
    },
  };
  vm.createContext(ctx);
  vm.runInContext(source + '\n;globalThis.T = { refresh, selectTab, renderOp, settingSummary, holdingTable, detail, getSt: () => st };', ctx, { filename: 'paper-mvp.js' });
  return { ctx, $, q, T: ctx.T };
}
const flush = () => new Promise(r => setImmediate(r));
const status = (o = {}) => Object.assign({
  ready_reason: null, real_data_verified: false, management_scope: 'AUTO', data_source: 'SYNTHETIC', emergency: null,
  run: { state: 'stopped', label: '일시정지', running: false, message: '', held_symbols: [], blocked_reason: null, stop_note: '' },
  account: { total_asset: '10000000', cash: '9000000', initial_cash: '10000000', holdings_value: '0', total_profit: '0', return_percent: '0', realized_profit: '0', unrealized_profit: '0', total_fees: '0' },
  pnl: { period: 'day', gain: '0', percent: '0', basis: 'b' }, settings: { budget: 5000000 }, risk: { new_buys_allowed: true, block_reason: null, invested_amount: '0' },
  holdings: [], trades: [], decisions: [], series: [], checked_at: '2026-12-06T00:00:00Z' }, o);
let n = 0; const ok = (a, e, m) => { assert.deepEqual(a, e, m); n++; };
const isOk = (c, m) => { assert.ok(c, m); n++; };

(async () => {
  // 1) UI02-g: loading (status never answered) -> opening the settings tab must not throw, must switch, and claims nothing.
  { const { $, q, T } = make(); q.queue = [new Promise(() => {})]; await flush();
    T.selectTab('settings'); await flush();
    ok($('#paper-settings').hidden, false, 'settings visible while loading'); ok($('#paper-home').hidden, true);
    ok($('#save-button').disabled, true); isOk(!/실행 중|일시정지/.test($('#op-state').textContent) || $('#op-state').textContent === '', 'no state claimed while loading'); }
  // 2) UI02-g: error and unknown (run: null) -> settings opens, every row unknown, nothing savable, recovery hidden.
  for (const resp of ['FAIL', status({ run: null, management_scope: undefined })]) {
    const { $, q, T } = make(); q.queue = [resp, resp, resp]; await flush();
    T.selectTab('settings'); await flush();
    ok($('#paper-settings').hidden, false); ok($('#save-button').disabled, true); ok($('#scope-recover').hidden, true);
    ok($('#start').disabled, true); isOk(/확인할 수 없음/.test($('#op-target').textContent) && /실패/.test($('#op-state').textContent), 'rows unknown: ' + $('#op-state').textContent);
    isOk(!/실행 중|감시 중|일시정지|시작 대기/.test(['target', 'entry', 'exit', 'state', 'applied'].map(k => $('#op-' + k).textContent).join(' ')), 'no state claim on failure'); }
  // 3) STALE: verified non-AUTO shows recovery; a later failed or invalid response clears recovery + note + reset immediately (no action from stale data).
  for (const bad of ['FAIL', status({ run: null })]) {
    const { $, q, T } = make(); q.queue = [status({ management_scope: 'ALL' })]; await flush();
    ok($('#scope-recover').hidden, false); isOk($('#scope-recovery-note').textContent.length > 0);
    q.queue = [bad]; await T.refresh();
    ok([$('#scope-recover').hidden, $('#scope-recovery-note').textContent, $('#emergency-reset').hidden, $('#start').disabled], [true, '', true, true]);
    ok($('#op-state').textContent.includes('상태 확인 실패'), true);
    q.queue = [status({ management_scope: 'ALL' })]; await T.refresh(); ok($('#scope-recover').hidden, false, 'recovers on next verified response'); }
  // 4) STALE ordering: an older, slower response must not overwrite a newer one.
  { const { $, q, T } = make(); q.queue = [status({ management_scope: 'ALL' })]; await flush();
    let release; const slow = new Promise(r => { release = r; });
    q.queue = [slow, status({ management_scope: 'AUTO' })];
    const first = T.refresh(), second = T.refresh(); await second;
    ok($('#scope-recover').hidden, true, 'newer AUTO applied');
    release({ ok: true, status: 200, json: async () => status({ management_scope: 'ALL' }) }); await first; await flush();
    ok($('#scope-recover').hidden, true, 'older ALL response ignored (no stale repair action)'); }
  // 5) XSS-2: a hostile legacy quantity is escaped in table and detail; no raw tag reaches innerHTML.
  { const H = '<img src=x onerror="window.__xss=1">', { $, q, T } = make();
    q.queue = [status({ holdings: [{ symbol: '005930', name: 'n', quantity: H, value: '1', profit: '0', profit_pct: '0', lots: [{ quantity: H, average_price: '1', opened_at: '2026-12-06T00:00:00Z', stop_pct: '5', take_pct: '8', max_days: '10' }] }] })]; await flush();
    isOk(!/<img/.test($('#home-holdings').innerHTML) && /&lt;img/.test($('#home-holdings').innerHTML), 'table escaped');
    T.detail('005930'); isOk(!/<img/.test($('#modal-body').innerHTML) && /&lt;img/.test($('#modal-body').innerHTML), 'detail escaped'); }
  // 6) UI04-c: ready_reason is shown exactly (nothing appended); start stays disabled; entry says unavailable.
  for (const reason of ['사용할 PAPER 모의계좌가 없습니다.', 'PAPER 계좌가 둘 이상이라 어느 계좌인지 확정할 수 없습니다.']) {
    const { $, q } = make(); q.queue = [status({ ready_reason: reason })]; await flush();
    ok($('#run-reason').textContent, reason); ok($('#start').disabled, true); isOk(/진입 불가/.test($('#op-entry').textContent));
    ok($('#prepare').onclick, undefined, 'no account-create handler'); }
  // 7) UI02-c: running on unverified synthetic data never says entry is simply active; verified + allowed does.
  { const run = { state: 'running', label: '자동매매 감시 중', running: true, message: '', held_symbols: [], blocked_reason: null, stop_note: '' };
    let m = make(); m.q.queue = [status({ run })]; await flush(); isOk(/미검증/.test(m.$('#op-entry').textContent) && !/진입 중/.test(m.$('#op-entry').textContent), m.$('#op-entry').textContent);
    m = make(); m.q.queue = [status({ run, real_data_verified: true })]; await flush(); ok(m.$('#op-entry').textContent, '신규 진입 판단 중 (실행 중)'); }
  // 8) emergency: latched state keeps start disabled and shows reset; a failed refresh hides the reset shortcut but never enables Start; emergency-stop stays reachable.
  { const { $, q, T } = make(); q.queue = [status({ run: { state: 'emergency', label: '긴급정지', running: false, message: '', held_symbols: [], blocked_reason: null, stop_note: '' }, emergency: { at: 'x', unsaved: false } })]; await flush();
    ok([$('#start').disabled, $('#emergency-reset').hidden], [true, false]);
    q.queue = ['FAIL']; await T.refresh(); ok([$('#start').disabled, $('#emergency-reset').hidden], [true, true]); }
  console.log('folio_ui_finalize: ' + n + ' assertions passed');
})().catch(e => { console.error(e); process.exit(1); });
