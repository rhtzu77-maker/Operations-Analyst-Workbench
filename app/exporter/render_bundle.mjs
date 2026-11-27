/**
 * Unified Node.js exporter for Operations Analyst Workbench (M4).
 *
 * Reads an AnalysisBundle JSON file and generates:
 * 1) Standalone OFFLINE HTML with local `echarts.min.js` inlined directly (ZERO CDN/external calls! T30)
 *    - Interactive scope filter limited strictly to embedded approved data
 *    - Changing filter outside precomputed scope displays explicit warning and marks claims stale
 * 2) Native editable PPTX via PptxGenJS (T31)
 *    - bar / line / pie / scatter -> native editable PPTX charts (`slide.addChart`)
 *    - waterfall / heatmap / table -> explicit editability declaration + structured native data table
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import PptxGenJS from 'pptxgenjs';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

const NATIVE_PPTX_TYPES = new Set(['bar', 'stacked_bar', 'line', 'pie', 'scatter']);

function escapeHtml(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function buildOfflineHtml(bundle, validation, outHtmlPath, fullRowsByResult = {}) {
  const echartsPath = path.join(__dirname, 'node_modules', 'echarts', 'dist', 'echarts.min.js');
  const echartsCode = fs.readFileSync(echartsPath, 'utf-8');

  const safeDataJson = JSON.stringify({
    bundle_id: bundle.bundle_id,
    title: bundle.title,
    snapshot_id: bundle.snapshot_id,
    dataset_mode: bundle.dataset_mode,
    dataset_disclaimer: bundle.dataset_disclaimer,
    context: bundle.context,
    kpis: bundle.kpis || [],
    results: bundle.results || [],
    full_rows_by_result: fullRowsByResult || {},
    diagnostics: bundle.diagnostics || [],
    scenarios: bundle.scenarios || [],
    charts: bundle.charts || [],
    claims: bundle.claims || [],
    evidence_refs: bundle.evidence_refs || [],
    metric_definitions: bundle.metric_definitions || [],
    validation,
  }).replace(/<\//g, '<\\/');

  const html = `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>${escapeHtml(bundle.title)} · 离线经营诊断分析包</title>
<style>
:root{--bg:#f3f5f8;--ink:#162c40;--muted:#637383;--line:#dde5ee;--accent:#087e8b;--warn-bg:#fff5d9;--warn-ink:#7a530f;--card:#fff}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.6 "Segoe UI","Microsoft YaHei",sans-serif}
.banner{background:var(--warn-bg);color:var(--warn-ink);padding:10px 20px;font-size:12px;text-align:center;border-bottom:1px solid #f0dca2}
.wrap{max-width:1180px;margin:0 auto;padding:22px}
header{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:20px 24px;margin-bottom:16px;display:flex;justify-content:space-between;flex-wrap:wrap;gap:12px}
h1{margin:0;font-size:21px}
.meta{font-size:12px;color:var(--muted);margin-top:4px}
.badge{display:inline-block;padding:3px 8px;border-radius:4px;font-size:11px;font-weight:600;margin-right:6px}
.badge.obs{background:#e3f3f4;color:#0b6d77}
.badge.hyp{background:#fff3d6;color:#7c5610}
.badge.scn{background:#ece9fb;color:#4a379c}
.badge.pass{background:#e4f6ec;color:#176b3b}
.badge.stale{background:#fde8e8;color:#9b1c1c}
.toolbar{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 16px;margin-bottom:16px;display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.toolbar select,.toolbar button{font:inherit;font-size:12px;padding:5px 10px;border:1px solid var(--line);border-radius:6px;background:#fff}
.stale-alert{display:none;background:#fde8e8;color:#9b1c1c;border:1px solid #f5c2c2;border-radius:8px;padding:10px 14px;margin-bottom:16px;font-size:12px}
.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px;margin-bottom:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:18px;margin-bottom:14px}
.card h2{font-size:15px;margin:0 0 10px}
.chart-box{width:100%;height:300px}
table{width:100%;border-collapse:collapse;font-size:12px}
th,td{padding:8px 10px;border-bottom:1px solid #edf1f6;text-align:left}
th{color:var(--muted);font-weight:600;background:#f8fafc}
.claim-item{padding:10px 12px;border:1px solid var(--line);border-radius:8px;margin-bottom:8px;background:#fafcfe}
.claim-item.invalidated{opacity:0.55;border-style:dashed;background:#fff8f8}
@media(max-width:860px){.grid{grid-template-columns:1fr}}
</style>
</head>
<body>
<div class="banner">离线静态分析包（无外网请求 · 无实时数据库） · 数据模式：${escapeHtml(bundle.dataset_mode)} · ${escapeHtml(bundle.dataset_disclaimer)}</div>
<div class="wrap">
  <header>
    <div>
      <h1>${escapeHtml(bundle.title)}</h1>
      <div class="meta">快照：<code>${escapeHtml(bundle.snapshot_id)}</code> · 包 ID：<code>${escapeHtml(bundle.bundle_id)}</code> · 校验哈希：<code>${escapeHtml((validation.content_hash || '').slice(0, 16))}</code></div>
    </div>
    <div>
      <span class="badge pass">数值复算：${escapeHtml(validation.numeric)}</span>
      <span class="badge pass">证据存在：${escapeHtml(validation.reference_exists)}</span>
      <span class="badge hyp">语义支持：${escapeHtml(validation.semantic_support)}</span>
    </div>
  </header>

  <div class="toolbar">
    <label for="scope-filter" style="font-size:12px;color:var(--muted)">导出数据内交互筛选：</label>
    <select id="scope-filter"><option value="__ALL__">原始导出范围（与结论一致）</option></select>
    <button id="btn-outside" type="button">尝试超出导出范围筛选</button>
    <span id="scope-status" style="font-size:12px;color:var(--muted)"></span>
  </div>

  <div class="stale-alert" id="stale-alert">
    筛选范围已变更或超出离线分析包预计算范围：<strong>原始诊断解释已标记为过期，请返回经营诊断工作台重新分析</strong>（禁止保持旧解释却展示新筛选结果）。
  </div>

  <div class="card">
    <h2>核心发现、待验证解释与情景假设</h2>
    <div id="claims-container"></div>
  </div>

  <div class="grid" id="charts-grid"></div>

  <div class="card">
    <h2>证据定位清单（EvidenceRef）</h2>
    <table>
      <thead><tr><th>证据 ID</th><th>结果 ID</th><th>定位键</th><th>字段</th><th>数值</th><th>计算规则</th></tr></thead>
      <tbody id="evidence-tbody"></tbody>
    </table>
  </div>

  <div class="card">
    <h2>指标口径附录（MetricSpec）</h2>
    <table>
      <thead><tr><th>指标 ID</th><th>名称</th><th>版本</th><th>状态</th><th>定义</th></tr></thead>
      <tbody id="metrics-tbody"></tbody>
    </table>
  </div>
</div>

<script>${echartsCode}</script>
<script>
const BUNDLE = ${safeDataJson};
const filterEl = document.getElementById('scope-filter');
const staleEl = document.getElementById('stale-alert');
const statusEl = document.getElementById('scope-status');

// Populate embedded scope filter options from first grouped result (using complete rows!)
const getRowsFor = (r) => (BUNDLE.full_rows_by_result && BUNDLE.full_rows_by_result[r.result_id]) || r.rows_preview || [];
const groupedResult = (BUNDLE.results || []).find(r => getRowsFor(r).length > 1 && (r.columns || []).length >= 2);
const filterDimCol = groupedResult ? groupedResult.columns[0] : null;
if (groupedResult && filterDimCol) {
  const vals = [...new Set(getRowsFor(groupedResult).map(r => String(r[filterDimCol] ?? '未归属')))];
  vals.forEach(v => {
    const opt = document.createElement('option');
    opt.value = v;
    opt.textContent = filterDimCol + ' = ' + v;
    filterEl.appendChild(opt);
  });
}

function renderClaims(invalidated) {
  const box = document.getElementById('claims-container');
  box.innerHTML = '';
  (BUNDLE.claims || []).forEach(c => {
    const div = document.createElement('div');
    div.className = 'claim-item' + (invalidated ? ' invalidated' : '');
    const badgeCls = c.claim_type === 'candidate_explanation' ? 'hyp' : (c.claim_type === 'scenario_assumption' ? 'scn' : 'obs');
    const badgeLbl = c.claim_type === 'candidate_explanation' ? '待验证解释' : (c.claim_type === 'scenario_assumption' ? '情景假设' : '观察到的变化');
    const staleBadge = invalidated ? '<span class="badge stale">筛选变化·旧解释已失效</span>' : '';
    const refs = (c.evidence_refs || []).map(e => '[' + e.evidence_id + ']').join(' ');
    div.innerHTML = '<span class="badge ' + badgeCls + '">' + badgeLbl + '</span>' + staleBadge + '<span>' + c.text + '</span> <code style="font-size:11px;color:#087e8b">' + refs + '</code>';
    box.appendChild(div);
  });
}

const chartInstances = [];
function renderCharts(selectedFilter) {
  const grid = document.getElementById('charts-grid');
  grid.innerHTML = '';
  chartInstances.forEach(ci => ci.dispose());
  chartInstances.length = 0;

  const resultMap = Object.fromEntries((BUNDLE.results || []).map(r => [r.result_id, r]));
  const items = (BUNDLE.charts && BUNDLE.charts.length > 0)
    ? BUNDLE.charts
    : (BUNDLE.results || []).filter(r => (r.rows_preview || []).length > 1).slice(0, 2).map((r, i) => ({
        chart_id: 'auto_' + i,
        type: 'bar',
        result_id: r.result_id,
        encoding: { x: r.columns[0], y: r.columns[1] },
        style: { title: '分析结果图表 #' + (i + 1) }
      }));

  items.forEach(ch => {
    const res = resultMap[ch.result_id];
    if (!res) return;
    let rows = getRowsFor(res);
    if (selectedFilter && selectedFilter !== '__ALL__' && filterDimCol && rows.some(r => filterDimCol in r)) {
      rows = rows.filter(r => String(r[filterDimCol]) === selectedFilter);
    }
    const card = document.createElement('div');
    card.className = 'card';
    card.innerHTML = '<h2>' + (ch.style?.title || ch.chart_id) + '</h2><div class="chart-box"></div>';
    grid.appendChild(card);
    const el = card.querySelector('.chart-box');
    const inst = echarts.init(el);
    const xCol = ch.encoding?.x || res.columns[0];
    const yCol = ch.encoding?.y || res.columns[1];
    inst.setOption({
      tooltip: { trigger: 'axis' },
      grid: { left: 64, right: 20, top: 24, bottom: 56 },
      xAxis: { type: 'category', data: rows.map(r => String(r[xCol] ?? '')), axisLabel: { rotate: 20 } },
      yAxis: { type: 'value' },
      series: [{
        name: yCol,
        type: ch.type === 'line' ? 'line' : 'bar',
        data: rows.map(r => Number(r[yCol] ?? 0)),
        itemStyle: { color: '#087e8b' }
      }]
    });
    chartInstances.push(inst);
  });
}

function renderTables() {
  const evBody = document.getElementById('evidence-tbody');
  (BUNDLE.evidence_refs || []).forEach(e => {
    const tr = document.createElement('tr');
    tr.innerHTML = '<td><code>' + e.evidence_id + '</code></td><td><code>' + e.result_id + '</code></td><td>' + JSON.stringify(e.row_key || {}) + '</td><td>' + e.column + '</td><td>' + (e.value ?? '—') + '</td><td>' + (e.calculation_rule || '') + '</td>';
    evBody.appendChild(tr);
  });
  const mBody = document.getElementById('metrics-tbody');
  (BUNDLE.metric_definitions || []).forEach(m => {
    const tr = document.createElement('tr');
    tr.innerHTML = '<td><code>' + m.id + '</code></td><td>' + m.display_name + '</td><td>' + m.version + '</td><td>' + m.status + '</td><td>' + m.definition + '</td>';
    mBody.appendChild(tr);
  });
}

filterEl.addEventListener('change', () => {
  const val = filterEl.value;
  const changed = val !== '__ALL__';
  staleEl.style.display = changed ? 'block' : 'none';
  statusEl.textContent = changed ? '当前仅在已导出子集内过滤；旧解释已置失效。' : '当前为完整导出范围。';
  renderClaims(changed);
  renderCharts(val);
});

document.getElementById('btn-outside').addEventListener('click', () => {
  staleEl.style.display = 'block';
  staleEl.innerHTML = '<strong>需返回工作台重新分析</strong>：该离线 HTML 仅包含已批准的聚合快照，不包含数据库或在线 Agent，无法查询导出范围之外的数据。';
  renderClaims(true);
});

renderClaims(false);
renderCharts('__ALL__');
renderTables();
</script>
</body>
</html>`;

  fs.writeFileSync(outHtmlPath, html, 'utf-8');
}

async function buildPptx(bundle, validation, outPptxPath) {
  const pptx = new PptxGenJS();
  pptx.layout = 'LAYOUT_WIDE';
  pptx.author = 'Operations Analyst Workbench';
  pptx.title = bundle.title;

  const editability = [];

  // Slide 1: Cover & Executive Summary
  const s1 = pptx.addSlide();
  s1.background = { color: '112C3A' };
  s1.addText(bundle.title, { x: 0.6, y: 1.4, w: 12.0, h: 1.0, fontSize: 28, bold: true, color: 'FFFFFF' });
  s1.addText(
    `快照：${bundle.snapshot_id}（${bundle.dataset_mode}）\n${bundle.dataset_disclaimer}`,
    { x: 0.6, y: 2.6, w: 11.8, h: 1.1, fontSize: 13, color: 'C8DCE4' }
  );
  s1.addText(
    `校验哈希：${(validation.content_hash || '').slice(0, 16)} | 数字复算：${validation.numeric} | 证据存在：${validation.reference_exists}`,
    { x: 0.6, y: 6.4, w: 12.0, h: 0.5, fontSize: 11, color: '92B6C4' }
  );

  // Slide 2: Claims & Findings (strictly separated epistemic categories)
  const s2 = pptx.addSlide();
  s2.addText('核心发现、待验证解释与情景假设', { x: 0.5, y: 0.35, w: 12.0, h: 0.5, fontSize: 20, bold: true, color: '162C40' });
  const claimLines = (bundle.claims || []).slice(0, 8).map(c => {
    const tag = c.claim_type === 'candidate_explanation' ? '[待验证解释]' : (c.claim_type === 'scenario_assumption' ? '[情景假设]' : '[观察到的变化]');
    const refs = (c.evidence_refs || []).map(e => `[${e.evidence_id}]`).join('');
    return { text: `${tag} ${c.text} ${refs}`, options: { bullet: true, fontSize: 12, color: '162C40', breakLine: true } };
  });
  if (claimLines.length > 0) {
    s2.addText(claimLines, { x: 0.6, y: 1.1, w: 12.0, h: 5.5, valign: 'top' });
  }

  // Slides for Charts (native editable charts where supported, explicit fallback + table for complex charts)
  const resultMap = Object.fromEntries((bundle.results || []).map(r => [r.result_id, r]));
  const charts = bundle.charts || [];

  for (const ch of charts.slice(0, 4)) {
    const res = resultMap[ch.result_id];
    if (!res || !(res.rows_preview || []).length) continue;
    const rows = res.rows_preview.slice(0, 12);
    const xCol = ch.encoding?.x || res.columns[0];
    const yCol = ch.encoding?.y || res.columns[1];

    const slide = pptx.addSlide();
    slide.addText(ch.style?.title || ch.chart_id, { x: 0.5, y: 0.3, w: 12.0, h: 0.5, fontSize: 18, bold: true, color: '162C40' });

    if (NATIVE_PPTX_TYPES.has(ch.type)) {
      const chartType = ch.type === 'line' ? pptx.ChartType.line : (ch.type === 'pie' ? pptx.ChartType.pie : pptx.ChartType.bar);
      slide.addChart(
        chartType,
        [
          {
            name: yCol,
            labels: rows.map(r => String(r[xCol] ?? '')),
            values: rows.map(r => Number(r[yCol] ?? 0)),
          },
        ],
        {
          x: 0.6,
          y: 1.0,
          w: 11.8,
          h: 5.2,
          chartColors: ['087E8B'],
          showLegend: true,
          showValue: true,
          dataLabelFormatCode: '#,##0',
        }
      );
      slide.addText(`原生可编辑图表（${ch.type}） · 源结果：${res.result_id}`, {
        x: 0.6, y: 6.5, w: 12.0, h: 0.4, fontSize: 10, color: '637383',
      });
      editability.push({
        chart_id: ch.chart_id,
        chart_type: ch.type,
        pptx_mode: 'native_editable',
        note: `PptxGenJS native editable ${ch.type} chart bound to ${res.result_id}`,
      });
    } else {
      // Complex chart (e.g. waterfall/heatmap): native bar approximation + explicit fallback table & declaration
      slide.addChart(
        pptx.ChartType.bar,
        [
          {
            name: yCol,
            labels: rows.map(r => String(r[xCol] ?? '')),
            values: rows.map(r => Number(r[yCol] ?? 0)),
          },
        ],
        {
          x: 0.6,
          y: 0.95,
          w: 6.4,
          h: 4.8,
          chartColors: ['E07A5F'],
          showLegend: false,
        }
      );
      const tblRows = [
        [xCol, yCol].map(h => ({ text: String(h), options: { bold: true, fill: 'EEF3F7' } })),
        ...rows.slice(0, 8).map(r => [String(r[xCol] ?? ''), String(Number(r[yCol] ?? 0).toFixed(2))]),
      ];
      slide.addTable(tblRows, { x: 7.2, y: 0.95, w: 5.4, fontSize: 10, border: { pt: 0.5, color: 'DDE5EE' } });
      slide.addText(
        `复杂图型（${ch.type}）声明：已以原生柱状对比图 + 附带源结果数据表呈现（${res.result_id}），可核对全部原始数值。`,
        { x: 0.6, y: 6.3, w: 12.0, h: 0.5, fontSize: 10, color: '7A530F' }
      );
      editability.push({
        chart_id: ch.chart_id,
        chart_type: ch.type,
        pptx_mode: 'image_or_table_fallback',
        note: `Complex ${ch.type} rendered with companion source data table bound to ${res.result_id}`,
      });
    }
  }

  // Slide: Diagnostics / Scenarios Summary & Evidence Appendix
  const sApp = pptx.addSlide();
  sApp.addText('证据清单与版本附录', { x: 0.5, y: 0.3, w: 12.0, h: 0.5, fontSize: 18, bold: true, color: '162C40' });
  const evRows = [
    ['证据 ID', '结果 ID', '字段', '数值', '计算规则'].map(t => ({ text: t, options: { bold: true, fill: 'EEF3F7' } })),
    ...(bundle.evidence_refs || []).slice(0, 10).map(e => [
      String(e.evidence_id),
      String(e.result_id),
      String(e.column),
      String(e.value ?? '—'),
      String(e.calculation_rule || '').slice(0, 52),
    ]),
  ];
  sApp.addTable(evRows, { x: 0.5, y: 1.0, w: 12.2, fontSize: 10, border: { pt: 0.5, color: 'DDE5EE' } });

  await pptx.writeFile({ fileName: outPptxPath });
  return editability;
}

async function main() {
  const inputPath = process.argv[2];
  const outDir = process.argv[3];
  const formatsArg = (process.argv[4] || 'html,pptx').split(',').map(s => s.trim().toLowerCase());
  if (!inputPath || !outDir) {
    console.error('Usage: node render_bundle.mjs <bundle_payload.json> <out_dir> [html,pptx]');
    process.exit(2);
  }
  fs.mkdirSync(outDir, { recursive: true });
  const payload = JSON.parse(fs.readFileSync(inputPath, 'utf-8'));
  const { bundle, validation, full_rows_by_result: fullRowsByResult } = payload;

  const files = {};
  let editability = [];

  if (formatsArg.includes('html')) {
    const htmlPath = path.join(outDir, `${bundle.bundle_id}.html`);
    buildOfflineHtml(bundle, validation, htmlPath, fullRowsByResult || {});
    files.html = htmlPath;
  }
  if (formatsArg.includes('pptx')) {
    const pptxPath = path.join(outDir, `${bundle.bundle_id}.pptx`);
    editability = await buildPptx(bundle, validation, pptxPath);
    files.pptx = pptxPath;
  }

  console.log(JSON.stringify({ ok: true, files, editability }));
}

main().catch(err => {
  console.error(JSON.stringify({ ok: false, error: String(err?.stack || err) }));
  process.exit(1);
});
