(function(){
'use strict';

/* ── State ────────────────────────────────────────────────────────────────── */
let liveData     = null;   // from /api/command-centre/stats
let snapshotData = [];     // from /api/analytics/current
let trendData    = {};     // metric name → [{date, value}]
let trendRequestSequence = 0;

/* ── Helpers ──────────────────────────────────────────────────────────────── */
function esc(s){ const d=document.createElement('div'); d.textContent=s||''; return d.innerHTML.replace(/"/g,'&quot;').replace(/'/g,'&#39;'); }
function n(v){ return v===null||v===undefined ? '—' : v; }
function pct(v){ return v===null||v===undefined ? '—' : v+'%'; }

function deltaHtml(current, previous, invertGood){
  if(previous===null||previous===undefined||current===null) return '';
  const diff = current - previous;
  if(diff===0) return '<span data-s="s57f9e31">→ no change</span>';
  const isGood = invertGood ? diff < 0 : diff > 0;
  const color  = isGood ? 'var(--green-status)' : 'var(--red)';
  const arrow  = diff > 0 ? '↑' : '↓';
  return `<span data-sv="color:${color};font-size:11px;font-weight:700">${arrow} ${Math.abs(diff).toFixed(1)} vs prior</span>`;
}

/* ── Fetch all data ───────────────────────────────────────────────────────── */
async function loadAll(){
  try{
    const [liveResp, snapResp] = await Promise.all([
      fetch('/api/command-centre/stats'),
      fetch('/api/analytics/current'),
    ]);
    if(liveResp.ok)  liveData     = await liveResp.json();
    if(snapResp.ok)  snapshotData = await snapResp.json();
  }catch(e){}

  renderLiveMetrics();
  renderModuleHealth();
  renderRiskDist();
  runInsightEngine();
  await loadTrends();
}

async function loadTrends(){
  const requestId = ++trendRequestSequence;
  const days = document.getElementById('trendDays').value;
  let nextTrends;
  let unavailable=false;
  try{
    const [cR,rR,aR,pR] = await Promise.all([
      fetch(`/api/analytics/trends?metric=compliance_pct&days=${days}`),
      fetch(`/api/analytics/trends?metric=risks_open&days=${days}`),
      fetch(`/api/analytics/trends?metric=audits_active&days=${days}`),
      fetch(`/api/analytics/trends?metric=breaches_open&days=${days}`),
    ]);
    unavailable=[cR,rR,aR,pR].some(response=>!response.ok);
    nextTrends = {
      compliance: cR.ok ? await cR.json() : [],
      risks: rR.ok ? await rR.json() : [],
      audits: aR.ok ? await aR.json() : [],
      privacy: pR.ok ? await pR.json() : [],
    };
  }catch(e){
    unavailable=true;
    nextTrends = {compliance:[],risks:[],audits:[],privacy:[]};
  }
  if(requestId !== trendRequestSequence) return;
  trendData = nextTrends;
  const dates=new Set(Object.values(nextTrends).flat().map(row=>String(row.date||'').slice(0,10)).filter(Boolean));
  const note=document.getElementById('trendCoverage');
  if(note)note.textContent=unavailable?'Trend coverage could not be verified. Retry before using these charts.':
    dates.size+' recorded day(s) in the selected period. Missing days are unmeasured, not zero.';
  renderAllCharts();
}

window.reloadTrends = function(){ loadTrends(); };

/* ── Live Metrics Strip ───────────────────────────────────────────────────── */
function renderLiveMetrics(){
  const el = document.getElementById('liveMetrics');
  if(!liveData){ el.innerHTML='<div class="an-loading" data-s="s068a8dd">No live data available</div>'; return; }

  const d = liveData;
  const compPct  = (d.compliance_pct===null||d.compliance_pct===undefined) ? null : d.compliance_pct;
  const risks    = (d.risk_counts?.critical||0)+(d.risk_counts?.high||0)+(d.risk_counts?.medium||0);
  const critRisk = d.risk_counts?.critical||0;
  const slaPct   = (d.sla?.pct===null||d.sla?.pct===undefined) ? null : d.sla.pct;
  const evCount  = d.evidence_count||0;
  const wfActive = d.workflow_active||0;

  // Helper to build a metric card
  function metCard(label, value, suffix, barColor, barPct, deltaHtmlStr, textColor){
    if(value===null){
      return `<div class="an-metric">
      <div class="an-metric-lbl">${esc(label)}</div>
      <div class="an-metric-val" data-s="s57f9e31">&mdash;</div>
      <div class="an-metric-delta neutral">Not measured: nothing is recorded to measure it against.</div>
      <div class="an-metric-bar" data-s="sd2fba0f"></div>
    </div>`;
    }
    return `<div class="an-metric">
      <div class="an-metric-lbl">${esc(label)}</div>
      <div class="an-metric-val" data-sv="color:${textColor||'var(--text)'}">${esc(String(value))}${suffix?'<span data-s="s0413707">'+esc(suffix)+'</span>':''}</div>
      <div class="an-metric-delta neutral">${deltaHtmlStr||''}</div>
      <div class="an-metric-bar" data-sv="width:${Math.min(100,barPct||0)}%;background:${barColor}"></div>
    </div>`;
  }

  // Get snapshot deltas if available
  const snapMap = {};
  snapshotData.forEach(s=>{ snapMap[s.metric_name]=s.metric_value; });

  el.innerHTML =
    metCard('Compliance', compPct, '%',
      compPct>=80?'var(--green-status)':compPct>=60?'var(--amber)':'var(--red)',
      compPct,
      compPct===null?'':deltaHtml(compPct, snapMap.compliance_pct, false),
      compPct>=80?'var(--green-status)':compPct>=60?'var(--amber)':'var(--red)') +

    metCard('Open Risks', risks, '',
      risks===0?'var(--green-status)':critRisk>0?'var(--red)':'var(--amber)',
      Math.min(100, risks*5),
      deltaHtml(risks, snapMap.risks_open, true),
      critRisk>0?'var(--red)':risks>5?'var(--amber)':'var(--text)') +

    metCard('Critical Risks', critRisk, '',
      critRisk===0?'var(--green-status)':'var(--red)',
      Math.min(100, critRisk*20),
      deltaHtml(critRisk, snapMap.risks_critical, true),
      critRisk>0?'var(--red)':'var(--text)') +

    metCard('SLA Compliance', slaPct, '%',
      slaPct>=90?'var(--green-status)':slaPct>=70?'var(--amber)':'var(--red)',
      slaPct,
      '',
      slaPct>=90?'var(--green-status)':slaPct>=70?'var(--amber)':'var(--red)') +

    metCard('Evidence Items', evCount, '',
      'var(--accent)', Math.min(100, evCount/2),
      deltaHtml(evCount, snapMap.evidence_count, false), 'var(--text)') +

    metCard('Active Workflows', wfActive, '',
      'var(--accent)', Math.min(100, wfActive*10),
      '', 'var(--text)');
}

/* ── Module indicators ───────────────────────────────────────────────────── */
function renderModuleHealth(){
  const el = document.getElementById('moduleHealthPanel');
  const items = (liveData?.module_health)||[];
  if(!items.length){ el.innerHTML='<div data-s="s203ca55">No module data</div>'; return; }

  const moduleKeys = ['aria','grid','bcm','sentinel','erm','orm','governance'];
  el.innerHTML = items.map(m=>{
    const measured = m.pct!==null && m.pct!==undefined && Number.isFinite(Number(m.pct));
    const pct = measured ? Math.max(0,Math.min(100,Number(m.pct))) : 0;
    const color = 'var(--accent)';
    const modKey = moduleKeys.includes(m.key) ? m.key : 'platform';
    const definition = m.definition || 'Definition unavailable';
    const quantity = m.numerator!==null && m.numerator!==undefined &&
      Number.isFinite(Number(m.denominator)) && Number(m.denominator)>0
      ? `${m.numerator} of ${m.denominator}` : '';
    return `<div class="mh-row">
      <div class="mh-name">
        <span class="mh-dot" data-module-key="${modKey}" aria-hidden="true">●</span>${esc(m.name)}
        <span class="mh-definition">${esc(definition)}${quantity ? ' · '+esc(quantity) : ''}</span>
      </div>
      <div class="mh-track" ${measured ? `role="meter" aria-label="${esc(m.name+': '+definition).replace(/"/g,'&quot;')}" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct}"` : 'aria-hidden="true"'}>
        <div class="mh-fill" data-sv="width:${pct}%;background:${color}"></div>
      </div>
      <div class="mh-pct">${measured?pct+'%':'Not measured'}</div>
    </div>`;
  }).join('');
}

/* ── Risk Distribution Bars ──────────────────────────────────────────────── */
function renderRiskDist(){
  const el = document.getElementById('riskDistPanel');
  const rc = liveData?.risk_counts||{};
  const levels = [
    {key:'critical', label:'Critical', color:'#dc2626', val:rc.critical||0},
    {key:'high',     label:'High',     color:'#f97316', val:rc.high||0},
    {key:'medium',   label:'Medium',   color:'#d97706', val:rc.medium||0},
    {key:'low',      label:'Low',      color:'#16a34a', val:rc.low||0},
  ];
  const riskCount = levels.reduce((s,l)=>s+l.val,0);
  const total = riskCount||1;
  el.innerHTML = levels.map(l=>{
    const w = Math.round((l.val/total)*100);
    return `<div class="risk-row">
      <div class="risk-lbl" data-sv="color:${l.color}">${esc(l.label)}</div>
      <div class="risk-track" role="img" aria-label="${esc(l.label)}: ${l.val} risks, ${w}% of total" title="${esc(l.label)}: ${l.val} risks (${w}%)">
        <div class="risk-fill" data-sv="width:${w}%;background:${l.color}">
          ${l.val>0?`<span class="risk-fill-num">${l.val}</span>`:''}
        </div>
      </div>
      <div class="risk-num" data-sv="color:${l.color}">${l.val}</div>
    </div>`;
  }).join('') +
  (riskCount===0?'<div data-s="sbd29a86">No risks in register</div>':'');
}

/* ── Charts ───────────────────────────────────────────────────────────────── */
function renderAllCharts(){
  const d = trendData;
  const live = liveData;

  // For compliance: higher is better (NOT inverted)
  renderChart('chartCompliance', d.compliance, 'compVal', 'compDelta', '%',
    live?.compliance_pct??null, 'var(--chart-line)', false);

  // For risks: lower is better (inverted)
  const openRisks = (live?.risk_counts?.critical||0)+(live?.risk_counts?.high||0)+(live?.risk_counts?.medium||0);
  renderChart('chartRisks', d.risks, 'riskVal', 'riskDelta', '',
    snapshotData.find(s=>s.metric_name==='risks_open')?.metric_value??openRisks, 'var(--chart-line)', true);

  renderChart('chartAudits', d.audits, 'auditVal', 'auditDelta', '',
    snapshotData.find(s=>s.metric_name==='audits_active')?.metric_value??null, 'var(--chart-line)', false);

  renderChart('chartPrivacy', d.privacy, 'privVal', 'privDelta', '',
    snapshotData.find(s=>s.metric_name==='breaches_open')?.metric_value??null, 'var(--chart-line)', true);

  // Re-run insights now that trend data is available (adds the trend bullet)
  if(liveData) runInsightEngine();
}

function renderChart(chartId, data, valId, deltaId, suffix, liveVal, baseColor, invertGood){
  const chartEl = document.getElementById(chartId);
  const valEl   = document.getElementById(valId);
  const deltaEl = document.getElementById(deltaId);

  // Current value from live data or last snapshot
  const current = liveVal ?? (data.length ? data[data.length-1].value : null);
  if(valEl) valEl.textContent = current!==null ? (current+suffix) : '—';

  if(!data||!data.length){
    chartEl.onpointermove = chartEl.onpointerleave = null;
    chartEl.innerHTML = `<div class="an-chart-empty">No snapshot data yet — click Refresh Snapshot</div>`;
    if(deltaEl) deltaEl.innerHTML = '';
    return;
  }

  // Delta vs first point
  const first = data[0].value;
  const last  = data[data.length-1].value;
  const diff  = last - first;
  if(deltaEl){
    if(diff===0){
      deltaEl.innerHTML = '<span data-s="s57f9e31">→ flat</span>';
    } else {
      const good = invertGood ? diff<0 : diff>0;
      const color = good?'var(--green-status)':'var(--red)';
      const arrow = diff>0?'↑':'↓';
      deltaEl.innerHTML = `<span data-sv="color:${color}">${arrow} ${Math.abs(diff).toFixed(1)}${suffix} over period</span>`;
    }
  }

  // Draw SVG chart with area fill
  const W = chartEl.clientWidth || 320;
  const H = 140;
  const PAD = {top:10, right:10, bottom:18, left:32};
  const vals = data.map(d=>d.value);
  const max  = Math.max(...vals);
  const min  = Math.min(...vals);
  const range = max-min || 1;
  const innerW = W - PAD.left - PAD.right;
  const innerH = H - PAD.top - PAD.bottom;

  const pts = data.map((d,i)=>{
    const x = PAD.left + (i/(data.length-1||1))*innerW;
    const y = PAD.top + (1-(d.value-min)/range)*innerH;
    return {x, y, d};
  });

  // Line path
  const linePath = pts.map((p,i)=>(i===0?`M${p.x.toFixed(1)},${p.y.toFixed(1)}`:`L${p.x.toFixed(1)},${p.y.toFixed(1)}`)).join(' ');
  // Area path (close below the line)
  const bottom = PAD.top + innerH;
  const areaPath = linePath +
    ` L${pts[pts.length-1].x.toFixed(1)},${bottom} L${pts[0].x.toFixed(1)},${bottom} Z`;

  // Y-axis labels (3 values: min, mid, max)
  const yLabels = [
    {y: PAD.top,          val: max.toFixed(max<10?1:0)},
    {y: PAD.top+innerH/2, val: ((max+min)/2).toFixed(max<10?1:0)},
    {y: PAD.top+innerH,   val: min.toFixed(min<10?1:0)},
  ];

  // X-axis labels (first and last date)
  const xLabels = data.length >= 2 ? [
    {x: PAD.left,         label: data[0].date.slice(5)},       // MM-DD
    {x: PAD.left+innerW,  label: data[data.length-1].date.slice(5)},
  ] : [];

  const gradId = `grad-${chartId}`;
  const title = chartEl.closest('.an-chart-card')?.querySelector('.an-chart-title')?.textContent.trim() || 'Trend';

  chartEl.innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="group" aria-label="${esc(title)} over selected period">
    <defs>
      <linearGradient id="${gradId}" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" data-sv="stop-color:${baseColor};stop-opacity:.24"/>
        <stop offset="100%" data-sv="stop-color:${baseColor};stop-opacity:.015"/>
      </linearGradient>
    </defs>
    ${yLabels.map(l=>`<line class="an-chart-grid" x1="${PAD.left}" y1="${l.y.toFixed(1)}" x2="${PAD.left+innerW}" y2="${l.y.toFixed(1)}"/>`).join('')}
    ${yLabels.map(l=>`<text class="an-chart-axis" x="${PAD.left-5}" y="${l.y+4}" text-anchor="end">${esc(l.val+suffix)}</text>`).join('')}
    <g class="an-chart-series">
      <path d="${areaPath}" fill="url(#${gradId})"/>
      <path class="an-chart-line" d="${linePath}" fill="none" data-sv="stroke:${baseColor}"/>
      ${pts.map((p,i)=>`<g class="an-chart-point" tabindex="${i===0?0:-1}" role="img"
        aria-label="${esc(String(p.d.date))}: ${esc(String(p.d.value))}${suffix}" data-point-index="${i}">
        <circle class="an-chart-point-hit" cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="11"/>
        <circle class="an-chart-point-dot" cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="4" data-sv="fill:${baseColor}"/>
      </g>`).join('')}
    </g>
    ${xLabels.map((l,i)=>`<text class="an-chart-axis" x="${l.x}" y="${H}" text-anchor="${i===0?'start':'end'}">${esc(l.label)}</text>`).join('')}
  </svg><div class="an-chart-tooltip" hidden></div>`;

  const tooltip = chartEl.querySelector('.an-chart-tooltip');
  function showPoint(point){
    if(!point){ tooltip.hidden = true; return; }
    const p = pts[Number(point.dataset.pointIndex)];
    if(!p) return;
    tooltip.textContent = `${p.d.date} | ${p.d.value}${suffix}`;
    tooltip.style.left = `${Math.max(56, Math.min(W-56, p.x))}px`;
    tooltip.style.top = `${p.y}px`;
    tooltip.hidden = false;
  }
  chartEl.onpointermove = e => showPoint(e.target.closest('.an-chart-point'));
  chartEl.onpointerleave = () => { tooltip.hidden = true; };
  const points = [...chartEl.querySelectorAll('.an-chart-point')];
  points.forEach((point,index) => {
    point.onfocus = () => {
      points.forEach((candidate,i) => candidate.setAttribute('tabindex', i===index ? '0' : '-1'));
      showPoint(point);
    };
    point.onblur = () => { tooltip.hidden = true; };
    point.onkeydown = event => {
      let next = index;
      if(event.key==='ArrowRight') next = Math.min(index+1, points.length-1);
      else if(event.key==='ArrowLeft') next = Math.max(index-1, 0);
      else if(event.key==='Home') next = 0;
      else if(event.key==='End') next = points.length-1;
      else return;
      event.preventDefault();
      points[next].focus();
    };
  });
}

/* ── AI Insight Engine ────────────────────────────────────────────────────── */
function runInsightEngine(){
  const el = document.getElementById('insightsBody');
  const ts = document.getElementById('insightTimestamp');

  const d = liveData;
  if(!d){ el.innerHTML='<div data-s="sbf3b8e3">No live data available — check platform connectivity.</div>'; return; }

  const insights = [];
  const now = new Date().toLocaleTimeString('en-GB',{hour:'2-digit',minute:'2-digit'});
  if(ts) ts.textContent = `Generated at ${now}`;

  // 1. Overall compliance
  const comp = (d.compliance_pct===null||d.compliance_pct===undefined) ? null : d.compliance_pct;
  if(comp === null){
    insights.push({sev:'blue', title:'Compliance is not measured yet.', body:'No control is recorded that you may open, so there is nothing to measure. Add a framework or controls to start.'});
  } else if(comp >= 85){
    insights.push({sev:'blue', title:'Recorded implementation at '+comp+'%', body:'This exceeds the 80% operational threshold. Review evidence and audit results separately before drawing an assurance conclusion.'});
  } else if(comp >= 70){
    insights.push({sev:'amber', title:'Recorded implementation at '+comp+'%', body:'Review controls that are not recorded as implemented and inspect their evidence before drawing an assurance conclusion.'});
  } else {
    insights.push({sev:'red', title:'Recorded implementation at '+comp+'%', body:'Prioritize review of controls not recorded as implemented. Confirm the underlying records and evidence.'});
  }

  // 2. Critical risks
  const crit = d.risk_counts?.critical||0;
  const high = d.risk_counts?.high||0;
  if(!d.risk_counts){
    insights.push({sev:'blue', title:'Risk counts are unavailable.', body:'Open the Risk Register before drawing a conclusion about the current risk posture.'});
  } else if(crit > 0){
    insights.push({sev:'red', title:crit+' critical risk'+(crit>1?'s':'')+' unresolved.', body:'These require immediate mitigation plans and executive sign-off before quarter close.'});
  } else if(high > 3){
    insights.push({sev:'amber', title:high+' high-priority risks open.', body:'No critical risks. Review mitigation adequacy for the high-risk items before next board cycle.'});
  } else {
    const total = (d.risk_counts?.medium||0)+(d.risk_counts?.low||0);
    insights.push({sev:'blue', title:'No critical risks are recorded in this view.', body:high+' high and '+total+' medium/low risks are recorded. This count does not establish that risk is controlled.'});
  }

  // 3. SLA performance
  const slaPct  = (d.sla?.pct===null||d.sla?.pct===undefined) ? null : d.sla.pct;
  const slaBr   = d.sla?.breached||0;
  const slaRisk = d.sla?.at_risk||0;
  if(slaBr > 0){
    insights.push({sev:'red', title:slaBr+' SLA breach'+(slaBr>1?'es':'')+' active.', body:'Response or resolution deadlines have been missed. Navigate to Workflows, SLA, Breach Monitor to resolve.'});
  } else if(slaRisk > 2){
    insights.push({sev:'amber', title:slaRisk+' SLAs at risk', body:'Breach within 2 hours. Assign response owners immediately to avoid formal breaches.'});
  } else {
    if(!d.sla){
      insights.push({sev:'blue', title:'SLA source is unavailable.', body:'No conclusion about service clocks can be drawn from this view.'});
    } else if(slaPct === null){
      insights.push({sev:'blue', title:'SLA compliance is not measured yet.', body:'No service clock has ended, so there is no on-time share to report.'});
    } else {
      insights.push({sev:'green', title:'SLA compliance at '+slaPct+'%.', body:(slaBr===0?'No active breaches. ':'')+' Response and resolution deadlines on track.'});
    }
  }

  // 4. Evidence vault
  const evExp = d.evidence_expiring||0;
  if(evExp > 0){
    insights.push({sev:'amber', title:evExp+' evidence item'+(evExp>1?'s':'')+' expiring within 30 days.', body:'Renew or archive these items to maintain audit trail integrity. Review in Evidence Repository.'});
  } else if((d.evidence_count||0) === 0){
    insights.push({sev:'blue', title:'No evidence is recorded in this view.', body:'Expiry and proof coverage cannot be inferred from an empty repository.'});
  } else {
    insights.push({sev:'blue', title:'No evidence items are recorded as expiring soon.', body:'Review proof coverage and acceptance separately; expiry count alone does not establish assurance.'});
  }

  // 5. Source-backed module indicators
  const mh = d.module_health||[];
  const missingMod = mh.filter(m=>m.pct===null||m.pct===undefined);
  if(missingMod.length){
    insights.push({sev:'blue', title:'Some module indicators are not measured.', body:missingMod.map(m=>m.name).join(', ')+' have no eligible records in this view.'});
  }

  // 6. Trends (if we have trend data)
  const compTrend = trendData.compliance||[];
  if(compTrend.length>=2){
    const first = compTrend[0].value;
    const last  = compTrend[compTrend.length-1].value;
    const diff  = +(last-first).toFixed(1);
    const days  = Math.max(1, parseInt(document.getElementById('trendDays').value, 10) || 30);
    if(Math.abs(diff)>=1){
      const dir = diff>0;
      insights.push({sev:dir?'blue':'amber',
        title:'Compliance trend:',
        body:(dir?'Improved':'Declined')+' by '+Math.abs(diff)+'% over the last '+days+' days. '+
          (dir?'Maintain momentum.':'Investigate root cause of the decline.')});
    }
  }

  // 7. Active workflows
  const wf = d.workflow_active||0;
  if(wf>0){
    insights.push({sev:'blue', title:wf+' workflow'+(wf>1?'s':'')+' in progress.', body:'Approval chains active. Check Workflows, Active Flows for pending decisions that may be blocking operations.'});
  }

  // Render using DOM APIs (no innerHTML with user data)
  el.replaceChildren();
  insights.forEach(i=>{
    const row = document.createElement('div');
    row.className = 'ai-insight';
    const dot = document.createElement('div');
    dot.className = 'ai-dot '+i.sev;
    const text = document.createElement('div');
    text.className = 'ai-insight-text';
    const strong = document.createElement('strong');
    strong.textContent = i.title || '';
    text.appendChild(strong);
    text.appendChild(document.createTextNode(' ' + (i.body || '')));
    row.appendChild(dot);
    row.appendChild(text);
    el.appendChild(row);
  });
}

/* ── Ask Analytics Q&A ────────────────────────────────────────────────────── */
window.askAnalytics = function(){
  const input = document.getElementById('askInput');
  const answer = document.getElementById('askAnswer');
  const q = (input.value||'').trim().toLowerCase();
  if(!q) return;

  const d = liveData;
  const snap = {};
  snapshotData.forEach(s=>{ snap[s.metric_name]=s.metric_value; });

  let response = null;

  // Compliance
  if(/compliance|control|compliant/.test(q)){
    const c = d?.compliance_pct??snap.compliance_pct;
    const tot = snap.controls_total;
    const ok  = snap.controls_compliant;
    response = c===null||c===undefined
      ? 'Compliance is not measured because no eligible controls are recorded in this view.'
      : `Recorded implementation is <strong>${c}%</strong>${tot?` (${ok} of ${tot} controls implemented in the saved snapshot)`:''}. This is a status measure, not an independent assurance opinion.`;
  }

  // Risks
  else if(/critical risk|how many critical/.test(q)){
    const crit = d?.risk_counts?.critical;
    response = crit===null||crit===undefined ? 'Risk counts are unavailable in this view.' :
      `There are <strong>${crit} critical open risk${crit!==1?'s':''}</strong> recorded in the Risk Register. This count does not establish that other risks are controlled.`;
  }
  else if(/risk|risks/.test(q)){
    const rc = d?.risk_counts;
    response = rc ? `Open risks recorded in this view: <strong>${rc.critical||0} critical, ${rc.high||0} high, ${rc.medium||0} medium, ${rc.low||0} low.</strong> `+
      `Total ${(rc.critical||0)+(rc.high||0)+(rc.medium||0)+(rc.low||0)}.` : 'Risk counts are unavailable in this view.';
  }

  // SLA
  else if(/sla|service level|breach/.test(q)){
    const sla = d?.sla||{};
    response = `SLA performance: <strong>${(sla.pct===null||sla.pct===undefined)?'not measured (no service clock has ended)':sla.pct+'% on-time'}</strong>. Met: ${sla.met||0} | At risk: ${sla.at_risk||0} | Breached: ${sla.breached||0}. `+
      (sla.breached>0?'Navigate to Workflows → SLA → Breach Monitor to resolve active breaches.':'No active breaches.');
  }

  // Evidence
  else if(/evidence|vault/.test(q)){
    const count = d?.evidence_count??0;
    const exp   = d?.evidence_expiring??0;
    response = `Evidence vault holds <strong>${count} item${count!==1?'s':''}</strong>. `+
      (exp>0?`<strong>${exp} item${exp!==1?'s':''} expiring within 30 days</strong>. Review in Evidence Repository.`:
       count===0?'Coverage is not measured from an empty repository.':'No item is recorded as expiring in the next 30 days. Check proof coverage separately.');
  }

  // Audits
  else if(/audit/.test(q)){
    const a = snap.audits_active??d?.module_health?.find(m=>m.key==='grid')?.pct;
    response = a!==undefined
      ? `GRID shows <strong>${snap.audits_active??'N/A'} active audit${snap.audits_active!==1?'s':''}</strong>. `+`Open non-conformities: ${snap.ncs_open??'N/A'}.`
      : 'Capture a snapshot first to see audit trend data.';
  }

  // Workflows
  else if(/workflow|approval|pending/.test(q)){
    const wf = d?.workflow_active??0;
    response = `<strong>${wf} workflow${wf!==1?'s':''} currently active.</strong> Navigate to Workflows → Active Flows to see pending decisions.`;
  }

  // Modules
  else if(/module|health|aria|grid|bcm|sentinel/.test(q)){
    const mh = d?.module_health||[];
    if(mh.length){
      response = 'Module indicators, each with its own definition:<br>' + mh.map(m=>{
        const value = m.pct===null||m.pct===undefined ? 'Not measured' : parseInt(m.pct,10)+'%';
        return `<span>${esc(m.name)}: ${value} (${esc(m.definition||'definition unavailable')})</span>`;
      }).join(' · ');
    } else {
      response = 'No module health data available. Ensure the platform has data in each module.';
    }
  }

  // Trend
  else if(/trend|improv|declin|over/.test(q)){
    const ct = trendData.compliance||[];
    if(ct.length>=2){
      const diff = +(ct[ct.length-1].value - ct[0].value).toFixed(1);
      const days = Math.max(1, parseInt(document.getElementById('trendDays').value, 10) || 30);
      response = `Over the last <strong>${days} days</strong>, compliance has `+
        (diff>0?`<span data-s="sf941d6e">improved by ${diff}%</span>`:
         diff<0?`<span data-s="s45e7ae4">declined by ${Math.abs(diff)}%</span>`:'remained flat')+'.';
    } else {
      response = 'Insufficient snapshot data to calculate trends. Capture daily snapshots for at least 2 days to see trends.';
    }
  }

  // Fallback
  else {
    response = `I can show recorded facts about <strong>control implementation, critical risks, SLA performance, evidence, audits, module indicators, workflows and trends.</strong> Try asking one of these topics.`;
  }

  answer.innerHTML = response;
  answer.classList.add('show');
  input.value = '';
};

/* ── Capture Snapshot ─────────────────────────────────────────────────────── */
window.captureSnapshot = async function(){
  const btn = document.getElementById('snapshotBtn');
  if(btn){ btn.disabled=true; btn.textContent='Capturing…'; }
  try{
    const r = await fetch('/api/analytics/snapshot',{method:'POST'});
    if(r.ok){
      if(typeof showToast==='function') showToast('Snapshot captured — trends updated','success');
      await loadAll();
    } else if(r.status===403){
      if(typeof showToast==='function') showToast('Snapshot requires admin access','info');
    } else {
      if(typeof showToast==='function') showToast('Snapshot failed','error');
    }
  }catch(e){
    if(typeof showToast==='function') showToast('Snapshot failed','error');
  }finally{
    if(btn){ btn.disabled=false; btn.innerHTML=`<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="14" height="14"><circle cx="12" cy="12" r="3"/><path d="M20.94 11A8.994 8.994 0 1112.53 3M22 2v6h-6"/></svg> Refresh Snapshot`; }
  }
};

/* ── Export CSV ───────────────────────────────────────────────────────────── */
window.exportCSV = function(){
  if(!snapshotData.length && !liveData){
    if(typeof showToast==='function') showToast('No data to export','info');
    return;
  }
  const rows = [['Metric','Value','Module','Date']];
  snapshotData.forEach(s=>{
    rows.push([s.metric_name, s.metric_value, s.module||'', s.snapshot_date||'']);
  });
  if(liveData?.compliance_pct!==undefined && !snapshotData.length){
    rows.push(['compliance_pct', liveData.compliance_pct, 'aria', new Date().toISOString().slice(0,10)]);
  }
  TiqCsv.download('analytics', rows[0], rows.slice(1));
};

/* ── Init ─────────────────────────────────────────────────────────────────── */
document.addEventListener('DOMContentLoaded', function(){
  document.getElementById('trendDays')?.addEventListener('change', loadTrends);
  document.getElementById('analyticsExportBtn')?.addEventListener('click', window.exportCSV);
  document.getElementById('snapshotBtn')?.addEventListener('click', window.captureSnapshot);
  document.getElementById('analyticsAskBtn')?.addEventListener('click', window.askAnalytics);
  document.getElementById('askInput')?.addEventListener('keydown', event => {
    if (event.key === 'Enter') window.askAnalytics();
  });

  loadAll();
  if('ResizeObserver' in window){
    const chart = document.getElementById('chartCompliance');
    let chartWidth = chart.clientWidth;
    new ResizeObserver(entries => {
      const nextWidth = entries[0].contentRect.width;
      if(Math.abs(nextWidth - chartWidth) > 2){
        chartWidth = nextWidth;
        if(Array.isArray(trendData.compliance)) renderAllCharts();
      }
    }).observe(chart);
  }

  // Re-run insight engine + chart delta after trends load
  // (called inside loadTrends via renderAllCharts which triggers runInsightEngine 2nd time if trends are available)
});

// ESC to close ask answer
document.addEventListener('keydown', function(e){
  if(e.key==='Escape'){
    document.getElementById('askAnswer').classList.remove('show');
  }
});

})();
