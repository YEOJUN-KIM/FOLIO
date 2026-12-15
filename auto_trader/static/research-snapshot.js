(function () {
  const esc = (v) => String(v ?? "").replace(/[&<>'"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;" })[c]);
  const num = (v) => Number(v).toLocaleString("ko-KR");
  const bp = (v) => `${v > 0 ? "+" : ""}${Number(v).toFixed(1)}bp`;
  const pct = (v) => (v == null ? "-" : `${(Number(v) * 100).toFixed(1)}%`);

  function render(d) {
    const s = d.samples, m = d.model, e = d.experiment;
    const rows = d.comparison.map((c) => `<tr><td>${esc(c.name)}</td><td>${num(c.entries)}</td><td>${bp(c.mean_net_bp)}</td><td>${pct(c.win_rate)}</td></tr>`).join("");
    return `<div class="notice"><strong>저장된 과거 실험 스냅샷</strong>이며 실시간 지표가 아닙니다. 연구 전용(${esc(d.mode)}) · 모의/실거래 승격 불가 · 라벨 채택 관문 ${esc(d.label_admission_gate)}.</div>
<dl class="info-rows"><div><dt>실험</dt><dd>${esc(e.id)} · ${esc(e.data_source)}</dd></div><div><dt>RAW 범위</dt><dd>${esc(e.raw_range)} · 종목 ${num(e.raw_rows.stock)}행 / 지수 ${num(e.raw_rows.index)}행</dd></div><div><dt>비중첩 표본</dt><dd>${num(s.non_overlapping_total)}건</dd></div><div><dt>학습 구간</dt><dd>${num(s.train.count)}건 · ${esc(s.train.from)} ~ ${esc(s.train.to)} (${s.train.days}일)</dd></div><div><dt>검증 구간</dt><dd>${num(s.test.count)}건 · ${esc(s.test.from)} ~ ${esc(s.test.to)} (${s.test.days}일) · 시간순 분할</dd></div><div><dt>모델</dt><dd>${esc(m.name)}<br>AUC ${m.auc} · 정확도 ${pct(m.accuracy)} · 다수 클래스 기준 ${pct(m.majority_class_accuracy)}</dd></div></dl>
<div class="table-wrap"><table><thead><tr><th>방식 (검증 구간)</th><th>진입 수</th><th>진입당 평균 순수익</th><th>승률</th></tr></thead><tbody>${rows}</tbody></table></div>
<p class="subtitle"><strong>결과 해석:</strong> 모델 정확도가 다수 클래스 기준보다 낮고 거래하는 방식은 모두 음수였습니다. 의미 있는 우위는 확인되지 않았습니다.</p>
<ul>${d.limitations.map((l) => `<li>${esc(l)}</li>`).join("")}</ul>`;
  }

  async function load() {
    const box = document.getElementById("research-snapshot-body");
    if (!box || box.dataset.loaded) return;
    try {
      const r = await fetch("/static/research-snapshot.json", { cache: "no-store" });
      if (!r.ok) throw new Error(String(r.status));
      box.innerHTML = render(await r.json());
      box.dataset.loaded = "1";
    } catch (_) { box.textContent = "저장된 연구 스냅샷을 불러오지 못했습니다."; }
  }
  window.renderResearchSnapshot = render;
  document.addEventListener("click", (ev) => { const b = ev.target.closest && ev.target.closest('[data-long-term-page-tab="ml"]'); if (b) load(); });
  if (location.hash === "#ml") window.addEventListener("load", () => { document.querySelector('[data-long-term-page-tab="ml"]')?.click(); });
})();
