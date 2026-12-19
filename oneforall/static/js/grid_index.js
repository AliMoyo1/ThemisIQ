(function(){
  var gridStaticActions={
    s0:function(event){gridRouter.navigate('/grid/audits');setTimeout(()=>openNewAuditModal(),100)},
    s1:function(event){this.closest('#gridOnboardBanner').style.display='none';localStorage.setItem('hide_grid_onboard','1')},
    s2:function(event){this.parentElement.style.opacity=this.checked?.5:1},
    s3:function(event){event.preventDefault();gridRouter.navigate('/grid/frameworks')},
    s4:function(event){event.preventDefault();gridRouter.navigate('/grid/audits');setTimeout(function(){openNewAuditModal()},100)},
    s5:function(event){event.preventDefault();gridRouter.navigate('/grid/evidence')},
    s6:function(event){filterGridAudits('all',this)},
    s7:function(event){filterGridAudits('planning',this)},
    s8:function(event){filterGridAudits('in_progress',this)},
    s9:function(event){filterGridAudits('complete',this)},
    s10:function(event){openNewAuditModal()},
    s11:function(event){filterControls('all',this)},
    s12:function(event){filterControls('Not Started',this)},
    s13:function(event){filterControls('In Progress',this)},
    s14:function(event){filterControls('Complete',this)},
    s15:function(event){loadEvidencePage()},
    s16:function(event){bulkApproveSelected('Approved')},
    s17:function(event){bulkApproveSelected('Rejected')},
    s18:function(event){loadFindings()},
    s19:function(event){openNewNCModal()},
    s20:function(event){openNewVendorModal()},
    s21:function(event){if(event.key==='Enter')sendGridChat()},
    s22:function(event){sendGridChat()},
  };
  ['click','change','input','keydown','submit'].forEach(function(kind){
    document.addEventListener(kind,function(event){
      var element=event.target instanceof Element?event.target.closest('[data-grid-static-'+kind+']'):null;
      if(!element)return;
      var action=gridStaticActions[element.getAttribute('data-grid-static-'+kind)];
      if(action&&action.call(element,event)===false)event.preventDefault();
    });
  });

  // Generated audit controls carry data actions instead of executable HTML.
  // This fixed list is the only set of functions the delegated handler may call.
  var gridDynamicActions=new Set((
    'addChecklistItem addControlComment addNCComment advanceCAPStatus aiChecklistCommit approveEvidenceFile '+
    'ncTab raiseFindingFromRejection setControlView setNcView '+
    'attachAriaPolicy attachVaultItem autoAttachAuditPolicies autoAttachSinglePolicy '+
    'closeControlDetail closeModal closeNCDetail createAudit createFollowupAudit '+
    'createFrameworkAudit createNC createVendor deleteEvidence deleteSavedReport '+
    'downloadAllEvidence downloadEvidence downloadReport filterVaultItems gridChecklistSetRisk gridEditVendor '+
    'gridSubmitAssess gridUpdateVendor linkEvidenceToNC lockAudit migrateLegacyEvidence '+
    'migrateLegacyVersion openAiChecklistModal openControlDetail openNCDetail openNewAuditModal '+
    'parseChecklistPreview populateAuditControls reloadVaultBrowser removeChecklistItem '+
    'replaceEvidence revertCAPStatus revokeSignoff saveAuditField saveAuditProgram saveNCField '+
    'setAuditStatus showApprovalHistory showAriaPolicyPicker showCreateFollowupModal '+
    'showCrossCycleView showLinkEvidencePicker showRequestPolicyModal showVaultBrowser '+
    'showVersionHistory submitChecklistImport submitChecklistItem submitMgmtResponse '+
    'submitPolicyRequest submitRejectEvidence submitSignoff toggleAiClItem toggleAuditProgram '+
    'toggleEvSelect toggleEvSelectAll toggleImsAudit triggerReplace unlinkNCEvidence '+
    'unlockAudit updateControlField uploadEvidence showBulkControlAssignment submitBulkControlAssignment'
  ).trim().split(/\s+/));
  function gridParseActionArgs(raw,element,event){
    if(!raw.trim())return [];
    var parts=raw.match(/'(?:[^'\\]|\\.)*'|[^,]+/g);
    if(!parts||parts.join(',')!==raw)return null;
    var args=[];
    for(var part of parts){
      part=part.trim();
      if(/^\d+$/.test(part)){args.push(Number(part));continue;}
      if(part==='true'||part==='false'){args.push(part==='true');continue;}
      if(part==='null'){args.push(null);continue;}
      if(part==='this'){args.push(element);continue;}
      if(part==='this.value'){args.push(element.value);continue;}
      if(part==='this.checked'){args.push(element.checked);continue;}
      if(part==='this.files'){args.push(element.files);continue;}
      if(part==='this.dataset.eid'&&/^\d+$/.test(element.dataset.eid||'')){
        args.push(Number(element.dataset.eid));continue;
      }
      if(part==='this.value?parseInt(this.value):null'){
        args.push(/^\d+$/.test(element.value)?Number(element.value):null);continue;
      }
      if(part==='event'){args.push(event);continue;}
      if(/^'[a-zA-Z0-9_./ -]*'$/.test(part)){args.push(part.slice(1,-1));continue;}
      return null;
    }
    return args;
  }
  function gridRunAction(raw,element,event){
    raw=raw.trim().replace(/^return\s+/, '');
    if(raw.startsWith('event.stopPropagation();')){
      event.stopPropagation();raw=raw.slice('event.stopPropagation();'.length);
    }
    if(raw.startsWith('event.preventDefault();')){
      event.preventDefault();raw=raw.slice('event.preventDefault();'.length);
    }
    if(raw==='if(event.target===this)closeModal()'){
      if(event.target===element)closeModal();return;
    }
    if(raw==="document.getElementById('cdFileInput').click()"){
      document.getElementById('cdFileInput')?.click();return;
    }
    if(raw==="document.getElementById('versionHistoryModal').remove()"||
       raw==="document.getElementById('approvalHistoryModal').remove()"){
      document.getElementById(raw.includes('versionHistory')?'versionHistoryModal':'approvalHistoryModal')?.remove();return;
    }
    var route=/^gridRouter\.navigate\('(\/grid\/[a-z/0-9-]+)'\)$/.exec(raw);
    if(route){gridRouter.navigate(route[1]);return;}
    if(raw==="gridRouter.navigate('/grid/audits');setTimeout(function(){openNewAuditModal()},100)"){
      gridRouter.navigate('/grid/audits');setTimeout(openNewAuditModal,100);return;
    }
    var enter=/^if\(event\.key==='Enter'\)addControlComment\((\d+)\)$/.exec(raw);
    if(enter){if(event.key==='Enter')addControlComment(Number(enter[1]));return;}
    var request=/^closeModal\(\);showRequestPolicyModal\((\d+),(\d+)\)$/.exec(raw);
    if(request){closeModal();showRequestPolicyModal(Number(request[1]),Number(request[2]));return;}
    var call=/^([a-zA-Z_]\w*)\((.*)\)$/.exec(raw);
    if(!call||!gridDynamicActions.has(call[1]))return;
    var args=gridParseActionArgs(call[2],element,event);
    if(args===null)return;
    var fn=window[call[1]];
    if(typeof fn==='function')fn.apply(element,args);
  }
  ['click','change','input','keydown','submit','blur'].forEach(function(kind){
    document.addEventListener(kind,function(event){
      var element=event.target instanceof Element?event.target.closest('[data-grid-'+kind+']'):null;
      if(!element)return;
      if(kind==='submit')event.preventDefault();
      gridRunAction(element.getAttribute('data-grid-'+kind),element,event);
    });
  });
  document.addEventListener('click',function(event){
    var button=event.target instanceof Element?event.target.closest('[data-grid-import-audit]'):null;
    if(!button)return;
    var id=button.dataset.gridImportAudit;
    if(/^\d+$/.test(id||''))openChecklistImportModal(Number(id),button.dataset.gridImportLabel);
  });

  /* ── Role flags (server-rendered) ── */
  var GRID_IS_ADMIN = (document.getElementById('gridPageConfig').dataset.isAdmin==='1');
  var GRID_CAN_ASSIGN = (document.getElementById('gridPageConfig').dataset.canAssign==='1');
  var GRID_CAN_REPORT = (document.getElementById('gridPageConfig').dataset.canReport==='1');
  // The people list answers only those who may assign controls or raise findings (/grid/api/users).
  var GRID_CAN_PICK_PEOPLE = (document.getElementById('gridPageConfig').dataset.canPickPeople==='1');

  /* ═══════════════════════════════════════════════════════════════════════
     HELPERS
     ═══════════════════════════════════════════════════════════════════════ */
  function esc(s){if(!s)return '';const d=document.createElement('div');d.textContent=s;return d.innerHTML.replace(/"/g,'&quot;').replace(/'/g,'&#39;');}
  function gridColor(value){return /^#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?$/.test(String(value||''))?value:'var(--accent)';}
  document.addEventListener('click',function(event){
    var deleteButton=event.target.closest('.js-grid-delete-audit');
    if(deleteButton){
      event.stopPropagation();
      deleteAudit(Number(deleteButton.dataset.auditId),deleteButton.dataset.auditName,deleteButton.dataset.fromDetail==='true');
      return;
    }
    var audit=event.target.closest('.js-start-framework-audit');
    if(audit){startAuditForFramework(Number(audit.dataset.frameworkId),audit.dataset.frameworkName);return;}
    var assess=event.target.closest('.js-assess-vendor');
    if(assess)gridOpenAssessModal(Number(assess.dataset.vendorId),assess.dataset.vendorName);
  });
  document.addEventListener('keydown',function(event){
    var audit=event.target.closest('.js-start-framework-audit');
    if(audit&&(event.key==='Enter'||event.key===' ')){
      event.preventDefault();
      startAuditForFramework(Number(audit.dataset.frameworkId),audit.dataset.frameworkName);
    }
  });
  function fwLabel(a){return a.framework_names&&a.framework_names.length?a.framework_names.join(' + '):a.framework_name||'';}
  function fmtDate(ts){
    if(!ts) return '—';
    try{
      const d=new Date(ts.length===10?ts+'T00:00:00':ts.replace(' ','T'));
      if(isNaN(d.getTime()))return 'Invalid date';
      return d.toLocaleDateString('en-GB',{day:'numeric',month:'short',year:'numeric'});
    }catch(e){return 'Invalid date';}
  }
  function timeAgo(ts){
    if(!ts)return '';
    const d=new Date(ts.includes('T')?ts:ts+'Z');
    const s=Math.floor((Date.now()-d.getTime())/1000);
    if(s<60)return 'just now';if(s<3600)return Math.floor(s/60)+' min ago';
    if(s<86400)return Math.floor(s/3600)+'h ago';return Math.floor(s/86400)+'d ago';
  }
  function statusBadge(s){
    const m={planning:{c:'badge-draft',l:'PLANNING'},in_progress:{c:'badge-progress',l:'IN PROGRESS'},
             complete:{c:'badge-complete',l:'COMPLETE'},completed:{c:'badge-complete',l:'COMPLETE'},
             open:{c:'badge-draft',l:'OPEN'},closed:{c:'badge-complete',l:'CLOSED'},
             resolved:{c:'badge-complete',l:'RESOLVED'}};
    const st=m[(s||'').toLowerCase()]||{c:'badge-draft',l:(s||'UNKNOWN').toUpperCase()};
    return '<span class="badge '+st.c+'">'+esc(st.l)+'</span>';
  }
  function riskBadge(r){
    if(!r)return '';
    const cls={critical:'risk-critical',high:'risk-high',medium:'risk-medium',low:'risk-low'};
    return '<span class="ctrl-risk '+(cls[r.toLowerCase()]||'')+'">'+(r||'').toUpperCase()+'</span>';
  }
  async function api(url,methodOrOpts,body){
    // PLAN-36 T06 (findings.md F08): kept the exact same "return null on any
    // failure" contract deliberately -- this function has ~90 call sites in
    // this file, most already showing their own toast on a null/falsy
    // result, so switching to a thrown error (like every other module's
    // apiFetch migration this session) would need each one individually
    // audited to avoid turning a handled failure into an uncaught
    // exception, which isn't safe to do without testing each site. What
    // this migration still gets for free at every call site: real
    // timeout/abort protection (the old code could hang forever), and a
    // safe, classified error logged to the console instead of a raw
    // exception.
    var opts;
    if(typeof methodOrOpts==='string'){
      opts={method:methodOrOpts};
      if(body!==undefined){opts.headers={'Content-Type':'application/json'};opts.body=JSON.stringify(body);}
    }else{opts=methodOrOpts||{};}
    try{
      return await ApiClient.request(url, { method: opts.method, body: opts.body, headers: opts.headers, actionId: url });
    }catch(e){console.warn('API error:',url,e.detail||e.message);return null;}
  }
  function showModal(html){
    document.getElementById('gridModal').innerHTML='<div class="modal-overlay" data-grid-click="if(event.target===this)closeModal()">'+
      '<div class="modal-box" data-s="sd461c96">'+html+'</div></div>';
  }
  window.closeModal=function(){document.getElementById('gridModal').innerHTML='';};
  function spinner(){return '<div data-s="s810afb2"><div class="spinner" data-s="s266e9b0"></div></div>';}

  /* ═══════════════════════════════════════════════════════════════════════
     SPA ROUTER
     ═══════════════════════════════════════════════════════════════════════ */
  const routes={
    '/grid/':'dashboard','/grid':'dashboard',
    '/grid/audits':'audits','/grid/controls':'controls',
    '/grid/evidence':'evidence','/grid/findings':'findings','/grid/frameworks':'frameworks',
    '/grid/vendors':'vendors','/grid/reports':'reports','/grid/chat':'chat'
  };
  const breadcrumbs={
    dashboard:'Dashboard',audits:'Audits',controls:'Controls',
    evidence:'Evidence',findings:'Findings',frameworks:'Frameworks',vendors:'Vendors',
    reports:'Reports',chat:'Ask GRID AI'
  };

  const gridRouter={
    current:null,
    navigate:function(path,replace){
      if(replace)history.replaceState(null,'',path);
      else history.pushState(null,'',path);
      this.resolve();
    },
    resolve:function(){
      const path=location.pathname.replace(/\/$/,'') || '/grid';
      // Check for audit detail: /grid/audits/123
      const auditMatch=path.match(/^\/grid\/audits\/(\d+)$/);
      let view=auditMatch?'audit-detail':(routes[path]||'dashboard');

      if(view===this.current)return;
      this.current=view;

      // Hide all views, show target
      document.querySelectorAll('.spa-view').forEach(v=>v.classList.remove('active'));
      const el=document.getElementById('view-'+view);
      if(el)el.classList.add('active');

      // Breadcrumb
      document.getElementById('gridBreadcrumb').textContent=breadcrumbs[view]||(auditMatch?'Audit Detail':'Dashboard');

      // Sidebar active
      document.querySelectorAll('[data-spa]').forEach(a=>{
        a.classList.toggle('active',a.getAttribute('data-spa').replace(/\/$/,'')===path.replace(/\/$/,''));
      });
      // For audit detail, highlight the audits nav
      if(auditMatch)document.querySelector('[data-spa="/grid/audits"]')?.classList.add('active');

      // Load data for view
      this.load(view,auditMatch?parseInt(auditMatch[1]):null);
    },
    load:function(view,id){
      switch(view){
        case 'dashboard':loadDashboard();break;
        case 'audits':loadAudits();break;
        case 'audit-detail':loadAuditDetail(id);break;
        case 'controls':loadControls();break;
        case 'evidence':loadEvidencePage();break;
        case 'findings':loadFindings();break;
        case 'frameworks':loadFrameworks();break;
        case 'vendors':loadVendors();break;
        case 'reports':loadReports();loadSavedReports();break;
        case 'chat':/* chat is static */break;
      }
    }
  };
  window.gridRouter=gridRouter;

  // Intercept sidebar clicks for SPA navigation
  document.addEventListener('click',function(e){
    const a=e.target.closest('[data-spa]');
    if(a){e.preventDefault();gridRouter.navigate(a.getAttribute('data-spa'));}
  });
  window.addEventListener('popstate',function(){gridRouter.resolve();});

  /* ═══════════════════════════════════════════════════════════════════════
     DASHBOARD VIEW
     ═══════════════════════════════════════════════════════════════════════ */
  let allDashAudits=[];

  async function loadDashboard(){
    const data=await api('/grid/api/dashboard');
    const ncs=await api('/grid/api/ncs');
    const activity=await api('/grid/api/activity');

    if(data){
      document.getElementById('gridCompliancePct').textContent=(data.completionPct||0)+'%';
      document.getElementById('gridComplianceTrend').querySelector('span').textContent=(data.completeControls||0)+' of '+(data.totalControls||0)+' controls';
      document.getElementById('gridComplianceBar').style.width=(data.completionPct||0)+'%';
      document.getElementById('gridActiveAudits').textContent=data.totalAudits||0;
      document.getElementById('gridControlsAssessed').textContent=data.completeControls||0;
      document.getElementById('gridControlsTrend').querySelector('span').textContent=
        (data.totalControls?Math.round(data.completeControls/data.totalControls*100):0)+'% complete';

      const openNCs=ncs?ncs.filter(n=>n.status==='open').length:0;
      document.getElementById('gridOpenNCs').textContent=openNCs;
      document.getElementById('gridNCsSub').textContent=openNCs===1?'non-conformance':'non-conformances';

      populateAuditStatus(data.audits||[]);
      populateEvidenceDonut(data);

      allDashAudits=data.audits||[];
      renderDashAuditsTable(allDashAudits);
    }

    populateActivity(activity||[]);
    document.getElementById('gridLastUpdated').textContent='just now';
    loadProgramDashboard();
    // Sentinel cross-module: check for active data breach
    gridCheckSentinelBreach();
    // Onboarding banner
    var ob=document.getElementById('gridOnboardBanner');
    if(ob&&!localStorage.getItem('hide_grid_onboard')){ob.style.display=(data&&(data.totalAudits||0)===0)?'':'none';}
    // Quick-add link on zero-count stat card
    var qa=document.getElementById('gridActiveAudits');
    if(qa&&(data&&(data.totalAudits||0)===0)&&!qa.dataset.qaAdded){qa.dataset.qaAdded='1';qa.insertAdjacentHTML('afterend','<a href="#" data-grid-click="event.preventDefault();gridRouter.navigate(\'/grid/audits\');setTimeout(function(){openNewAuditModal()},100)" data-s="s61d2d1c" data-sd="block">+ Create first audit</a>');}
  }

  async function gridCheckSentinelBreach(){
    // Only someone who may open Sentinel is told about a breach; for everyone else the request would be refused.
    if(document.getElementById('gridPageConfig').dataset.sentinel!=='1')return;
    try{
      const resp=await fetch('/sentinel/api/active-breach');
      if(!resp.ok) return;
      const info=await resp.json();
      const banner=document.getElementById('gridSentinelBanner');
      if(!banner) return;
      if(info.active){
        banner.style.display='flex';
        const detail=document.getElementById('gridSentinelBannerDetail');
        if(detail) detail.textContent=(info.title||'Data breach active')+' — ensure audit evidence is being collected for affected systems.';
      } else {
        banner.style.display='none';
      }
    }catch(e){}
  }

  function populateAuditStatus(audits){
    const el=document.getElementById('gridAuditStatus');
    if(!audits.length){el.innerHTML='<div data-s="s35ad83f">No audits yet</div>';return;}
    el.innerHTML=audits.slice(0,5).map(a =>
      '<div data-s="sccd4412" data-sd="flex" data-grid-click="gridRouter.navigate(\'/grid/audits/'+a.id+'\')">'+
        '<div><div data-s="s3da0680">'+esc(a.name)+'</div>'+
        '<div data-s="s3823a5b">'+esc(fwLabel(a)||'—')+'</div></div>'+
        statusBadge(a.status)+'</div>'
    ).join('');
  }

  function populateEvidenceDonut(data){
    const audits=data.audits||[];
    let collected=0,total=0;
    audits.forEach(a=>{collected+=(a.complete_controls||0);total+=(a.total_controls||0);});
    collected=Math.max(0,Math.min(total,collected));
    const pending=Math.max(0,total-collected);
    const pct=total?Math.round(collected/total*100):0;
    const circ=2*Math.PI*56;
    const doneArc=document.getElementById('gridEvCollectedArc');
    const pendingArc=document.getElementById('gridEvPendingArc');
    doneArc.querySelector('title').textContent='Collected: '+collected+' controls';
    pendingArc.querySelector('title').textContent='Pending: '+pending+' controls';
    function paint(){
      doneArc.style.visibility=collected?'visible':'hidden';
      pendingArc.style.visibility=pending?'visible':'hidden';
      doneArc.setAttribute('stroke-dashoffset',String(circ*(1-collected/(total||1))));
      pendingArc.setAttribute('transform','rotate('+(-90+360*collected/(total||1))+' 70 70)');
      pendingArc.setAttribute('stroke-dashoffset',String(circ*(1-pending/(total||1))));
    }
    if(window.matchMedia('(prefers-reduced-motion: reduce)').matches)paint();
    else requestAnimationFrame(()=>requestAnimationFrame(paint));
    document.getElementById('gridEvPct').textContent=total?pct+'%':String.fromCharCode(8212);
    document.getElementById('gridEvCaption').textContent=total?'COLLECTED':'NO AUDIT CONTROLS';
    document.getElementById('gridEvCollected').textContent=collected;
    document.getElementById('gridEvPending').textContent=pending;
    document.getElementById('gridEvOverdue').textContent=0;
  }

  function populateActivity(items){
    const el=document.getElementById('gridRecentActivity');
    if(!items.length){el.innerHTML='<div data-s="s35ad83f">No recent activity</div>';return;}
    el.innerHTML=items.slice(0,6).map((a,i)=>{
      const color=a.action?.includes('evidence')?'var(--accent)':a.action?.includes('control')?'var(--green-status)':
                  a.action?.includes('nc')?'var(--red)':'var(--amber)';
      return '<div class="tl-item"><div class="tl-col"><div class="tl-dot" data-sv="box-shadow:0 0 0 2px '+color+'"></div>'+
        (i<items.length-1?'<div class="tl-line"></div>':'')+'</div>'+
        '<div class="tl-content"><div class="tl-name">'+esc(a.action||'Activity')+(a.entity_name?' — '+esc(a.entity_name):'')+'</div>'+
        '<div class="tl-date">'+timeAgo(a.created_at)+'</div></div></div>';
    }).join('');
  }

  function renderDashAuditsTable(items){
    const body=document.getElementById('gridAuditsBody');
    if(!items.length){body.innerHTML='<tr><td colspan="6" data-s="s2e587c2">No audits yet. Create your first audit to get started.</td></tr>';return;}
    body.innerHTML=items.map(r=>{
      const pct=r.total_controls?Math.round((r.complete_controls||0)/r.total_controls*100):0;
      return '<tr data-s="s3b6a3a6" data-grid-click="gridRouter.navigate(\'/grid/audits/'+r.id+'\')">'+
        '<td data-s="seed0f8f">'+esc(r.name)+'</td>'+
        '<td>'+esc(fwLabel(r)||'—')+'</td>'+
        '<td>'+statusBadge(r.status)+'</td>'+
        '<td><div data-s="s250fc4e" data-sd="flex"><div class="pbar" data-s="se31d3b1"><div class="pbar-fill" data-sv="width:'+pct+'%"></div></div><span data-s="s19841af">'+pct+'%</span></div></td>'+
        '<td data-s="se1e124f">'+fmtDate(r.audit_date)+'</td>'+
        '<td>'+esc(r.lead_name||'—')+'</td></tr>';
    }).join('');
  }

  window.filterGridAudits=function(status,chip){
    document.querySelectorAll('#gridStatusFilters .filter-chip').forEach(c=>c.classList.remove('active'));
    chip.classList.add('active');
    renderDashAuditsTable(status==='all'?allDashAudits:allDashAudits.filter(r=>r.status===status||(status==='complete'&&r.status==='completed')));
  };

  /* ─── Program Dashboard ─────────────────────────────────────────── */
  async function loadProgramDashboard(){
    var el=document.getElementById('programDashboardContent');
    if(!el)return;
    var d=await api('/grid/api/program-dashboard');
    if(!d){el.innerHTML='<div data-s="sb314795">Unable to load program data</div>';return;}

    var html='';
    /* Summary stat cards */
    html+='<div data-s="s919089e" data-sd="grid">';
    var cards=[
      {label:'Overall Compliance',value:d.overall_pct+'%',color:d.overall_pct>=80?'var(--success,#16a34a)':d.overall_pct>=50?'var(--warning,#d97706)':'var(--danger,#dc2626)'},
      {label:'Total Audits',value:d.total_audits,color:'var(--accent)'},
      {label:'Controls Complete',value:d.complete_controls+'/'+d.total_controls,color:'var(--success,#16a34a)'},
      {label:'Controls Overdue',value:d.overdue_controls,color:'var(--danger,#dc2626)'},
      {label:'Total NCs',value:d.nc_total,color:'var(--warning,#d97706)'},
      {label:'Critical Open',value:d.nc_critical_open,color:'var(--danger,#dc2626)'},
    ];
    cards.forEach(function(c){
      html+='<div data-s="sc7f1abc">'+
        '<div data-sv="font-size:22px;font-weight:800;color:'+c.color+'">'+(Number(c.value)||0)+'</div>'+
        '<div data-s="s3823a5b">'+c.label+'</div></div>';
    });
    html+='</div>';

    /* Per-audit progress bars */
    var audits=d.audits||[];
    if(audits.length){
      html+='<div data-s="s49f14f8">';
      html+='<div data-s="s155b953">Per-Audit Compliance</div>';
      audits.forEach(function(a){
        var pct=a.completion_pct||0;
        var barCol=pct>=80?'var(--success,#16a34a)':pct>=50?'var(--warning,#d97706)':'var(--danger,#dc2626)';
        var lockIcon=a.is_locked?'<svg viewBox="0 0 24 24" fill="none" stroke="var(--muted)" stroke-width="2" data-s="s8bd3941"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0110 0v4"/></svg> ':'';
        html+='<div data-s="sfcdb2ff" data-sd="flex">'+
          '<div data-s="s49f369d" title="'+esc(a.name)+'">'+lockIcon+esc(a.name)+'</div>'+
          '<div data-s="sd9a8ca6">'+
            '<div data-sv="width:'+pct+'%;height:100%;background:'+barCol+';border-radius:4px;transition:width .5s"></div>'+
          '</div>'+
          '<div data-s="s47f4734">'+pct+'%</div>'+
          '<div data-s="s5e4afbb">'+esc(fwLabel(a))+'</div>'+
        '</div>';
      });
      html+='</div>';
    }

    /* NC Summary bar */
    if(d.nc_total>0){
      var closedPct=Math.round(d.nc_closed/d.nc_total*100);
      html+='<div data-s="s87c136d">'+
        '<div data-s="sc945a5a">NC Resolution Progress</div>'+
        '<div data-s="sd57ae4c" data-sd="flex">'+
          '<div data-s="s30fe1c6">'+
            '<div data-sv="width:'+closedPct+'%;height:100%;background:var(--success,#16a34a);border-radius:4px;transition:width .5s"></div>'+
          '</div>'+
          '<span data-s="s19841af">'+d.nc_closed+'/'+d.nc_total+' closed ('+closedPct+'%)</span>'+
        '</div>'+
      '</div>';
    }

    /* Score trend (simple text list if data exists) */
    var trends=d.score_trends||[];
    if(trends.length){
      html+='<div><div data-s="sc945a5a">Compliance Score Trend (Latest Snapshots)</div>';
      html+='<div data-s="s1bdcdd1" data-sd="flex">';
      var seen={};
      trends.forEach(function(t){
        if(seen[t.audit_id])return;
        seen[t.audit_id]=true;
        var col=t.score>=80?'var(--success,#16a34a)':t.score>=50?'var(--warning,#d97706)':'var(--danger,#dc2626)';
        html+='<div data-s="s934ecc8" data-sd="flex">'+
          '<span data-sv="font-size:20px;font-weight:800;color:'+col+'">'+t.score+'%</span>'+
          '<span data-s="s1fd8c81">'+esc(t.audit_name)+'</span>'+
        '</div>';
      });
      html+='</div></div>';
    }

    el.innerHTML=html;
  }

  /* ═══════════════════════════════════════════════════════════════════════
     AUDITS LIST VIEW
     ═══════════════════════════════════════════════════════════════════════ */
  async function loadAudits(){
    const grid=document.getElementById('auditsGrid');
    grid.innerHTML=spinner();
    const audits=await api('/grid/api/audits');
    if(!audits||!audits.length){
      grid.innerHTML='<div class="empty-state" data-s="s068a8dd"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M9 5H7a2 2 0 00-2 2v12a2 2 0 002 2h10a2 2 0 002-2V7a2 2 0 00-2-2h-2"/><rect x="9" y="3" width="6" height="4" rx="1"/></svg>'+
        '<div class="empty-state-title">No audits yet</div><div class="empty-state-text">Create your first audit to start tracking compliance.</div>'+
        '<button class="btn btn-primary" data-grid-click="openNewAuditModal()">Create Audit</button></div>';
      return;
    }
    grid.innerHTML=audits.map(a=>{
      const pct=a.total_controls?Math.round((a.complete_controls||0)/a.total_controls*100):0;
      const delBtn=GRID_IS_ADMIN
        ?'<button class="btn-audit-delete js-grid-delete-audit" title="Delete audit" data-audit-id="'+Number(a.id)+'" data-audit-name="'+esc(a.name)+'">'
          +'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="14" height="14"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14H6L5 6"/><path d="M10 11v6M14 11v6"/><path d="M9 6V4h6v2"/></svg>'
          +'</button>'
        :'';
      return '<div class="audit-card" data-grid-click="gridRouter.navigate(\'/grid/audits/'+a.id+'\')">'+
        '<div class="audit-card-header"><div><div class="audit-card-name">'+esc(a.name)+'</div>'+
        '<div class="audit-card-fw">'+esc(fwLabel(a)||'No framework')+'</div></div>'+
        '<div data-s="s250fc4e" data-sd="flex">'+statusBadge(a.status)+delBtn+'</div></div>'+
        '<div class="pbar"><div class="pbar-fill" data-sv="width:'+pct+'%"></div></div>'+
        '<div class="audit-card-stats">'+
          '<div class="audit-mini-stat"><div class="num">'+pct+'%</div><div class="lbl">Complete</div></div>'+
          '<div class="audit-mini-stat"><div class="num">'+(a.total_controls||0)+'</div><div class="lbl">Controls</div></div>'+
          '<div class="audit-mini-stat"><div class="num">'+fmtDate(a.audit_date)+'</div><div class="lbl">Due</div></div>'+
        '</div></div>';
    }).join('');
  }

  /* ── Delete audit (admin only) ─────────────────────────────────────────── */
  window.deleteAudit=async function(id,name,fromDetail){
    if(!confirm('Delete audit "'+name+'"?\n\nThis will permanently remove the audit, all its controls, findings, non-conformances and evidence links. This cannot be undone.')) return;
    try {
      await ApiClient.request('/grid/api/audits/'+id, {
        method: 'DELETE',
        headers: {'X-Requested-With':'XMLHttpRequest'},
        actionId: 'grid.audit.delete',
      });
      showToast('Audit deleted','success');
      gridRouter.navigate('/grid/audits');
    } catch (e) {
      showToast(e.detail||'Failed to delete audit','error');
    }
  };

  window.openNewAuditModal=async function(){
    const fws=await api('/grid/api/frameworks')||[];
    const fwOpts=fws.map(f=>'<option value="'+f.id+'">'+esc(f.name)+'</option>').join('');
    // IMS: also fetch unified active frameworks for multi-select
    let ariaFws=[];
    try{const r=await fetch('/aria/api/frameworks');if(r.ok){const d=await r.json();ariaFws=d.items||[];}}catch(e){}
    const imsOpts=ariaFws.map(f=>'<option value="'+f.id+'">'+esc(f.name)+'</option>').join('');
    showModal(
      '<div class="modal-title">New Audit</div>'+
      '<button class="modal-close" data-grid-click="closeModal()">&times;</button>'+
      '<form data-grid-submit="return createAudit(event)" id="newAuditForm">'+
        '<div class="form-group"><label>Audit Name</label><input name="name" required placeholder="e.g. ISO 27001 Annual Audit"></div>'+
        // IMS toggle
        '<div class="form-group" data-s="s6935cbf">'+
          '<label data-s="s7bc87d4" data-sd="flex">'+
            '<input type="checkbox" id="imsAuditToggle" data-grid-change="toggleImsAudit()" data-s="s53d332d">'+
            'Integrated Management System (IMS) Audit'+
          '</label>'+
          '<div data-s="sbc021dc">Select multiple frameworks — mapped controls will be grouped and shared evidence satisfies both.</div>'+
          '<div id="imsAuditPanel" data-s="sd2c171b" data-sd="none">'+
            '<label data-s="s7fe4ee8" data-sd="block">Frameworks to include (select all that apply)</label>'+
            '<select id="imsAuditFrameworks" multiple size="4" data-s="sf081028">'+imsOpts+'</select>'+
            '<div data-s="sbc021dc">Hold Ctrl/Cmd to select multiple frameworks.</div>'+
          '</div>'+
        '</div>'+
        '<div id="singleFwPanel">'+
          '<div class="form-group"><label>Framework</label><select name="framework_id">'+fwOpts+'</select></div>'+
        '</div>'+
        '<div data-s="s4a37ffe" data-sd="grid">'+
          '<div class="form-group"><label>Start Date</label><input type="date" name="start_date"></div>'+
          '<div class="form-group"><label>End Date</label><input type="date" name="end_date"></div>'+
        '</div>'+
        '<div data-s="s4a37ffe" data-sd="grid">'+
          '<div class="form-group"><label>Audit Date (Due)</label><input type="date" name="audit_date"></div>'+
          '<div class="form-group"><label>Audit Type</label><select name="audit_type"><option>External</option><option>Internal</option><option>Surveillance</option><option>IMS</option></select></div>'+
        '</div>'+
        '<div data-s="s130cb5e" data-sd="flex">'+
          '<button type="button" class="btn btn-secondary" data-grid-click="closeModal()">Cancel</button>'+
          '<button type="submit" class="btn btn-primary" id="createAuditBtn">Create Audit</button></div>'+
      '</form>'
    );
  };

  window.toggleImsAudit=function(){
    const on=document.getElementById('imsAuditToggle').checked;
    document.getElementById('imsAuditPanel').style.display=on?'block':'none';
    document.getElementById('singleFwPanel').style.display=on?'none':'block';
    const btn=document.getElementById('createAuditBtn');
    if(btn)btn.textContent=on?'Create IMS Audit':'Create Audit';
  };

  window.createAudit=async function(e){
    e.preventDefault();
    const f=e.target;
    const isIms=document.getElementById('imsAuditToggle')&&document.getElementById('imsAuditToggle').checked;
    let body;
    if(isIms){
      const sel=document.getElementById('imsAuditFrameworks');
      const fwIds=Array.from(sel.selectedOptions).map(o=>parseInt(o.value));
      if(fwIds.length<2){if(typeof showToast==='function')showToast('Select at least 2 frameworks for an IMS audit','error');return false;}
      body={
        name:f.name.value,
        is_integrated:1,
        framework_ids:fwIds,
        framework_id:fwIds[0],  // primary framework for display
        start_date:f.start_date.value,end_date:f.end_date.value,
        audit_date:f.audit_date.value,audit_type:'IMS'
      };
    } else {
      body={name:f.name.value,framework_id:parseInt(f.framework_id.value),
                  start_date:f.start_date.value,end_date:f.end_date.value,
                  audit_date:f.audit_date.value,audit_type:f.audit_type.value};
    }
    const res=await api('/grid/api/audits',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    if(res&&res.id){
      closeModal();
      if(typeof showToast==='function')showToast(isIms?'IMS Audit created — controls from all frameworks loaded':'Audit created','success');
      gridRouter.navigate('/grid/audits/'+res.id);
    } else {
      if(typeof showToast==='function')showToast('Failed to create audit','error');
    }
    return false;
  };

  /* ═══════════════════════════════════════════════════════════════════════
     AUDIT DETAIL VIEW
     ═══════════════════════════════════════════════════════════════════════ */
  const _AUDIT_STATUSES=['Planning','Active','Review','Complete'];

  function _buildStepper(current){
    const idx=_AUDIT_STATUSES.indexOf(current);
    let h='<div class="audit-stepper">';
    _AUDIT_STATUSES.forEach((s,i)=>{
      if(i>0) h+='<div class="audit-step-connector'+(i<=idx?' done':'')+'"></div>';
      const cls=i<idx?'done':i===idx?'active':'';
      const icon=i<idx?'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" width="12" height="12"><polyline points="20 6 9 17 4 12"/></svg>':''+(i+1);
      h+='<div class="audit-step '+cls+'" data-status="'+s+'" data-grid-click="setAuditStatus(\''+s+'\')">'+
         '<div class="audit-step-num">'+icon+'</div>'+s+'</div>';
    });
    return h+'</div>';
  }

  async function loadAuditDetail(id){
    const el=document.getElementById('auditDetailContent');
    el.innerHTML=spinner();
    const audit=await api('/grid/api/audits/'+id);
    if(!audit){el.innerHTML='<div class="empty-state"><div class="empty-state-title">Audit not found</div></div>';return;}
    window._currentAuditId=id;

    const controls=audit.controls||[];
    const total=controls.length;
    const complete=controls.filter(c=>c.status==='Complete').length;
    const pct=total?Math.round(complete/total*100):0;

    el.innerHTML=
      /* ── Header ── */
      '<div class="section-header"><div><div class="section-title">'+esc(audit.name)+'</div>'+
      '<div class="audit-detail-meta">'+
        '<span><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="14" height="14"><path d="M12 22s-8-4.5-8-11.8A8 8 0 0 1 12 2a8 8 0 0 1 8 8.2c0 7.3-8 11.8-8 11.8z"/></svg>'+esc(fwLabel(audit)||'No framework')+'</span>'+
        '<span><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="14" height="14"><path d="M16 21v-2a4 4 0 00-4-4H6a4 4 0 00-4-4v2"/><circle cx="9" cy="7" r="4"/></svg>'+esc(audit.audit_type||'External')+'</span>'+
        (audit.start_date?'<span><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="14" height="14"><rect x="3" y="4" width="18" height="18" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/></svg>'+fmtDate(audit.start_date)+(audit.end_date?' — '+fmtDate(audit.end_date):'')+'</span>':'')+
        (audit.audit_date?'<span>Due '+fmtDate(audit.audit_date)+'</span>':'')+
      '</div></div>'+
      '<div class="header-actions">'+
      ' <button class="btn btn-secondary" data-grid-click="gridRouter.navigate(\'/grid/audits\')">'+
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="14" height="14"><polyline points="15 18 9 12 15 6"/></svg> Back</button>'+
      ' <button class="btn btn-secondary" data-grid-click="showCreateFollowupModal('+id+')" title="Create follow-up audit">'+
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="14" height="14"><polyline points="17 1 21 5 17 9"/><path d="M3 11V9a4 4 0 014-4h14"/></svg> Follow-up</button>'+
      ' <button class="btn btn-secondary" data-grid-click="showCrossCycleView('+id+')" title="Cross-cycle NC comparison">'+
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="14" height="14"><circle cx="18" cy="18" r="3"/><circle cx="6" cy="6" r="3"/><path d="M13 6h3a2 2 0 012 2v7"/><path d="M11 18H8a2 2 0 01-2-2V9"/></svg> Compare Cycles</button>'+
      (GRID_CAN_REPORT?' <a class="btn btn-secondary" href="/grid/api/audits/'+Number(id)+'/package" title="Download the complete authorized audit review package">Audit package</a>':'')+
      (GRID_CAN_ASSIGN && controls.length?' <button class="btn btn-secondary" data-grid-click="showBulkControlAssignment('+Number(id)+')">Assign controls</button>':'')+
      (Number(audit.framework_id)>0?' <a class="btn btn-secondary" href="/aria/frameworks?register_from_grid_audit='+Number(id)+'" title="Find this audit framework in the document and evidence register">Framework register</a>':'')+
      (GRID_IS_ADMIN?' <button class="btn btn-danger js-grid-delete-audit" data-audit-id="'+Number(id)+'" data-audit-name="'+esc(audit.name)+'" data-from-detail="true" title="Delete this audit">'+
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="14" height="14"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14H6L5 6"/><path d="M10 11v6M14 11v6"/><path d="M9 6V4h6v2"/></svg> Delete Audit</button>':'')+
      '</div></div>'+

      /* ── Audit lineage ribbon ── */
      '<div id="auditLineageRibbon" data-s="sda12f28"></div>'+

      /* ── Status workflow stepper ── */
      _buildStepper(audit.status||'Planning')+

      /* ── Stats row ── */
      '<div class="stats-row" data-s="s49f14f8">'+
        '<div class="stat-card stat-card-hero"><div class="stat-label">Completion</div><div class="stat-value">'+pct+'%</div>'+
        '<div class="pbar"><div class="pbar-fill" data-sv="width:'+pct+'%;background:white"></div></div></div>'+
        '<div class="stat-card"><div class="stat-label">Total Controls</div><div class="stat-value">'+total+'</div></div>'+
        '<div class="stat-card"><div class="stat-label">Complete</div><div class="stat-value" data-s="sf941d6e">'+complete+'</div></div>'+
        '<div class="stat-card"><div class="stat-label">Remaining</div><div class="stat-value" data-s="s08935a7">'+(total-complete)+'</div></div>'+
      '</div>'+

      /* ── Where the controls stand (audit workflow plan, C2 to C5) ── */
      (controls.length?'<div class="card" data-s="s49f14f8"><div class="card-header"><div class="card-title">Where the controls stand</div></div>'+
        '<div id="auditTracking" class="grid-track"><div class="grid-team-muted">Loading...</div></div></div>':'')+
      '<div class="card"><div class="card-header"><div class="card-title">Finding heatmap</div></div>'+
        '<div id="auditFindingHeatmap" aria-live="polite">Loading recorded findings...</div></div>'+

      /* ── Audit Program panel (collapsible) ── */
      '<div class="card" data-s="s49f14f8">'+
        '<div class="card-header" data-s="s3b6a3a6" data-grid-click="toggleAuditProgram()">'+
          '<div class="card-title" data-s="s250fc4e" data-sd="flex">'+
            '<svg id="programChevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="16" height="16" data-s="s700c7c7"><polyline points="6 9 12 15 18 9"/></svg>'+
            'Audit Program'+
          '</div>'+
          '<span data-s="s1fd8c81" id="programSavedLabel"></span>'+
        '</div>'+
        '<div id="auditProgramBody" data-s="s5d5b077" data-sd="none">'+
          '<div class="audit-program-grid">'+
            '<div class="audit-program-field full-width"><label>Scope</label>'+
              '<textarea id="ap_scope" rows="2" placeholder="Define the boundaries and coverage of this audit...">'+esc(audit.scope||'')+'</textarea></div>'+
            '<div class="audit-program-field full-width"><label>Objective</label>'+
              '<textarea id="ap_objective" rows="2" placeholder="What this audit aims to achieve...">'+esc(audit.objective||'')+'</textarea></div>'+
            '<div class="audit-program-field full-width"><label>Criteria</label>'+
              '<textarea id="ap_criteria" rows="2" placeholder="Standards, regulations, or benchmarks being audited against...">'+esc(audit.criteria||'')+'</textarea></div>'+
            '<div class="audit-program-field full-width"><label>Methodology</label>'+
              '<textarea id="ap_methodology" rows="2" placeholder="Approach: document review, interviews, sampling, testing...">'+esc(audit.methodology||'')+'</textarea></div>'+
            '<div class="audit-program-field full-width"><label>Conclusion</label>'+
              '<textarea id="ap_conclusion" rows="2" placeholder="Overall audit conclusion (fill in after review)...">'+esc(audit.conclusion||'')+'</textarea></div>'+
            '<div class="audit-program-field"><label>End Date</label>'+
              '<input type="date" id="ap_end_date" value="'+esc(audit.end_date||'')+'"></div>'+
            '<div class="audit-program-field"><label>Auditor</label>'+
              '<input type="text" id="ap_auditor" value="'+esc(audit.auditor||'')+'" placeholder="Lead auditor name"></div>'+
          '</div>'+
          '<div class="audit-program-actions">'+
            '<button class="btn btn-primary" data-grid-click="saveAuditProgram('+id+')">Save Program</button>'+
          '</div>'+
        '</div>'+
      '</div>'+

      /* ── Locked banner ── */
      (audit.is_locked?
        '<div data-s="s0d18d70" data-sd="flex">'+
          '<svg viewBox="0 0 24 24" fill="none" stroke="#dc2626" stroke-width="2" data-s="s3fbf2cc"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0110 0v4"/></svg>'+
          '<div data-s="s97445a8"><span data-s="s7346668">Audit Locked</span>'+
            '<span data-s="s7653ea3">This audit has been signed off and locked. No further changes allowed.</span></div>'+
          '<button class="btn btn-secondary" data-s="s2b11652" data-grid-click="unlockAudit('+id+')">Unlock</button>'+
        '</div>':'')+

      /* ── Sign-off panel ── */
      '<div class="card" data-s="s49f14f8">'+
        '<div class="card-header"><div class="card-title">Conclusion & Sign-off</div></div>'+
        '<div data-s="s01b9273">'+
          '<div data-s="s2b583d7">'+
            '<label data-s="sbf00562" data-sd="block">Audit Conclusion</label>'+
            '<textarea id="signoff_conclusion" rows="3" '+(audit.is_locked?'disabled':'')
              +' data-grid-blur="saveAuditField('+id+',\'conclusion\',this.value)" placeholder="Summarise audit findings, overall compliance posture, and recommendations...">'
              +esc(audit.conclusion||'')+'</textarea>'+
          '</div>'+
          '<div id="signoffPanel" data-s="s1b0f499"></div>'+
        '</div>'+
      '</div>'+

      /* ── Audit team ── */
      '<div class="card">'+
        '<div class="card-header"><div class="card-title">Audit team</div></div>'+
        '<div id="auditTeamPanel" class="grid-team"></div>'+
      '</div>'+

      /* ── Controls list ── */
      '<div class="card"><div class="card-header"><div class="card-title">Controls ('+total+')</div>'+
      '<div data-s="sca6f5db" data-sd="flex">'+
        '<button class="btn btn-secondary" data-s="s2cbaf86" data-grid-import-audit="'+Number(id)+'" data-grid-import-label="'+esc(fwLabel(audit)||'ISO 27001')+'">'+
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="14" height="14" data-s="s9aff941"><path d="M14 2H6a2 2 0 00-2 2v16a2 2 0 002 2h12a2 2 0 002-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="12" y1="18" x2="12" y2="12"/><polyline points="9 15 12 12 15 15"/></svg>'+
          'Import Checklist</button>'+
        '<button class="btn btn-secondary" data-s="sb60ba9e" data-grid-click="openAiChecklistModal('+id+')" title="AI generates post-incident checklist items based on the linked breach or incident">'+
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="14" height="14" data-s="s9aff941"><path d="M12 2a4 4 0 014 4v1h2a2 2 0 012 2v10a2 2 0 01-2 2H6a2 2 0 01-2-2V9a2 2 0 012-2h2V6a4 4 0 014-4z"/><circle cx="9" cy="13" r="1"/><circle cx="15" cy="13" r="1"/><path d="M10 17h4"/></svg>'+
          'AI Checklist</button>'+
        '<button class="btn btn-secondary" data-s="sb60ba9e" data-grid-click="autoAttachAuditPolicies('+id+')" title="Scan all controls and automatically attach matching approved ARIA policies as evidence">'+
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="14" height="14" data-s="s9aff941"><path d="M4 19.5A2.5 2.5 0 016.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 014 19.5v-15A2.5 2.5 0 016.5 2z"/></svg>'+
          'Auto-Attach ARIA Policies</button>'+
        (!controls.length?'<button class="btn btn-primary" data-s="s2cbaf86" data-grid-click="populateAuditControls('+id+')">Load Framework Controls</button>':'')+
      '</div>'+
      '</div>'+
      '<div id="ctrlFilterNote" class="grid-filter-note" data-s="sda12f28" hidden></div>'+
      (controls.length?controls.map(c=>{
        const imsBadge = c.ims_status
          ? '<span class="ims-badge ims-'+(/^[a-z_]+$/.test(c.ims_status)?c.ims_status:'unknown')+'" title="IMS: '+esc(c.ims_status)+'" data-s="s5dd2a67">'+esc(String(c.ims_status).toUpperCase())+'</span>'
          : '';
        return '<div class="ctrl-row" data-ctrl-row="'+c.id+'" data-s="s3b6a3a6" data-grid-click="openControlDetail('+c.id+','+id+')">'+
          '<div class="ctrl-id">'+esc(c.control_id||c.name?.substring(0,8)||'—')+'</div>'+
          '<div class="ctrl-name">'+esc(c.name)+imsBadge+'<div class="grid-team-role" data-ctrl-age="'+c.id+'"></div></div>'+
          riskBadge(c.risk_level)+
          '<div data-s="s6c2dda9">'+statusBadge(c.status)+'</div>'+
          '<div data-s="sc84c3ee">'+esc(c.assignee_name||'Unassigned')+'</div>'+
          '<svg viewBox="0 0 24 24" fill="none" stroke="var(--muted)" stroke-width="2" data-s="s5bd2bdb"><polyline points="9 18 15 12 9 6"/></svg>'+
        '</div>';
      }).join(''):'<div data-s="s4b7d3af">No controls added. Click "Load Framework Controls" above or upload a checklist.</div>')+
      '</div>';

    // Load lineage ribbon and sign-offs asynchronously
    loadAuditLineage(id);
    loadSignoffs(id, audit.is_locked);
    loadAuditTeam(id, audit.is_locked);
    if(controls.length)loadAuditTracking(id);
    loadAuditFindingHeatmap(id);
  }

  async function loadAuditFindingHeatmap(aid){
    const panel=document.getElementById('auditFindingHeatmap');if(!panel)return;
    const data=await api('/grid/api/audits/'+aid+'/finding-heatmap');
    if(!data||data.coverage!=='complete'){
      panel.textContent='Finding coverage could not be verified. Try again later.';return;
    }
    const stages=['Open','RCA','CAP Submitted','Approved','Implementation','Verification','Closed'];
    const severity=['minor','major','critical'];
    let html='<p>Recorded findings: '+Number(data.finding_total)+' across '+Number(data.controls)+
      ' controls. Counts reflect this audit only; an empty cell means no finding was recorded.</p>'+
      '<div class="table-scroll"><table class="data-table"><caption>Findings by severity and stage</caption><thead><tr><th>Severity</th>'+stages.map(s=>'<th>'+esc(s)+'</th>').join('')+'</tr></thead><tbody>';
    severity.forEach(s=>{
      html+='<tr><th scope="row">'+esc(s)+'</th>';
      stages.forEach(stage=>{
        const cell=data.cells.find(c=>c.severity===s&&c.stage===stage);
        const count=Number(cell?.count||0);
        const href='/grid/findings?audit_id='+Number(aid)+'&severity='+encodeURIComponent(s)+'&cap_status='+encodeURIComponent(stage);
        html+='<td><a href="'+href+'" aria-label="'+count+' '+esc(s)+' findings at '+esc(stage)+' stage">'+count+'</a></td>';
      });
      html+='</tr>';
    });
    html+='</tbody></table></div>';
    if(data.unclassified)html+='<p>'+Number(data.unclassified)+' finding(s) have an unclassified severity or stage; review the full findings list.</p>';
    if(!data.finding_total)html+='<p>No findings recorded. This does not assert that the audit has no risk.</p>';
    panel.innerHTML=html;
  }

  window.showBulkControlAssignment=async function(auditId){
    const [audit,people]=await Promise.all([
      api('/grid/api/audits/'+auditId),
      api('/grid/api/audits/'+auditId+'/eligible-assignees')
    ]);
    if(!audit||!Array.isArray(people)){if(typeof showToast==='function')showToast('Could not load eligible people','error');return;}
    const controls=audit.controls||[];
    showModal('<div class="modal-header"><h2>Assign audit controls</h2><button type="button" class="modal-close" data-grid-click="closeModal()" aria-label="Close">&times;</button></div>'+
      '<p>Assignments are limited to 500 controls at a time. Only people who can answer work in this audit unit are listed.</p>'+
      '<label for="bulkAssignee">Assignee</label><select id="bulkAssignee">'+
        '<option value="">Choose a person</option>'+people.map(p=>'<option value="'+Number(p.id)+'">'+esc(p.full_name)+'</option>').join('')+'</select>'+
      '<label for="bulkDue">Due date (optional: blank keeps each control\'s date)</label><input id="bulkDue" type="date">'+
      '<fieldset><legend>Controls to assign</legend><label><input type="radio" name="bulkMode" value="selected" checked> Selected controls</label> '+
      '<label><input type="radio" name="bulkMode" value="all"> All matching filters</label></fieldset>'+
      '<label for="bulkSelected">Select controls (Ctrl or Cmd to choose several)</label>'+
      '<select id="bulkSelected" multiple size="8">'+controls.map(c=>'<option value="'+Number(c.id)+'">'+esc(c.control_id||'')+' · '+esc(c.name||'')+'</option>').join('')+'</select>'+
      '<label for="bulkStatus">Status filter (all matching)</label><select id="bulkStatus"><option value="">Any status</option>'+[
        'Not Started','In Progress','Complete'].map(s=>'<option value="'+s+'">'+s+'</option>').join('')+'</select>'+
      '<label for="bulkRisk">Risk filter (all matching)</label><select id="bulkRisk"><option value="">Any risk</option>'+[
        'Low','Medium','High','Critical'].map(s=>'<option value="'+s+'">'+s+'</option>').join('')+'</select>'+
      '<div class="modal-footer"><button type="button" class="btn btn-secondary" data-grid-click="closeModal()">Cancel</button>'+
      '<button type="button" class="btn btn-primary" data-grid-click="submitBulkControlAssignment('+Number(auditId)+')">Assign controls</button></div>');
  };

  window.submitBulkControlAssignment=async function(auditId){
    const person=Number(document.getElementById('bulkAssignee')?.value||0);
    const all=document.querySelector('input[name="bulkMode"]:checked')?.value==='all';
    const selected=Array.from(document.getElementById('bulkSelected')?.selectedOptions||[],o=>Number(o.value));
    if(!person||(!all&&!selected.length)){if(typeof showToast==='function')showToast('Choose a person and controls','error');return;}
    const body={assignee_id:person,due_date:document.getElementById('bulkDue').value||null,all_matching:all,
      control_ids:all?[]:selected,status:all?document.getElementById('bulkStatus').value:null,
      risk_level:all?document.getElementById('bulkRisk').value:null};
    const result=await api('/grid/api/audits/'+auditId+'/control-assignments','POST',body);
    if(!result){if(typeof showToast==='function')showToast('Assignment failed; check access, audit lock and filters','error');return;}
    closeModal();if(typeof showToast==='function')showToast(result.changed+' control(s) updated','success');loadAuditDetail(auditId);
  };

  /* ── Control tracking (audit workflow plan, C2 to C5) ── */
  var CONTROL_VIEWS={
    complete:'Complete',attention:'Needs attention',overdue:'Overdue',due_soon:'Due in 7 days',no_files:'Open with no files',
    age_lt7:'In this status under 7 days',age_d7_30:'In this status 7 to 30 days',age_gt30:'In this status over 30 days',
    waiting_unassigned:'Unassigned',waiting_assignee:'Waiting on the assignee',waiting_reviewer:'Waiting on a file review',
    waiting_assignment_reviewer:'Waiting on an answer review',
    files_approved:'Has approved files',files_pending:'Has files awaiting review',files_rejected:'Has rejected files'
  };
  var WAITING_LABELS={unassigned:'Nobody assigned',assignee:'the assignee',reviewer:'a file review',assignment_reviewer:'an answer review'};
  var _tracking=null;
  function _controlView(){var v=new URLSearchParams(location.search).get('controls');return CONTROL_VIEWS[v]?v:'';}
  function _ageText(info){
    if(!info||info.days===null||info.days===undefined)return '';
    var d=(info.at_least?'at least ':'')+info.days+(info.days===1?' day':' days')+' in this status';
    var w=info.waiting_on?(info.waiting_on==='unassigned'?'nobody assigned':'waiting on '+WAITING_LABELS[info.waiting_on]):'';
    return d+(w?' · '+w:'');
  }
  function _trackBtn(key,label,count){
    return '<li><button type="button" class="grid-track-item'+(_controlView()===key?' is-active':'')+'" aria-pressed="'+(_controlView()===key)+'" data-grid-click="setControlView(\''+key+'\')">'+
      '<span>'+esc(label)+'</span><b>'+esc(String(count))+'</b></button></li>';
  }
  function _applyControlView(){
    var view=_controlView();
    var t=_tracking;
    document.querySelectorAll('[data-ctrl-row]').forEach(function(row){
      var info=t&&t.controls[row.getAttribute('data-ctrl-row')];
      row.hidden=!!view&&!(info&&info.flags.indexOf(view)>=0);
    });
    var note=document.getElementById('ctrlFilterNote');
    if(note){
      note.hidden=!view;
      note.innerHTML=view?'Showing: '+esc(CONTROL_VIEWS[view])+' <button type="button" class="btn btn-secondary grid-team-btn" data-grid-click="setControlView(\'\')">Show all controls</button>':'';
    }
    document.querySelectorAll('#auditTracking [data-grid-click^="setControlView"]').forEach(function(b){
      var key=(/'([a-z0-9_]*)'/.exec(b.getAttribute('data-grid-click'))||[])[1];
      b.classList.toggle('is-active',key===view);b.setAttribute('aria-pressed',String(key===view));
    });
  }
  window.setControlView=function(key){
    var aid=window._currentAuditId;if(!aid)return;
    var next=(key&&key!==_controlView()&&CONTROL_VIEWS[key])?key:'';
    history.replaceState(null,'','/grid/audits/'+aid+(next?'?controls='+next:''));
    _applyControlView();
  };
  async function loadAuditTracking(aid){
    var el=document.getElementById('auditTracking');if(!el)return;
    var t=await api('/grid/api/audits/'+aid+'/tracking');
    if(!t||window._currentAuditId!==aid){if(el&&!t)el.innerHTML='<div class="grid-team-muted">Could not load the tracking figures.</div>';return;}
    _tracking=t;
    var tl=t.tiles,f=t.files;
    var pct=tl.total?Math.round(tl.complete/tl.total*100):0;
    var w=function(n){return f.total?(n/f.total*100).toFixed(1):0;};
    el.innerHTML=
      '<div><div class="grid-track-h">At a glance</div><ul class="grid-track-list">'+
        _trackBtn('complete','Progress ('+pct+'% complete)',tl.complete+' of '+tl.total)+
        _trackBtn('attention','Needs attention',tl.attention)+
        _trackBtn('overdue','Overdue',tl.overdue)+
        _trackBtn('due_soon','Due in 7 days',tl.due_soon)+
        _trackBtn('no_files','Open with no files',tl.no_files)+
      '</ul></div>'+
      '<div><div class="grid-track-h">Time in current status</div><ul class="grid-track-list">'+
        _trackBtn('age_lt7','Under 7 days',t.ageing.lt7)+
        _trackBtn('age_d7_30','7 to 30 days',t.ageing.d7_30)+
        _trackBtn('age_gt30','Over 30 days',t.ageing.gt30)+
      '</ul><div class="grid-track-h" data-s="sda12f28">Waiting on</div><ul class="grid-track-list">'+
        _trackBtn('waiting_unassigned','Nobody assigned',t.waiting.unassigned)+
        _trackBtn('waiting_assignee','The assignee',t.waiting.assignee)+
        _trackBtn('waiting_reviewer','A file review (audit team)',t.waiting.reviewer)+
        _trackBtn('waiting_assignment_reviewer','An answer review',t.waiting.assignment_reviewer)+
      '</ul></div>'+
      '<div><div class="grid-track-h">Evidence files ('+f.total+')</div><ul class="grid-track-list">'+
        _trackBtn('files_approved','Approved',f.approved)+
        _trackBtn('files_pending','Awaiting review',f.pending)+
        _trackBtn('files_rejected','Rejected',f.rejected)+
      '</ul>'+
      (f.total?'<div class="grid-files-bar" role="img" aria-label="'+f.approved+' approved, '+f.pending+' awaiting review, '+f.rejected+' rejected">'+
        '<span class="is-approved" data-sv="width:'+w(f.approved)+'%"></span><span class="is-pending" data-sv="width:'+w(f.pending)+'%"></span>'+
        '<span class="is-rejected" data-sv="width:'+w(f.rejected)+'%"></span></div>':'')+
      '</div>'+
      (t.longest.length?'<div class="grid-track-wide"><div class="grid-track-h">Longest waiting</div>'+
        '<table class="grid-track-table"><thead><tr><th>Control</th><th>Status</th><th>Days</th><th>Waiting on</th></tr></thead><tbody>'+
        t.longest.map(function(c){
          return '<tr data-grid-click="openControlDetail('+c.id+','+aid+')"><td>'+(c.ref?'<span class="grid-ref">'+esc(c.ref)+'</span> ':'')+esc(c.name)+'</td>'+
            '<td>'+statusBadge(c.status)+'</td><td class="num">'+(c.days===null?'Unknown':(c.at_least?'≥ ':'')+c.days)+'</td>'+
            '<td>'+esc(c.waiting_on==='unassigned'?'Nobody assigned':c.waiting_on==='assignee'?(c.assignee_name||'The assignee'):WAITING_LABELS[c.waiting_on]||'')+'</td></tr>';
        }).join('')+'</tbody></table></div>':'');
    document.querySelectorAll('[data-ctrl-age]').forEach(function(n){n.textContent=_ageText(t.controls[n.getAttribute('data-ctrl-age')]);});
    _applyControlView();
  }

  window.saveAuditField=async function(aid,field,value){
    var body={};body[field]=value;
    try{
      await api('/grid/api/audits/'+aid,{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    }catch(e){}
  };

  /* ── Audit program panel helpers ── */
  window.toggleAuditProgram=function(){
    const body=document.getElementById('auditProgramBody');
    const chev=document.getElementById('programChevron');
    if(body.style.display==='none'){body.style.display='block';chev.style.transform='rotate(0deg)';}
    else{body.style.display='none';chev.style.transform='rotate(-90deg)';}
  };

  window.saveAuditProgram=async function(aid){
    const body={
      scope:document.getElementById('ap_scope').value,
      objective:document.getElementById('ap_objective').value,
      criteria:document.getElementById('ap_criteria').value,
      methodology:document.getElementById('ap_methodology').value,
      conclusion:document.getElementById('ap_conclusion').value,
      end_date:document.getElementById('ap_end_date').value,
      auditor:document.getElementById('ap_auditor').value,
    };
    const res=await api('/grid/api/audits/'+aid,{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    if(res&&res.ok){
      const lbl=document.getElementById('programSavedLabel');
      lbl.textContent='Saved';lbl.style.color='var(--green-status)';
      setTimeout(()=>{lbl.textContent='';},2500);
      if(typeof showToast==='function')showToast('Audit program saved','success');
    }else{
      if(typeof showToast==='function')showToast('Failed to save','error');
    }
  };

  window.setAuditStatus=async function(status){
    const aid=window._currentAuditId;
    if(!aid)return;
    const res=await api('/grid/api/audits/'+aid,{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({status:status})});
    if(res&&res.ok){
      if(typeof showToast==='function')showToast('Status → '+status,'success');
      loadAuditDetail(aid);
    }else{
      if(typeof showToast==='function')showToast('Failed to update status','error');
    }
  };

  /* ── Audit team (audit workflow plan, A2) ── */
  async function loadAuditTeam(auditId,isLocked){
    var panel=document.getElementById('auditTeamPanel');
    if(!panel)return;
    var data=await api('/grid/api/audits/'+auditId+'/team');
    panel.replaceChildren();
    if(!data){panel.append(_teamEl('p','The team could not be loaded.','grid-team-muted'));return;}
    var intro=_teamEl('p','Auditors work on the audits they are on; external auditors read only these audits. Audit Leads keep access to every audit in their unit.','grid-team-muted');
    panel.append(intro);
    var list=_teamEl('ul','','grid-team-list');
    (data.members||[]).forEach(function(m){
      var li=_teamEl('li','','grid-team-row');
      li.append(_teamEl('span',m.full_name,'grid-team-name'),_teamEl('span',m.team_role_label,'grid-team-role'));
      if(data.can_manage&&!isLocked){
        var rm=_teamEl('button','Remove','btn btn-secondary grid-team-btn');
        rm.type='button';
        rm.addEventListener('click',async function(){
          if(!confirm('Take '+m.full_name+' off this audit\'s team?'))return;
          await _teamCall('/grid/api/audits/'+auditId+'/team/'+m.user_id,{method:'DELETE'},'Removed from the team');
          loadAuditTeam(auditId,isLocked);
        });
        li.append(rm);
      }
      list.append(li);
    });
    if(!(data.members||[]).length)list.append(_teamEl('li','Nobody is on this audit\'s team yet.','grid-team-muted'));
    panel.append(list);
    if(!data.can_manage||isLocked)return;
    var people=await api('/grid/api/audits/'+auditId+'/team/candidates')||[];
    var form=_teamEl('form','','grid-team-add');
    var sel=document.createElement('select');
    sel.setAttribute('aria-label','Person to add to the audit team');
    var first=document.createElement('option');first.value='';first.textContent=people.length?'Add a person…':'Nobody else holds an audit role in this unit';
    sel.append(first);
    people.forEach(function(p){
      var o=document.createElement('option');
      o.value=p.user_id+':'+p.team_role;o.textContent=p.full_name+' · '+p.team_role_label;
      sel.append(o);
    });
    var add=_teamEl('button','Add to team','btn btn-primary grid-team-btn');add.type='submit';
    form.append(sel,add);
    form.addEventListener('submit',async function(e){
      e.preventDefault();
      if(!sel.value)return;
      var parts=sel.value.split(':');
      await _teamCall('/grid/api/audits/'+auditId+'/team',{method:'POST',body:{user_id:Number(parts[0]),team_role:parts[1]}},'Added to the team');
      loadAuditTeam(auditId,isLocked);
    });
    panel.append(form);
  }
  function _teamEl(tag,text,cls){var n=document.createElement(tag);if(text)n.textContent=text;if(cls)n.className=cls;return n;}
  async function _teamCall(url,opts,done){
    try{
      await ApiClient.request(url,{method:opts.method,body:opts.body,actionId:url});
      if(typeof showToast==='function')showToast(done,'success');
    }catch(e){if(typeof showToast==='function')showToast((e&&(e.detail||e.message))||'That did not work','error',8000);}
  }

  /* ── Sign-off workflow ── */
  async function loadSignoffs(auditId, isLocked){
    var el=document.getElementById('signoffPanel');
    if(!el)return;
    var signoffs=await api('/grid/api/audits/'+auditId+'/signoffs')||[];
    var leadSigned=signoffs.find(function(s){return s.role==='lead';});
    var reviewerSigned=signoffs.find(function(s){return s.role==='reviewer';});
    var html='<div data-s="s3fc81f4" data-sd="flex">';

    // Lead sign-off step
    html+='<div data-sv="flex:1;min-width:200px;padding:14px;border:1px solid var(--border);border-radius:var(--radius);'
      +(leadSigned?'background:rgba(22,163,106,0.08);border-color:#16a34a':'')+'">'+
      '<div data-s="s2a4ab5d">Step 1 — Lead Sign-off</div>';
    if(leadSigned){
      html+='<div data-s="se010629" data-sd="flex">'+
        '<svg viewBox="0 0 24 24" fill="none" stroke="#16a34a" stroke-width="2.5" data-s="sa1c8eab"><polyline points="20 6 9 17 4 12"/></svg>'+
        '<span data-s="s054b7e3">Signed</span></div>'+
        '<div data-s="s7fc448e">'+esc(leadSigned.user_name)+' — '+fmtDate(leadSigned.signed_at)+'</div>'+
        (leadSigned.comment?'<div data-s="sb1d812f">"'+esc(leadSigned.comment)+'"</div>':'')+
        (!isLocked?'<button class="btn btn-secondary" data-s="s5ba25c6" data-grid-click="revokeSignoff('+auditId+',\'lead\')">Revoke</button>':'');
    }else{
      html+='<div data-s="s4bb5f16">Awaiting lead auditor sign-off</div>'+
        '<input type="text" id="leadSignoffComment" placeholder="Comment (optional)" data-s="s38720f1">'+
        '<button class="btn btn-primary" data-s="s2cbaf86" data-grid-click="submitSignoff('+auditId+',\'lead\')">Sign as Lead</button>';
    }
    html+='</div>';

    // Reviewer sign-off step
    html+='<div data-sv="flex:1;min-width:200px;padding:14px;border:1px solid var(--border);border-radius:var(--radius);'
      +(reviewerSigned?'background:rgba(22,163,106,0.08);border-color:#16a34a':'')
      +(!leadSigned?'opacity:0.5':'')+'">'+
      '<div data-s="s2a4ab5d">Step 2 — Reviewer Sign-off</div>';
    if(reviewerSigned){
      html+='<div data-s="se010629" data-sd="flex">'+
        '<svg viewBox="0 0 24 24" fill="none" stroke="#16a34a" stroke-width="2.5" data-s="sa1c8eab"><polyline points="20 6 9 17 4 12"/></svg>'+
        '<span data-s="s054b7e3">Signed</span></div>'+
        '<div data-s="s7fc448e">'+esc(reviewerSigned.user_name)+' — '+fmtDate(reviewerSigned.signed_at)+'</div>'+
        (reviewerSigned.comment?'<div data-s="sb1d812f">"'+esc(reviewerSigned.comment)+'"</div>':'')+
        (!isLocked?'<button class="btn btn-secondary" data-s="s5ba25c6" data-grid-click="revokeSignoff('+auditId+',\'reviewer\')">Revoke</button>':'');
    }else if(leadSigned){
      html+='<div data-s="s4bb5f16">Awaiting reviewer sign-off</div>'+
        '<input type="text" id="reviewerSignoffComment" placeholder="Comment (optional)" data-s="s38720f1">'+
        '<button class="btn btn-primary" data-s="s2cbaf86" data-grid-click="submitSignoff('+auditId+',\'reviewer\')">Sign as Reviewer</button>';
    }else{
      html+='<div data-s="s7fc448e">Lead must sign first</div>';
    }
    html+='</div>';

    // Lock step
    html+='<div data-sv="flex:1;min-width:200px;padding:14px;border:1px solid var(--border);border-radius:var(--radius);display:flex;flex-direction:column;justify-content:center;align-items:center;'
      +(isLocked?'background:rgba(22,163,106,0.08);border-color:#16a34a':'')
      +(!(leadSigned&&reviewerSigned)?'opacity:0.5':'')+'">'+
      '<div data-s="s2a4ab5d">Step 3 — Lock Audit</div>';
    if(isLocked){
      html+='<svg viewBox="0 0 24 24" fill="none" stroke="#16a34a" stroke-width="2" data-s="s2ddca21"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0110 0v4"/></svg>'+
        '<div data-s="sf406950">Locked</div>';
    }else if(leadSigned&&reviewerSigned){
      html+='<button class="btn btn-primary" data-s="s4f1ec33" data-grid-click="lockAudit('+auditId+')">'+
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="scb96a6c"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0110 0v4"/></svg>Lock Audit</button>';
    }else{
      html+='<div data-s="s7fc448e">Both sign-offs required</div>';
    }
    html+='</div></div>';
    el.innerHTML=html;
  }

  window.submitSignoff=async function(auditId,role){
    var commentEl=document.getElementById(role+'SignoffComment');
    var comment=commentEl?commentEl.value.trim():'';
    // Call the client directly so a refusal (for example the same person as lead and reviewer) shows its reason.
    var res=null,msg='Sign-off failed';
    try{
      res=await ApiClient.request('/grid/api/audits/'+auditId+'/signoffs',{method:'POST',body:{role:role,comment:comment||null},actionId:'signoff-'+role});
    }catch(e){msg=(e&&(e.detail||e.message))||msg;}
    if(res&&res.ok){
      if(typeof showToast==='function')showToast(role.charAt(0).toUpperCase()+role.slice(1)+' signed off','success');
      loadSignoffs(auditId,false);
    }else{
      if(typeof showToast==='function')showToast(msg,'error',8000);
    }
  };

  window.revokeSignoff=async function(auditId,role){
    if(!confirm('Revoke '+role+' sign-off? This will also unlock the audit if locked.'))return;
    await api('/grid/api/audits/'+auditId+'/signoffs/'+role,{method:'DELETE'});
    if(typeof showToast==='function')showToast('Sign-off revoked','success');
    loadAuditDetail(auditId);
  };

  window.lockAudit=async function(auditId){
    if(!confirm('Lock this audit? No further changes will be allowed until unlocked.'))return;
    var res=await api('/grid/api/audits/'+auditId+'/lock',{method:'POST'});
    if(res&&res.ok){
      if(typeof showToast==='function')showToast('Audit locked','success');
      loadAuditDetail(auditId);
    }else{
      var msg=(res&&res.detail)||'Failed to lock';
      if(typeof showToast==='function')showToast(msg,'error');
    }
  };

  window.unlockAudit=async function(auditId){
    if(!confirm('Unlock this audit? All sign-offs will be cleared.'))return;
    await api('/grid/api/audits/'+auditId+'/unlock',{method:'POST'});
    if(typeof showToast==='function')showToast('Audit unlocked','success');
    loadAuditDetail(auditId);
  };

  window.populateAuditControls=async function(auditId){
    try{
      var res=await api('/grid/api/audits/'+auditId+'/populate-controls','POST',{});
      if(res&&res.count){
        if(typeof showToast==='function')showToast(res.count+' controls loaded','success');
        loadAuditDetail(auditId);
      }else{
        if(typeof showToast==='function')showToast(res.message||'No controls found for this framework','warning');
      }
    }catch(err){
      if(typeof showToast==='function')showToast('Failed to load controls','error');
    }
  };

  /* ── Checklist Import Modal ──────────────────────────────────────────── */
  window.openChecklistImportModal=function(auditId,frameworkName){
    showModal(
      '<div class="modal-title">Import Checklist</div>'+
      '<button class="modal-close" data-grid-click="closeModal()">&times;</button>'+
      '<p data-s="s943e0fa">Upload an Excel, CSV, or PDF file containing your audit checklist. Controls and evidence requirements will be extracted automatically.</p>'+
      '<form id="checklistImportForm" data-grid-submit="return submitChecklistImport(event,'+auditId+')">'+
        '<div class="form-group"><label>File</label>'+
          '<input type="file" name="file" required accept=".xlsx,.xls,.csv,.pdf" data-s="se2c960f"></div>'+
        '<div class="form-group"><label>Framework</label>'+
          '<input type="text" name="framework_name" value="'+esc(frameworkName)+'" placeholder="e.g. ISO 27001"></div>'+
        '<div class="form-group" data-s="s250fc4e" data-sd="flex">'+
          '<input type="checkbox" name="skip_ai" id="cklSkipAi" data-s="s30e741d">'+
          '<label for="cklSkipAi" data-s="s5d3d95f">Skip AI risk scoring (faster)</label>'+
        '</div>'+
        '<div id="checklistPreview" data-s="s87c136d" data-sd="none"></div>'+
        '<div data-s="s130cb5e" data-sd="flex">'+
          '<button type="button" class="btn btn-secondary" data-grid-click="closeModal()">Cancel</button>'+
          '<button type="button" class="btn btn-secondary" id="cklParseBtn" data-grid-click="parseChecklistPreview('+auditId+')">Preview</button>'+
          '<button type="submit" class="btn btn-primary" id="cklImportBtn" disabled>Import Controls</button></div>'+
      '</form>'
    );
  };

  var _pendingChecklist=null;
  window.gridChecklistSetRisk=function(index,value){
    if(_pendingChecklist && _pendingChecklist[index] && ['Low','Medium','High','Critical'].includes(value))
      _pendingChecklist[index].risk_level=value;
  };

  window.parseChecklistPreview=async function(auditId){
    var form=document.getElementById('checklistImportForm');
    if(!form)return;
    var fileInput=form.querySelector('input[name="file"]');
    if(!fileInput||!fileInput.files.length){
      if(typeof showToast==='function')showToast('Select a file first','warning');return;
    }
    var parseBtn=document.getElementById('cklParseBtn');
    if(parseBtn){parseBtn.disabled=true;parseBtn.textContent='Parsing...';}
    var fd=new FormData();
    fd.append('file',fileInput.files[0]);
    fd.append('framework_name',form.querySelector('input[name="framework_name"]').value||'ISO 27001');
    fd.append('skip_ai',form.querySelector('input[name="skip_ai"]').checked?'true':'false');
    try{
      var data=await ApiClient.request('/grid/api/ai/parse-checklist', { method: 'POST', body: fd, actionId: 'grid.ai.parse_checklist' });
      _pendingChecklist=data.controls||[];
      var preview=document.getElementById('checklistPreview');
      if(preview){
        preview.style.display='block';
        preview.innerHTML='<div data-s="s61179ff">'+
          'Found '+_pendingChecklist.length+' controls'+(data.ai_scored?' with AI suggestions to review':'')+
        '</div>'+
        '<div data-s="sa0f62e4">The suggested score is not saved automatically. Choose a level for each control you wish to change from Medium. Suggested evidence must be added separately after review.</div>'+
        '<div data-s="s63a762c">'+
          '<table class="data-table" data-s="s6cb285c"><thead><tr><th>ID</th><th>Name</th><th>Suggested risk</th><th>Level to import</th><th>Suggested evidence</th></tr></thead><tbody>'+
          _pendingChecklist.map(function(c,index){
            var evCount=(c.suggested_evidence_items||[]).length;
            return '<tr><td data-s="s0d46dfe">'+esc(c.control_id||'—')+'</td>'+
              '<td>'+esc(c.name||'')+'</td>'+
              '<td>'+esc(c.suggested_risk_level||'No suggestion')+'</td>'+
              '<td><select aria-label="Import risk for '+esc(c.control_id||c.name||'control')+'" data-grid-change="gridChecklistSetRisk('+index+',this.value)">'+
              ['Low','Medium','High','Critical'].map(function(level){return '<option value="'+level+'"'+(c.risk_level===level?' selected':'')+'>'+level+'</option>';}).join('')+'</select></td>'+
              '<td data-s="s91a8701">'+(evCount||'—')+'</td></tr>';
          }).join('')+
          '</tbody></table>'+
        '</div>';
      }
      var impBtn=document.getElementById('cklImportBtn');
      if(impBtn)impBtn.disabled=false;
    }catch(e){
      if(typeof showToast==='function')showToast(e.detail||'Parse error','error');
    }
    if(parseBtn){parseBtn.disabled=false;parseBtn.textContent='Preview';}
  };

  window.submitChecklistImport=async function(e,auditId){
    e.preventDefault();
    if(!_pendingChecklist||!_pendingChecklist.length){
      if(typeof showToast==='function')showToast('Parse the file first','warning');return false;
    }
    var audit=await api('/grid/api/audits/'+auditId);
    if(!audit)return false;
    var body={audit_id:auditId,framework_id:audit.framework_id,controls:_pendingChecklist};
    var res=await api('/grid/api/controls/bulk',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    if(res&&res.count){
      closeModal();
      _pendingChecklist=null;
      if(typeof showToast==='function')showToast(res.count+' controls imported','success');
      loadAuditDetail(auditId);
    }else{
      if(typeof showToast==='function')showToast('Import failed','error');
    }
    return false;
  };

  /* ═══════════════════════════════════════════════════════════════════════
     AI POST-INCIDENT CHECKLIST
     ═══════════════════════════════════════════════════════════════════════ */
  var _aiChecklistItems=null;
  var _aiChecklistAuditId=null;
  var _aiChecklistTrace=null;

  window.openAiChecklistModal=async function(auditId){
    _aiChecklistAuditId=auditId;
    _aiChecklistItems=null;
    showModal(
      '<div class="modal-title">AI Post-Incident Checklist</div>'+
      '<button class="modal-close" data-grid-click="closeModal()">&times;</button>'+
      '<div id="aiClLoading" data-s="sd8c0226"></div>'+
      '<div id="aiClPreview" data-sd="none"></div>'+
      '<div id="aiClFooter" data-s="s130cb5e" data-sd="flex">'+
        '<button type="button" class="btn btn-secondary" data-grid-click="closeModal()">Cancel</button>'+
        '<button type="button" class="btn btn-primary" id="aiClAddBtn" data-grid-click="aiChecklistCommit()">Add to Audit</button>'+
      '</div>',
      {width:'720px'}
    );
    _aiChecklistTrace=window.ThinkingTrace.open(document.getElementById('aiClLoading'),{
      variant:'steps',
      activeLabel:'Analysing the incident',
      rows:[
        {primary:'Reading the linked incident'},
        {primary:'Identifying required checklist steps'},
        {primary:'Drafting the checklist'}
      ]
    });
    try{
      var data=await ApiClient.request('/grid/api/audits/'+auditId+'/ai-checklist', {
        method: 'POST', body: '{}', headers: {'Content-Type':'application/json'}, actionId: 'grid.ai.generate_checklist',
      });
      _aiChecklistItems=data.items||[];
      renderAiChecklistPreview(data);
    }catch(e){
      _aiChecklistTrace.destroy();
      var el=document.getElementById('aiClLoading');
      if(el) el.innerHTML='<div data-s="s8763236">'+esc(e.detail||'Failed to generate checklist')+'</div>';
    }
  };

  function renderAiChecklistPreview(data){
    if(_aiChecklistTrace){_aiChecklistTrace.destroy();_aiChecklistTrace=null;}
    var loading=document.getElementById('aiClLoading');
    if(loading) loading.style.display='none';
    var preview=document.getElementById('aiClPreview');
    if(!preview) return;
    preview.style.display='block';

    var inc=data.incident||{};
    var items=data.items||[];
    var categories={};
    items.forEach(function(item,idx){
      item._idx=idx;
      item._selected=true;
      var cat=item.category||'General';
      if(!categories[cat]) categories[cat]=[];
      categories[cat].push(item);
    });

    var html='<div data-s="s1524e42" data-sd="flex">'+
      '<div data-s="s90a61a7">'+
        '<div data-s="s6347016">Source</div>'+
        '<div data-s="seed0f8f">'+esc(inc.source_module==='sentinel'?'Sentinel Breach':'BCM Incident')+'</div>'+
      '</div>'+
      '<div data-s="s90a61a7">'+
        '<div data-s="s6347016">Incident</div>'+
        '<div data-s="seed0f8f">'+esc(inc.title||'Unknown')+'</div>'+
      '</div>'+
      '<div data-s="s90a61a7">'+
        '<div data-s="s6347016">Severity</div>'+
        '<div data-s="s531879e">'+esc((inc.severity||'medium').toUpperCase())+'</div>'+
      '</div>'+
      '<div data-s="s90a61a7">'+
        '<div data-s="s6347016">Items</div>'+
        '<div data-s="seed0f8f">'+items.length+'</div>'+
      '</div>'+
    '</div>';

    html+='<div data-s="s5a0c5e7">';
    Object.keys(categories).forEach(function(cat){
      html+='<div data-s="s2fa2f2b">'+esc(cat)+'</div>';
      categories[cat].forEach(function(item){
        var evHtml='';
        if(item.evidence_matches&&item.evidence_matches.length){
          item.evidence_matches.forEach(function(em){
            if(em.vault_items&&em.vault_items.length){
              evHtml+='<span data-s="sb553f1b" data-sd="inline-block" title="Found in Evidence Vault">'+esc(em.name)+'</span>';
            }else{
              evHtml+='<span data-s="s8484e9a" data-sd="inline-block" title="Not found in vault, upload needed">'+esc(em.name)+'</span>';
            }
          });
        }
        var policyHtml=item.policy_ref?'<div data-s="scc499eb">Policy: '+esc(item.policy_ref)+'</div>':'';
        html+='<div data-s="sa41a169" data-sd="flex">'+
          '<input type="checkbox" checked data-grid-change="toggleAiClItem('+item._idx+',this.checked)" data-s="s0ae6d26">'+
          '<div data-s="s59eddc6">'+
            '<div data-s="seb673ec">'+esc(item.name)+'</div>'+
            '<div data-s="sfc85ba5">'+esc(item.description||'')+'</div>'+
            policyHtml+
            (evHtml?'<div data-s="s96ad609">'+evHtml+'</div>':'')+
          '</div>'+
        '</div>';
      });
    });
    html+='</div>';

    preview.innerHTML=html;
    var footer=document.getElementById('aiClFooter');
    if(footer) footer.style.display='flex';
  }

  window.toggleAiClItem=function(idx,checked){
    if(_aiChecklistItems&&_aiChecklistItems[idx]){
      _aiChecklistItems[idx]._selected=checked;
    }
  };

  window.aiChecklistCommit=async function(){
    if(!_aiChecklistItems||!_aiChecklistAuditId) return;
    var selected=_aiChecklistItems.filter(function(it){return it._selected;});
    if(!selected.length){
      if(typeof showToast==='function') showToast('Select at least one item','warning');
      return;
    }
    var btn=document.getElementById('aiClAddBtn');
    if(btn){btn.disabled=true;btn.textContent='Adding...';}

    var audit=await api('/grid/api/audits/'+_aiChecklistAuditId);
    if(!audit){
      if(typeof showToast==='function') showToast('Could not load audit','error');
      if(btn){btn.disabled=false;btn.textContent='Add to Audit';}
      return;
    }

    var controls=selected.map(function(item){
      var evItems=(item.evidence_matches||[]).map(function(em){
        return {name:em.name,description:em.name,required:true};
      });
      if(!evItems.length&&item.evidence_required){
        var erList=Array.isArray(item.evidence_required)?item.evidence_required:item.evidence_required.split(',');
        erList.forEach(function(e){
          var n=(e||'').trim();
          if(n) evItems.push({name:n,description:n,required:true});
        });
      }
      return {
        control_id:'PI-'+(item.category||'GEN').substring(0,3).toUpperCase()+'-'+String(Math.floor(Math.random()*900)+100),
        name:item.name,
        description:(item.description||'')+(item.policy_ref?'\nPolicy reference: '+item.policy_ref:''),
        risk_level:'Medium',
        status:'Not Started',
        evidence_required:evItems
      };
    });

    var body={audit_id:_aiChecklistAuditId,framework_id:audit.framework_id,controls:controls};
    var res=await api('/grid/api/controls/bulk',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    if(res&&res.count){
      closeModal();
      _aiChecklistItems=null;
      if(typeof showToast==='function') showToast(res.count+' checklist items added','success');
      loadAuditDetail(_aiChecklistAuditId);
    }else{
      if(typeof showToast==='function') showToast('Failed to add items','error');
      if(btn){btn.disabled=false;btn.textContent='Add to Audit';}
    }
  };

  /* ═══════════════════════════════════════════════════════════════════════
     CONTROLS VIEW
     ═══════════════════════════════════════════════════════════════════════ */
  let allControls=[];
  async function loadControls(){
    const el=document.getElementById('controlsList');
    el.innerHTML=spinner();
    allControls=await api('/grid/api/controls')||[];
    renderControls(allControls);
  }

  function renderControls(items){
    const el=document.getElementById('controlsList');
    if(!items.length){el.innerHTML='<div data-s="s4b7d3af">No controls found</div>';return;}
    el.innerHTML=items.map(c=>
      '<div class="ctrl-row">'+
        '<div class="ctrl-id">'+esc(c.control_id||c.ref||'—')+'</div>'+
        '<div class="ctrl-name">'+esc(c.name)+(c.framework_name?'<span data-s="sec0c92b">'+esc(c.framework_name)+'</span>':'')+'</div>'+
        riskBadge(c.risk_level)+
        '<div data-s="s6c2dda9">'+statusBadge(c.status)+'</div>'+
        '<div data-s="sc84c3ee">'+esc(c.assignee_name||'Unassigned')+'</div>'+
      '</div>'
    ).join('');
  }

  window.filterControls=function(status,chip){
    chip.parentElement.querySelectorAll('.filter-chip').forEach(c=>c.classList.remove('active'));
    chip.classList.add('active');
    renderControls(status==='all'?allControls:allControls.filter(c=>c.status===status));
  };

  /* ═══════════════════════════════════════════════════════════════════════
     FINDINGS VIEW
     ═══════════════════════════════════════════════════════════════════════ */
  var _ncAuditFilterLoaded=false;
  /* Findings tiles (audit workflow plan, B3): each one filters the list and sets ?view= so the view can be shared. */
  var NC_VIEWS={
    past_due:{label:'Past due',tone:'is-bad'},
    due_7:{label:'Due in 7 days',tone:'is-warn'},
    unassigned:{label:'Unassigned',tone:'is-warn'},
    high_open:{label:'High severity open',tone:'is-bad'},
    closed_week:{label:'Closed this week',tone:'is-good'},
    closed:{label:'Closure rate',tone:''}
  };
  function isoDay(d){return d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0');}
  function ncRef(n){return n&&n.ref_no?'F-'+String(n.ref_no).padStart(3,'0'):'';}
  function _ncMatches(n,view){
    var today=new Date();var t=isoDay(today);
    var soon=new Date(today.getTime()+7*86400000);var weekAgo=new Date(today.getTime()-7*86400000);
    var open=n.cap_status!=='Closed';var due=(n.due_date||'').slice(0,10);
    switch(view){
      case 'past_due':return open&&!!due&&due<t;
      case 'due_7':return open&&!!due&&due>=t&&due<=isoDay(soon);
      case 'unassigned':return open&&!n.assigned_to;
      case 'high_open':return open&&(n.severity==='major'||n.severity==='critical');
      case 'closed_week':return !open&&(n.closed_at||'').slice(0,10)>=isoDay(weekAgo);
      case 'closed':return !open;
    }
    return true;
  }
  function _ncView(){var v=new URLSearchParams(location.search).get('view');return NC_VIEWS[v]?v:'';}
  window.setNcView=function(view){
    var next=(view&&view!==_ncView()&&NC_VIEWS[view])?view:'';
    history.replaceState(null,'','/grid/findings'+(next?'?view='+next:''));
    loadFindings();
  };
  function _renderNcTiles(ncs,view){
    var el=document.getElementById('ncTiles');if(!el)return;
    var closed=ncs.filter(function(n){return n.cap_status==='Closed';}).length;
    el.innerHTML=Object.keys(NC_VIEWS).map(function(k){
      var v=NC_VIEWS[k];
      var n=k==='closed'?(ncs.length?Math.round(closed/ncs.length*100)+'%':'None yet'):ncs.filter(function(x){return _ncMatches(x,k);}).length;
      return '<button type="button" class="grid-tile '+v.tone+(view===k?' is-active':'')+'" aria-pressed="'+(view===k)+'" data-grid-click="setNcView(\''+k+'\')">'+
        '<span class="grid-tile-n">'+esc(String(n))+'</span><span class="grid-tile-l">'+esc(v.label)+'</span></button>';
    }).join('');
    var note=document.getElementById('ncTileNote');
    if(note){
      note.hidden=!view;
      note.innerHTML=view?'Showing: '+esc(NC_VIEWS[view].label==='Closure rate'?'Closed findings':NC_VIEWS[view].label)+
        ' <button type="button" class="btn btn-secondary grid-team-btn" data-grid-click="setNcView(\'\')">Show all</button>':'';
    }
  }
  async function loadFindings(){
    const el=document.getElementById('findingsList');
    el.innerHTML=spinner();
    /* populate audit dropdown once */
    if(!_ncAuditFilterLoaded){
      _ncAuditFilterLoaded=true;
      var auds=await api('/grid/api/audits')||[];
      var sel=document.getElementById('ncAuditFilter');
      if(sel&&auds.length){auds.forEach(function(a){var o=document.createElement('option');o.value=a.id;o.textContent=a.name;sel.appendChild(o);});}
    }
    var audF=document.getElementById('ncAuditFilter');
    var capF=document.getElementById('ncCapFilter');
    var urlFilters=new URLSearchParams(location.search);
    var requestedAudit=urlFilters.get('audit_id');
    if(audF&&requestedAudit&&Array.from(audF.options).some(o=>o.value===requestedAudit))audF.value=requestedAudit;
    var requestedCap=urlFilters.get('cap_status');
    if(capF&&requestedCap&&Array.from(capF.options).some(o=>o.value===requestedCap))capF.value=requestedCap;
    var url='/grid/api/ncs'+(audF&&audF.value?'?audit_id='+encodeURIComponent(audF.value):'');
    const all=await api(url)||[];
    var view=_ncView();
    _renderNcTiles(all,view);
    var requestedSeverity=urlFilters.get('severity');
    var ncs=all.filter(function(n){return (!capF||!capF.value||n.cap_status===capF.value)&&
      (!requestedSeverity||n.severity===requestedSeverity)&&_ncMatches(n,view);});
    if(!ncs.length){el.innerHTML='<div data-s="s4b7d3af">No findings match the current filters</div>';return;}
    el.innerHTML='<table class="data-table"><thead><tr><th>Ref</th><th>Title</th><th>Severity</th><th>CAP Status</th><th>Mgmt</th><th>Audit</th><th>Assigned</th><th>Due</th></tr></thead><tbody>'+
      ncs.map(function(n){return '<tr data-s="s3b6a3a6" data-grid-click="openNCDetail('+n.id+')">'+
        '<td class="grid-ref">'+esc(ncRef(n)||'None')+'</td>'+
        '<td data-s="seed0f8f">'+esc(n.title||'NC-'+n.id)+'</td>'+
        '<td>'+riskBadge(n.severity)+'</td>'+
        '<td>'+_capBadge(n.cap_status)+'</td>'+
        '<td>'+_mgmtBadge(n.mgmt_response_status)+'</td>'+
        '<td>'+esc(n.audit_name||'—')+'</td>'+
        '<td data-s="s6cb285c">'+esc(n.assigned_name||'Unassigned')+'</td>'+
        '<td data-s="s7fc448e">'+(n.due_date?fmtDate(n.due_date):'Not set')+'</td></tr>';
      }).join('')+'</tbody></table>';
  }
  function _capBadge(s){
    if(!s)return '<span class="status-badge" data-s="s1323217">—</span>';
    var colors={'Open':'#6b7280','RCA':'#f59e0b','CAP Submitted':'#3b82f6','Approved':'#8b5cf6','Implementation':'#f97316','Verification':'#06b6d4','Closed':'#22c55e'};
    var c=colors[s]||'#6b7280';
    return '<span class="status-badge" data-sv="background:'+c+'1a;color:'+c+';border:1px solid '+c+'33">'+esc(s)+'</span>';
  }
  function _mgmtBadge(s){
    if(!s)return '<span data-s="s1fd8c81">Pending</span>';
    var c=s==='Approved'?'var(--green-status)':'#ef4444';
    return '<span class="status-badge" data-sv="background:'+c+'1a;color:'+c+';border:1px solid '+c+'33;font-size:11px">'+esc(s)+'</span>';
  }

  window.openNewNCModal=async function(prefill){
    prefill=prefill||{};
    var auds=await api('/grid/api/audits')||[];
    var audF=document.getElementById('ncAuditFilter');
    var preselect=prefill.audit_id?String(prefill.audit_id):(audF&&audF.value)?audF.value:'';
    var opts=auds.map(function(a){return '<option value="'+a.id+'"'+(String(a.id)===preselect?' selected':'')+'>'+esc(a.name)+'</option>';}).join('');
    showModal(
      '<div class="modal-title">New Finding</div>'+
      '<button class="modal-close" data-grid-click="closeModal()">&times;</button>'+
      '<form data-grid-submit="return createNC(event)">'+
        '<div class="form-group"><label>Audit</label><select name="audit_id" required><option value=""'+(preselect?'':' selected')+' disabled>Select an audit…</option>'+opts+'</select></div>'+
        '<input type="hidden" name="control_id" value="'+(prefill.control_id?Number(prefill.control_id):'')+'">'+
        '<div class="form-group"><label>Title</label><input name="title" required placeholder="Description of finding" value="'+esc(prefill.title||'')+'"></div>'+
        '<div class="form-group"><label>Severity</label><select name="severity"><option>minor</option><option>major</option><option>critical</option></select></div>'+
        '<div class="form-group"><label>Description</label><textarea name="description" rows="3" placeholder="Detailed description...">'+esc(prefill.description||'')+'</textarea></div>'+
        '<div data-s="s130cb5e" data-sd="flex">'+
          '<button type="button" class="btn btn-secondary" data-grid-click="closeModal()">Cancel</button>'+
          '<button type="submit" class="btn btn-primary">Create</button></div>'+
      '</form>'
    );
  };

  window.createNC=async function(e){
    e.preventDefault();
    const f=e.target;
    if(!f.audit_id.value){if(typeof showToast==='function')showToast('Select an audit','error');return false;}
    const res=await api('/grid/api/ncs',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({audit_id:parseInt(f.audit_id.value,10),title:f.title.value,severity:f.severity.value,description:f.description.value,
        control_id:f.control_id&&f.control_id.value?parseInt(f.control_id.value,10):null})});
    if(res&&res.id){closeModal();if(typeof showToast==='function')showToast('Finding created','success');if(gridRouter.current==='findings')loadFindings();}
    else if(typeof showToast==='function')showToast('Finding not created. Only the audit team raises findings.','error');
    return false;
  };

  window.raiseFindingFromRejection=async function(eid,cid){
    var ctrl=await api('/grid/api/controls/'+cid);
    if(!ctrl)return;
    var file=(ctrl.evidence_files||[]).find(function(x){return x.id===eid;})||{};
    var hist=await api('/grid/api/approvals/'+eid)||[];
    var rejected=hist.filter(function(h){return (h.status||'').toLowerCase()==='rejected'&&h.comments;});
    var reason=rejected.length?rejected[rejected.length-1].comments:'';
    var ref=ctrl.control_id?ctrl.control_id+' ':'';
    openNewNCModal({audit_id:ctrl.audit_id,control_id:cid,
      title:('Evidence rejected for '+ref+(ctrl.name||'')).slice(0,200),
      description:'File: '+(file.original_name||'')+(reason?'\nReason given: '+reason:'')});
  };

  /* ═══════════════════════════════════════════════════════════════════════
     NC DETAIL SLIDE PANEL + CAP LIFECYCLE
     ═══════════════════════════════════════════════════════════════════════ */
  var _capStages=['Open','RCA','CAP Submitted','Approved','Implementation','Verification','Closed'];
  var _capColors={'Open':'#6b7280','RCA':'#f59e0b','CAP Submitted':'#3b82f6','Approved':'#8b5cf6','Implementation':'#f97316','Verification':'#06b6d4','Closed':'#22c55e'};

  window.closeNCDetail=function(){
    var ov=document.getElementById('ncDetailOverlay');
    var pn=document.getElementById('ncDetailPanel');
    if(ov)ov.remove();
    if(pn)pn.remove();
    document.body.style.overflow='';
    loadFindings();
  };

  function _buildCAPStepper(capStatus){
    var idx=_capStages.indexOf(capStatus||'Open');
    if(idx<0)idx=0;
    var html='<div class="cap-stepper">';
    for(var i=0;i<_capStages.length;i++){
      if(i>0)html+='<div class="cap-step-connector'+(i<=idx?' done':'')+'"></div>';
      var cls='cap-step';
      if(i<idx)cls+=' done';
      else if(i===idx)cls+=' active';
      html+='<div class="'+cls+'"><div class="cap-step-num">'+(i+1)+'</div>'+esc(_capStages[i])+'</div>';
    }
    html+='</div>';
    return html;
  }

  window.openNCDetail=async function(ncid){
    closeNCDetail();
    var nc=await api('/grid/api/ncs/'+ncid);
    if(!nc){if(typeof showToast==='function')showToast('Finding not found','error');return;}
    var users=await _getUsers(nc.audit_id);
    var capIdx=_capStages.indexOf(nc.cap_status||'Open');
    if(capIdx<0)capIdx=0;
    var isClosed=nc.cap_status==='Closed';

    var overlay=document.createElement('div');
    overlay.className='nc-detail-overlay';
    overlay.id='ncDetailOverlay';
    overlay.onclick=function(e){if(e.target===overlay)closeNCDetail();};

    var panel=document.createElement('div');
    panel.className='nc-detail-panel';
    panel.id='ncDetailPanel';

    var sevOpts=['minor','major','critical'];

    panel.innerHTML=
      '<div class="nc-panel-header">'+
        '<div class="nc-panel-title">'+
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s518e7da"><path d="M10.29 3.86L1.82 18a2 2 0 001.71 3h16.94a2 2 0 001.71-3L13.71 3.86a2 2 0 00-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>'+
          (ncRef(nc)?'<span class="grid-ref">'+esc(ncRef(nc))+'</span> ':'')+esc(nc.title||'NC-'+nc.id)+
        '</div>'+
        '<button class="nc-panel-close" data-grid-click="closeNCDetail()" title="Close">'+
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="sd6af8c3"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>'+
        '</button>'+
      '</div>'+
      '<div class="nc-panel-body">'+
        '<div class="grid-tabs" role="tablist" aria-label="Finding">'+
          [['details','Details'],['comments','Comments'],['evidence','Evidence'],['history','History']].map(function(t){
            return '<button type="button" class="grid-tab" role="tab" id="ncTab-'+t[0]+'" aria-controls="ncPane-'+t[0]+'" aria-selected="'+(t[0]==='details')+'" data-grid-click="ncTab('+ncid+',\''+t[0]+'\')">'+t[1]+'</button>';
          }).join('')+
        '</div>'+
        '<div id="ncPane-details" role="tabpanel" aria-labelledby="ncTab-details">'+

        /* CAP Stepper */
        '<div class="nc-section">'+
          '<div class="nc-section-title">'+
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><path d="M22 11.08V12a10 10 0 11-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>'+
            'CAP Lifecycle'+
          '</div>'+
          '<div id="ncCapStepper">'+_buildCAPStepper(nc.cap_status)+'</div>'+
          '<div class="cap-action-btns" data-s="s8a77e5a">'+
            (capIdx>0?'<button class="btn btn-secondary" data-grid-click="revertCAPStatus('+ncid+')">'+
              '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="scb96a6c"><polyline points="1 4 1 10 7 10"/><path d="M3.51 15a9 9 0 102.13-9.36L1 10"/></svg>'+
              'Revert</button>':'')+
            (!isClosed?'<button class="btn btn-primary" data-grid-click="advanceCAPStatus('+ncid+')">'+
              'Advance'+
              '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s6b07859"><polyline points="9 18 15 12 9 6"/></svg>'+
              '</button>':'')+
          '</div>'+
        '</div>'+

        /* Properties: severity, status, assignee, dates */
        '<div class="nc-section">'+
          '<div class="nc-section-title">'+
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 00.33 1.82l.06.06a2 2 0 010 2.83 2 2 0 01-2.83 0l-.06-.06a1.65 1.65 0 00-1.82-.33 1.65 1.65 0 00-1 1.51V21a2 2 0 01-4 0v-.09A1.65 1.65 0 009 19.4a1.65 1.65 0 00-1.82.33l-.06.06a2 2 0 01-2.83-2.83l.06-.06A1.65 1.65 0 004.68 15a1.65 1.65 0 00-1.51-1H3a2 2 0 010-4h.09A1.65 1.65 0 004.6 9a1.65 1.65 0 00-.33-1.82l-.06-.06a2 2 0 012.83-2.83l.06.06A1.65 1.65 0 009 4.68a1.65 1.65 0 001-1.51V3a2 2 0 014 0v.09a1.65 1.65 0 001 1.51 1.65 1.65 0 001.82-.33l.06-.06a2 2 0 012.83 2.83l-.06.06A1.65 1.65 0 0019.4 9a1.65 1.65 0 001.51 1H21a2 2 0 010 4h-.09a1.65 1.65 0 00-1.51 1z"/></svg>'+
            'Properties'+
          '</div>'+
          '<div class="nc-form-grid">'+
            '<div class="nc-form-group"><label>Severity</label>'+
              '<select id="ncFldSeverity" data-grid-change="saveNCField('+ncid+',\'severity\',this.value)">'+
              sevOpts.map(function(s){return '<option'+(nc.severity===s?' selected':'')+'>'+s+'</option>';}).join('')+
              '</select></div>'+
            '<div class="nc-form-group"><label>Assigned To</label>'+
              '<select id="ncFldAssigned" data-grid-change="saveNCField('+ncid+',\'assigned_to\',this.value?parseInt(this.value):null)">'+
              '<option value="">Unassigned</option>'+
              users.map(function(u){return '<option value="'+u.id+'"'+(nc.assigned_to===u.id?' selected':'')+'>'+esc(u.full_name||u.username)+'</option>';}).join('')+
              '</select></div>'+
            '<div class="nc-form-group"><label>Due Date</label>'+
              '<input type="date" id="ncFldDue" value="'+esc(nc.due_date||'')+'" data-grid-change="saveNCField('+ncid+',\'due_date\',this.value)">'+
            '</div>'+
            '<div class="nc-form-group"><label>Target Date</label>'+
              '<input type="date" id="ncFldTarget" value="'+esc(nc.target_date||'')+'" data-grid-change="saveNCField('+ncid+',\'target_date\',this.value)">'+
            '</div>'+
            '<div class="nc-form-group"><label>Response Deadline</label>'+
              '<input type="date" id="ncFldRespDeadline" value="'+esc(nc.response_deadline||'')+'" data-grid-change="saveNCField('+ncid+',\'response_deadline\',this.value)">'+
            '</div>'+
            '<div class="nc-form-group"><label>Control</label>'+
              '<div data-s="s7a13193">'+
                esc(nc.ctrl_ref?nc.ctrl_ref+' — '+(nc.control_name||''):(nc.control_id?'Control #'+nc.control_id:'Not linked'))+
              '</div></div>'+
          '</div>'+
        '</div>'+

        /* Description */
        '<div class="nc-section">'+
          '<div class="nc-section-title">'+
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><path d="M14 2H6a2 2 0 00-2 2v16a2 2 0 002 2h12a2 2 0 002-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/></svg>'+
            'Description'+
          '</div>'+
          '<div class="nc-form-group full-width">'+
            '<textarea id="ncFldDesc" rows="3" data-grid-change="saveNCField('+ncid+',\'description\',this.value)">'+esc(nc.description||'')+'</textarea>'+
          '</div>'+
        '</div>'+

        /* Root Cause Analysis */
        '<div class="nc-section">'+
          '<div class="nc-section-title">'+
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>'+
            'Root Cause Analysis'+
          '</div>'+
          '<div class="nc-form-group full-width">'+
            '<textarea id="ncFldRCA" rows="4" placeholder="Describe the root cause of this non-conformance..." data-grid-change="saveNCField('+ncid+',\'root_cause\',this.value)">'+esc(nc.root_cause||'')+'</textarea>'+
          '</div>'+
        '</div>'+

        /* Corrective Action */
        '<div class="nc-section">'+
          '<div class="nc-section-title">'+
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><path d="M14.7 6.3a1 1 0 000 1.4l1.6 1.6a1 1 0 001.4 0l3.77-3.77a6 6 0 01-7.94 7.94l-6.91 6.91a2.12 2.12 0 01-3-3l6.91-6.91a6 6 0 017.94-7.94l-3.76 3.76z"/></svg>'+
            'Corrective Action'+
          '</div>'+
          '<div class="nc-form-group full-width">'+
            '<textarea id="ncFldCA" rows="4" placeholder="Corrective action to address the finding..." data-grid-change="saveNCField('+ncid+',\'corrective_action\',this.value)">'+esc(nc.corrective_action||'')+'</textarea>'+
          '</div>'+
        '</div>'+

        /* Preventive Action */
        '<div class="nc-section">'+
          '<div class="nc-section-title">'+
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>'+
            'Preventive Action'+
          '</div>'+
          '<div class="nc-form-group full-width">'+
            '<textarea id="ncFldPA" rows="4" placeholder="Preventive measures to stop recurrence..." data-grid-change="saveNCField('+ncid+',\'preventive_action\',this.value)">'+esc(nc.preventive_action||'')+'</textarea>'+
          '</div>'+
        '</div>'+

        /* Verification */
        '<div class="nc-section">'+
          '<div class="nc-section-title">'+
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><path d="M22 11.08V12a10 10 0 11-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>'+
            'Verification'+
          '</div>'+
          '<div class="nc-form-group full-width">'+
            '<textarea id="ncFldVerify" rows="3" placeholder="Verification notes — confirm effectiveness of actions taken..." data-grid-change="saveNCField('+ncid+',\'verification_notes\',this.value)">'+esc(nc.verification_notes||'')+'</textarea>'+
          '</div>'+
          (nc.verified_by_name?'<div data-s="sd1352ef">Verified by '+esc(nc.verified_by_name)+' on '+fmtDate(nc.verified_at)+'</div>':'')+
          (nc.closed_at?'<div data-s="s4ad2ee0">Closed on '+fmtDate(nc.closed_at)+'</div>':'')+
        '</div>'+

        /* Management Response */
        '<div class="nc-section">'+
          '<div class="nc-section-title" data-s="sa562f4f">'+
            '<span data-s="s2ce310b" data-sd="flex">'+
              '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><path d="M16 21v-2a4 4 0 00-4-4H5a4 4 0 00-4-4v2"/><circle cx="8.5" cy="7" r="4"/><path d="M20 8v6"/><path d="M23 11h-6"/></svg>'+
              'Management Response'+
            '</span>'+
            (nc.mgmt_response_status?
              '<span class="status-badge" data-sv="background:'+(nc.mgmt_response_status==='Approved'?'var(--green-status)':'#ef4444')+'1a;color:'+(nc.mgmt_response_status==='Approved'?'var(--green-status)':'#ef4444')+'">'+
                esc(nc.mgmt_response_status)+'</span>':'')+
          '</div>'+
          /* Show existing response if present */
          (nc.mgmt_response?
            '<div data-s="sb339b32">'+
              '<div data-s="s921e641">Manager Comment</div>'+
              '<div data-s="sf045bbe">'+esc(nc.mgmt_response)+'</div>'+
              (nc.mgmt_response_by_name?'<div data-s="sea04831">By '+esc(nc.mgmt_response_by_name)+' on '+fmtDate(nc.mgmt_response_at)+'</div>':'')+
            '</div>':'')+
          /* Approve / Reject form: only a submitted plan takes a decision (the server refuses any other stage) */
          (nc.cap_status!=='CAP Submitted'?
            '<div class="nc-form-group full-width" data-s="sda12f28">The decision opens once the plan is submitted.</div>':
          '<div id="ncMgmtForm">'+
            '<div class="nc-form-group full-width" data-s="sda12f28">'+
              '<label>Response Comment</label>'+
              '<textarea id="ncMgmtResponseText" rows="3" placeholder="Enter management response, feedback, or conditions for approval..."></textarea>'+
            '</div>'+
            '<div class="nc-form-group" data-s="sda12f28">'+
              '<label>Response Deadline</label>'+
              '<input type="date" id="ncMgmtDeadline" value="'+esc(nc.response_deadline||'')+'">'+
            '</div>'+
            '<div data-s="s62ee93e" data-sd="flex">'+
              '<button class="btn btn-primary" data-s="s1929afd" data-grid-click="submitMgmtResponse('+ncid+',\'Approved\')">'+
                '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="scb96a6c"><polyline points="20 6 9 17 4 12"/></svg>'+
                'Approve CAP</button>'+
              '<button class="btn btn-secondary" data-s="s05cd5b5" data-grid-click="submitMgmtResponse('+ncid+',\'Rejected\')">'+
                '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="scb96a6c"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>'+
                'Reject CAP</button>'+
            '</div>'+
          '</div>')+
        '</div>'+

        /* Effectiveness Review */
        '<div class="nc-section">'+
          '<div class="nc-section-title">'+
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><path d="M18 20V10"/><path d="M12 20V4"/><path d="M6 20v-6"/></svg>'+
            'Effectiveness Review'+
          '</div>'+
          '<div class="nc-form-group full-width">'+
            '<textarea id="ncFldEffReview" rows="4" placeholder="Review whether corrective and preventive actions were effective in addressing the root cause and preventing recurrence..." data-grid-change="saveNCField('+ncid+',\'effectiveness_review\',this.value)">'+esc(nc.effectiveness_review||'')+'</textarea>'+
          '</div>'+
        '</div>'+

        '</div>'+
        /* Linked Evidence */
        '<div id="ncPane-evidence" role="tabpanel" aria-labelledby="ncTab-evidence" hidden>'+
        '<div class="nc-section">'+
          '<div class="nc-section-title" data-s="sa562f4f">'+
            '<span data-s="s2ce310b" data-sd="flex">'+
              '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><path d="M21.44 11.05l-9.19 9.19a6 6 0 01-8.49-8.49l9.19-9.19a4 4 0 015.66 5.66l-9.2 9.19a2 2 0 01-2.83-2.83l8.49-8.48"/></svg>'+
              'Linked Evidence'+
            '</span>'+
            '<button class="btn btn-secondary" data-s="sc8e560d" data-grid-click="showLinkEvidencePicker('+ncid+')">+ Link Evidence</button>'+
          '</div>'+
          '<div id="ncLinkedEvidence"><div data-s="s48ac920">Loading...</div></div>'+
        '</div>'+
        '</div>'+
        /* Comments and history (audit workflow plan, B1 and B2) */
        '<div id="ncPane-comments" role="tabpanel" aria-labelledby="ncTab-comments" hidden>'+
          '<div id="ncCommentsList"></div>'+
          '<div class="grid-nc-comment-form">'+
            '<label for="ncCommentText" class="nc-section-title">Add a comment</label>'+
            '<textarea id="ncCommentText" rows="3" maxlength="4000" placeholder="Ask a question or note something about this finding"></textarea>'+
            '<label for="ncMentionPeople">Notify people (optional; Ctrl or Cmd to choose several)</label>'+
            '<select id="ncMentionPeople" multiple size="4" aria-describedby="ncMentionHelp"></select>'+
            '<p id="ncMentionHelp">People are selected by account, separately from comment text. Only people with access receive an in-app notice.</p>'+
            '<div><button type="button" class="btn btn-primary" data-grid-click="addNCComment('+ncid+')">Post comment</button></div>'+
          '</div>'+
        '</div>'+
        '<div id="ncPane-history" role="tabpanel" aria-labelledby="ncTab-history" hidden>'+
          '<ul id="ncHistoryList" class="grid-hist"></ul>'+
        '</div>'+

        /* Metadata */
        '<div class="nc-section" data-s="sb7fa751">'+
          '<div data-s="s77e5255" data-sd="flex">'+
            '<span>Created: '+fmtDate(nc.created_at)+'</span>'+
            (nc.audit_name?'<span>Audit: '+esc(nc.audit_name)+'</span>':'')+
            '<span>Ref: '+esc(ncRef(nc)||'NC-'+nc.id)+'</span>'+
          '</div>'+
        '</div>'+

      '</div>'+

      /* Footer with save indicator */
      '<div class="nc-panel-footer">'+
        '<div data-s="s7fc448e" id="ncSaveStatus">Changes auto-save on blur</div>'+
        '<div class="cap-action-btns">'+
          (capIdx>0?'<button class="btn btn-secondary" data-grid-click="revertCAPStatus('+ncid+')">'+
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="scb96a6c"><polyline points="1 4 1 10 7 10"/><path d="M3.51 15a9 9 0 102.13-9.36L1 10"/></svg>'+
            'Revert Stage</button>':'')+
          (!isClosed?'<button class="btn btn-primary" data-grid-click="advanceCAPStatus('+ncid+')">'+
            'Advance Stage'+
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s6b07859"><polyline points="9 18 15 12 9 6"/></svg>'+
            '</button>':'')+
        '</div>'+
      '</div>';

    document.body.appendChild(overlay);
    document.body.appendChild(panel);
    document.body.style.overflow='hidden';
    /* Load linked evidence asynchronously */
    _loadNCLinkedEvidence(ncid);
  };

  async function _loadNCLinkedEvidence(ncid){
    var el=document.getElementById('ncLinkedEvidence');
    if(!el)return;
    var items=await api('/grid/api/ncs/'+ncid+'/evidence')||[];
    if(!items.length){
      el.innerHTML='<div data-s="s7461577">No evidence linked yet. Use "+ Link Evidence" to attach proof of corrective action.</div>';
      return;
    }
    el.innerHTML=items.map(function(ev){
      var sizeStr=ev.file_size?(ev.file_size>1048576?(ev.file_size/1048576).toFixed(1)+' MB':(ev.file_size/1024).toFixed(0)+' KB'):'';
      return '<div data-s="s7f0cae0" data-sd="flex">'+
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="sdc0a975"><path d="M14 2H6a2 2 0 00-2 2v16a2 2 0 002 2h12a2 2 0 002-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>'+
        '<div data-s="s59eddc6">'+
          '<div data-s="s48a1c22">'+esc(ev.original_name)+'</div>'+
          '<div data-s="s1fd8c81">'+
            (ev.ctrl_ref?esc(ev.ctrl_ref)+' · ':'')+
            esc(ev.evidence_status||'')+(sizeStr?' · '+sizeStr:'')+
            (ev.linked_by_name?' · Linked by '+esc(ev.linked_by_name):'')+
          '</div>'+
        '</div>'+
        '<a href="/grid/api/evidence/file/'+ev.evidence_id+'/download" class="btn btn-secondary" data-s="s37be8d4" title="Download">'+
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s8bd3941"><path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>'+
        '</a>'+
        '<button class="btn btn-secondary" data-s="sbcf85d5" data-grid-click="unlinkNCEvidence('+ncid+','+ev.link_id+')" title="Unlink">'+
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s8bd3941"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>'+
        '</button>'+
      '</div>';
    }).join('');
  }

  window.ncTab=function(ncid,name){
    ['details','comments','evidence','history'].forEach(function(t){
      var tab=document.getElementById('ncTab-'+t),pane=document.getElementById('ncPane-'+t);
      if(tab)tab.setAttribute('aria-selected',String(t===name));
      if(pane)pane.hidden=t!==name;
    });
    if(name==='comments'){_loadNCComments(ncid);_loadNcMentionPeople(ncid);}
    if(name==='history')_loadNCHistory(ncid);
    if(name==='evidence')_loadNCLinkedEvidence(ncid);
  };
  function _fmtWhen(ts){
    if(!ts)return '';
    var d=new Date(String(ts).replace(' ','T')+(/[zZ]|[+-]\d\d:?\d\d$/.test(ts)?'':'Z'));
    if(isNaN(d.getTime()))return fmtDate(ts);
    return d.toLocaleString('en-GB',{day:'numeric',month:'short',year:'numeric',hour:'2-digit',minute:'2-digit'});
  }
  var NC_ACTIONS={
    raised:'Raised the finding',carried_forward:'Carried the finding forward',assigned:'Changed who it is assigned to',
    edited:'Edited',advanced:'Moved the stage on',reverted:'Moved the stage back',plan_approved:'Approved the plan',
    plan_rejected:'Returned the plan for rework',plan_submitted:'Submitted the plan',marked_done:'Said the work is done',
    owner_answered:'Answered',evidence_linked:'Linked evidence',evidence_unlinked:'Unlinked evidence',commented:'Commented'
  };
  async function _loadNCHistory(ncid){
    var el=document.getElementById('ncHistoryList');if(!el)return;
    var rows=await api('/grid/api/ncs/'+ncid+'/history')||[];
    if(!rows.length){el.innerHTML='<li class="grid-team-muted">Nothing recorded yet. Changes made from now on show here.</li>';return;}
    el.innerHTML=rows.map(function(r){
      var what=NC_ACTIONS[r.action]||r.action;
      var change=(r.from_value||r.to_value)?': '+(r.from_value||'nobody')+' → '+(r.to_value||'nobody'):'';
      if(r.action==='edited'&&r.detail)what='Edited '+r.detail;
      else if(r.detail&&r.action!=='raised')what+=' ('+r.detail+')';
      else if(r.action==='raised'&&r.detail)what+=' as '+r.detail;
      return '<li class="grid-hist-row"><span class="grid-hist-what">'+esc(what+change)+'</span>'+
        '<span class="grid-hist-when">'+esc(_fmtWhen(r.created_at))+'</span>'+
        '<span class="grid-hist-who">'+esc(r.actor_name||'A former user')+'</span></li>';
    }).join('');
  }
  async function _loadNCComments(ncid){
    var el=document.getElementById('ncCommentsList');if(!el)return;
    var rows=await api('/grid/api/ncs/'+ncid+'/comments')||[];
    if(!rows.length){el.innerHTML='<div class="grid-team-muted">No comments yet.</div>';return;}
    el.innerHTML=rows.map(function(c){
      var initials=(c.user_name||'?').split(' ').map(function(w){return w[0]||'';}).join('').substring(0,2).toUpperCase();
      return '<div class="comment-item"><div class="comment-avatar">'+esc(initials)+'</div><div class="comment-body">'+
        '<span class="comment-author">'+esc(c.user_name||'A former user')+'</span>'+
        '<span class="comment-time">'+esc(_fmtWhen(c.created_at))+'</span>'+
        '<div class="comment-text">'+esc(c.content)+'</div></div></div>';
    }).join('');
  }
  async function _loadNcMentionPeople(ncid){
    const select=document.getElementById('ncMentionPeople');if(!select)return;
    const people=await api('/grid/api/ncs/'+ncid+'/mention-candidates');
    if(!Array.isArray(people)){select.replaceChildren();return;}
    select.replaceChildren(...people.map(person=>{
      const option=document.createElement('option');option.value=String(person.id);
      option.textContent=person.full_name;return option;
    }));
  }
  window.addNCComment=async function(ncid){
    var box=document.getElementById('ncCommentText');
    var text=box?box.value.trim():'';
    if(!text){if(typeof showToast==='function')showToast('Write a comment first','error');return;}
    const mentionIds=Array.from(document.getElementById('ncMentionPeople')?.selectedOptions||[],o=>Number(o.value));
    var res=await api('/grid/api/ncs/'+ncid+'/comments','POST',{content:text,mention_ids:mentionIds});
    if(res&&res.id){
      box.value='';document.getElementById('ncMentionPeople').selectedIndex=-1;_loadNCComments(ncid);
      if(typeof showToast==='function')showToast(res.skipped_count?'Comment posted; '+res.skipped_count+' notice(s) withheld after access check':'Comment posted','success');
    }
    else if(typeof showToast==='function')showToast('Comment not posted. A locked audit takes no new comments.','error');
  };

  window.unlinkNCEvidence=async function(ncid,linkId){
    var res=await api('/grid/api/ncs/'+ncid+'/evidence/'+linkId,{method:'DELETE'});
    if(res&&res.ok){
      if(typeof showToast==='function')showToast('Evidence unlinked','success');
      _loadNCLinkedEvidence(ncid);
    }
  };

  window.showLinkEvidencePicker=async function(ncid){
    var avail=await api('/grid/api/ncs/'+ncid+'/evidence/available')||[];
    if(!avail.length){
      showModal(
        '<div class="modal-title">Link Evidence</div>'+
        '<button class="modal-close" data-grid-click="closeModal()">&times;</button>'+
        '<div data-s="s767a4b0">No unlinked evidence files found in this audit. Upload evidence to a control first.</div>'+
        '<div data-s="s6835010"><button class="btn btn-secondary" data-grid-click="closeModal()">Close</button></div>'
      );
      return;
    }
    var rows=avail.map(function(ev){
      var sizeStr=ev.file_size?(ev.file_size>1048576?(ev.file_size/1048576).toFixed(1)+' MB':(ev.file_size/1024).toFixed(0)+' KB'):'';
      return '<div data-s="sda08f97" data-sd="flex" '+
        'data-grid-click="linkEvidenceToNC('+ncid+','+ev.id+')" '+
        'class="grid-pick-row">'+
        '<div data-s="s59eddc6">'+
          '<div data-s="s3da0680">'+esc(ev.original_name)+'</div>'+
          '<div data-s="s1fd8c81">'+
            (ev.ctrl_ref?esc(ev.ctrl_ref)+' — '+esc(ev.control_name||'')+' · ':'')+
            esc(ev.status||'')+(sizeStr?' · '+sizeStr:'')+
          '</div>'+
        '</div>'+
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s0c4b33d"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>'+
      '</div>';
    }).join('');
    showModal(
      '<div class="modal-title">Link Evidence to NC</div>'+
      '<button class="modal-close" data-grid-click="closeModal()">&times;</button>'+
      '<div data-s="s3066b2e">Click a file to link it as proof of corrective action:</div>'+
      '<div data-s="s5560383">'+rows+'</div>'
    );
  };

  window.linkEvidenceToNC=async function(ncid,eid){
    var res=await api('/grid/api/ncs/'+ncid+'/evidence',{
      method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({evidence_file_id:eid})
    });
    if(res&&res.ok){
      closeModal();
      if(typeof showToast==='function')showToast('Evidence linked','success');
      _loadNCLinkedEvidence(ncid);
    }else{
      if(typeof showToast==='function')showToast('Failed to link evidence','error');
    }
  };

  window.saveNCField=async function(ncid,field,value){
    var ind=document.getElementById('ncSaveStatus');
    if(ind)ind.textContent='Saving...';
    var body={};body[field]=value;
    var res=await api('/grid/api/ncs/'+ncid,{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    if(ind)ind.textContent=res?'Saved':'Save failed';
    if(ind&&res)setTimeout(function(){if(ind.textContent==='Saved')ind.textContent='Changes auto-save on blur';},2000);
  };

  window.advanceCAPStatus=async function(ncid){
    var res=await api('/grid/api/ncs/'+ncid+'/advance',{method:'PUT'});
    if(res&&!res.error){
      if(typeof showToast==='function')showToast('CAP stage advanced to '+(res.cap_status||'next'),'success');
      openNCDetail(ncid);
    }else{
      if(typeof showToast==='function')showToast((res&&res.error)||'Cannot advance','error');
    }
  };

  window.revertCAPStatus=async function(ncid){
    var res=await api('/grid/api/ncs/'+ncid+'/revert',{method:'PUT'});
    if(res&&!res.error){
      if(typeof showToast==='function')showToast('CAP stage reverted to '+(res.cap_status||'previous'),'success');
      openNCDetail(ncid);
    }else{
      if(typeof showToast==='function')showToast((res&&res.error)||'Cannot revert','error');
    }
  };

  window.submitMgmtResponse=async function(ncid,decision){
    var txt=document.getElementById('ncMgmtResponseText');
    var dl=document.getElementById('ncMgmtDeadline');
    var body={status:decision};
    if(txt&&txt.value.trim())body.response=txt.value.trim();
    if(dl&&dl.value)body.response_deadline=dl.value;
    var res=await api('/grid/api/ncs/'+ncid+'/mgmt-response',{
      method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)
    });
    if(res&&res.ok){
      var label=decision==='Approved'?'CAP approved — advancing to Approved stage':'CAP rejected — returned to RCA for rework';
      if(typeof showToast==='function')showToast(label,'success');
      openNCDetail(ncid);
    }else{
      if(typeof showToast==='function')showToast('Failed to submit response','error');
    }
  };

  /* ═══════════════════════════════════════════════════════════════════════
     FRAMEWORKS VIEW
     ═══════════════════════════════════════════════════════════════════════ */
  async function loadFrameworks(){
    const grid=document.getElementById('frameworksGrid');
    grid.innerHTML=spinner();
    const fws=await api('/grid/api/frameworks')||[];
    if(!fws.length){grid.innerHTML='<div class="empty-state" data-s="s068a8dd"><div class="empty-state-title">No frameworks</div><div class="empty-state-text">Activate frameworks from the admin panel to see them here.</div></div>';return;}
    grid.innerHTML=fws.map(f=>
      '<div class="audit-card js-start-framework-audit" role="button" tabindex="0" data-framework-id="'+Number(f.id)+'" data-framework-name="'+esc(f.name)+'" data-sv="border-left:4px solid '+gridColor(f.color)+';cursor:pointer">'+
        '<div class="audit-card-name">'+esc(f.name)+'</div>'+
        '<div data-s="sd14d7bf">'+esc(f.type||'Standard')+'</div>'+
        '<div data-s="s6c8225d">'+esc(f.description||'')+'</div>'+
        '<div data-s="s56f4356"><span class="btn btn-primary" data-s="s2cbaf86">Start Audit</span></div>'+
      '</div>'
    ).join('');
  }

  window.startAuditForFramework=function(fwId,fwName){
    var today=new Date().toISOString().split('T')[0];
    var due=new Date(Date.now()+30*86400000).toISOString().split('T')[0];
    showModal(
      '<div class="modal-title">New '+esc(fwName)+' Audit</div>'+
      '<button class="modal-close" data-grid-click="closeModal()">&times;</button>'+
      '<form data-grid-submit="return createFrameworkAudit(event,'+fwId+')">'+
        '<div class="form-group"><label>Audit Name</label><input name="name" required value="'+esc(fwName)+' Audit" placeholder="Audit name"></div>'+
        '<div class="form-group"><label>Audit Type</label><select name="audit_type"><option>Internal</option><option>External</option><option>Surveillance</option></select></div>'+
        '<div class="form-group"><label>Start Date</label><input name="start_date" type="date" value="'+today+'"></div>'+
        '<div class="form-group"><label>Audit Date (Due)</label><input name="audit_date" type="date" value="'+due+'"></div>'+
        '<div data-s="s130cb5e" data-sd="flex">'+
          '<button type="button" class="btn btn-secondary" data-grid-click="closeModal()">Cancel</button>'+
          '<button type="submit" class="btn btn-primary">Create Audit</button></div>'+
      '</form>'
    );
  };

  window.createFrameworkAudit=async function(e,fwId){
    e.preventDefault();
    var f=e.target;
    var body={name:f.name.value,framework_id:fwId,audit_type:f.audit_type.value,
              start_date:f.start_date.value,audit_date:f.audit_date.value};
    try{
      var res=await api('/grid/api/audits','POST',body);
      closeModal();
      if(res&&res.id){
        if(typeof showToast==='function')showToast('Audit created with controls pre-loaded','success');
        gridRouter.navigate('/grid/audits/'+res.id);
      }else{
        gridRouter.navigate('/grid/audits');
      }
    }catch(err){
      if(typeof showToast==='function')showToast('Failed to create audit','error');
    }
    return false;
  };

  /* ═══════════════════════════════════════════════════════════════════════
     VENDORS VIEW — with cross-module intelligence
     ═══════════════════════════════════════════════════════════════════════ */
  var _gridVendorXm={};  // canonical_id → directory summary

  function _gridXmBadges(v){
    var cid=v.canonical_id;
    if(!cid) return '<span data-s="sb569cab">—</span>';
    var xm=_gridVendorXm[cid];
    if(!xm) return '<span data-s="sb569cab">…</span>';
    var mods=xm.modules||{};
    var flags=xm.flags||[];
    var parts=[];
    if(mods.sentinel){
      var dpa=mods.sentinel.dpa_status||'pending';
      var dpaCol=dpa==='signed'?'#16a34a':dpa==='expired'?'#dc2626':'#f97316';
      parts.push('<span title="Privacy: DPA '+dpa+'" data-sv="padding:1px 5px;border-radius:4px;background:rgba(99,102,241,.1);color:'+dpaCol+';font-size:10px;font-weight:700"><svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-lock></use></svg> DPA</span>');
    } else {
      parts.push('<span title="Not registered in Privacy" data-s="sf5eb6dd">No DPA</span>');
    }
    if(mods.bcm){
      var tier=mods.bcm.tier||3;
      var tierCol=tier===1?'#dc2626':tier===2?'#f97316':'#16a34a';
      parts.push('<span title="BCM Tier '+tier+'" data-sv="padding:1px 5px;border-radius:4px;background:rgba(34,197,94,.1);color:'+tierCol+';font-size:10px;font-weight:700">T'+tier+'</span>');
    }
    if(flags.length) parts.push('<span title="'+esc(flags[0].msg)+'" data-s="s94f5211"><svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-triangle-alert></use></svg></span>');
    return parts.join(' ');
  }

  async function loadVendors(){
    const el=document.getElementById('vendorsList');
    el.innerHTML=spinner();
    const vendors=await api('/grid/api/vendors')||[];

    // Fetch cross-module directory
    try{
      const dir=await api('/api/vendors/directory');
      (dir&&dir.items||[]).forEach(d=>{_gridVendorXm[d.id]=d;});
    }catch(e){}

    if(!vendors.length){
      el.innerHTML='<div data-s="s4b7d3af">No vendors tracked. Add vendors to start assessments.</div>';
      return;
    }

    // Gap banner: critical vendors with no DPA in Privacy
    const dpaGaps=vendors.filter(v=>{
      const xm=v.canonical_id&&_gridVendorXm[v.canonical_id];
      return xm&&xm.modules&&!xm.modules.sentinel&&(xm.bcm&&(xm.bcm.criticality==='critical'||xm.bcm.tier===1));
    });
    const banner=document.getElementById('gridVendorAlertBanner');
    if(banner){
      banner.innerHTML=dpaGaps.length
        ? '<div data-s="s2d7ab8d" data-sd="flex">'+
          '<span><svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-triangle-alert></use></svg></span><span>'+dpaGaps.length+' high-criticality vendor'+(dpaGaps.length>1?'s':'')+' have no Privacy DPA record — <a href="/sentinel/vendors" data-s="s40350d6">register in Privacy</a></span></div>'
        : '';
    }

    el.innerHTML='<table class="data-table"><thead><tr>'+
      '<th>Vendor</th><th>Contact</th><th>Risk Level</th><th>Status</th><th>Last Score</th><th>Privacy &amp; BCM</th><th>Actions</th>'+
      '</tr></thead><tbody>'+
      vendors.map(v=>{
        const ass=v.latest_assessment;
        const scoreHtml=ass
          ? '<span data-sv="font-weight:700;color:'+(ass.score>=70?'#16a34a':ass.score>=50?'#d97706':'#dc2626')+'">'+(ass.score||'—')+'%</span><div data-s="sb569cab">'+fmtDate(ass.assessment_date)+'</div>'
          : '<span data-s="s6d034cc">Not assessed</span>';
        return '<tr>'+
          '<td><strong>'+esc(v.name)+'</strong>'+(v.frameworks?'<div data-s="sb569cab">'+esc(v.frameworks)+'</div>':'')+'</td>'+
          '<td>'+esc(v.contact_name||'—')+'<br><span data-s="sb569cab">'+esc(v.contact_email||'')+'</span></td>'+
          '<td>'+riskBadge(v.risk_level)+'</td>'+
          '<td>'+statusBadge(v.status)+'</td>'+
          '<td>'+scoreHtml+'</td>'+
          '<td>'+_gridXmBadges(v)+'</td>'+
          '<td data-s="s86abdab">'+
            '<button class="btn btn-sm js-assess-vendor" data-vendor-id="'+Number(v.id)+'" data-vendor-name="'+esc(v.name)+'" data-s="sc6b76b8">Assess</button>'+
            '<button class="btn btn-sm btn-secondary" data-grid-click="gridEditVendor('+v.id+')">Edit</button>'+
          '</td>'+
        '</tr>';
      }).join('')+'</tbody></table>';
  }

  var _gridVendorCache=[];
  window.gridEditVendor=async function(vid){
    try{
      const v=await api('/grid/api/vendors/'+vid);
      if(!v) return;
      _gridVendorCache[vid]=v;
      showModal(
        '<div class="modal-title">Edit Vendor</div>'+
        '<button class="modal-close" data-grid-click="closeModal()">&times;</button>'+
        '<form data-grid-submit="return gridUpdateVendor(event,'+vid+')">'+
          '<div class="form-group"><label>Vendor Name</label><input name="name" value="'+esc(v.name||'')+'" required></div>'+
          '<div class="form-group"><label>Contact Name</label><input name="contact_name" value="'+esc(v.contact_name||'')+'"></div>'+
          '<div class="form-group"><label>Contact Email</label><input name="contact_email" type="email" value="'+esc(v.contact_email||'')+'"></div>'+
          '<div class="form-group"><label>Services</label><input name="services" value="'+esc(v.services||'')+'"></div>'+
          '<div class="form-group"><label>Frameworks</label><input name="frameworks" value="'+esc(v.frameworks||'')+'" placeholder="ISO 27001, SOC 2…"></div>'+
          '<div class="form-group"><label>Contract Expiry</label><input name="contract_expiry" type="date" value="'+esc(v.contract_expiry||'')+'"></div>'+
          '<div class="form-group"><label>Risk Level</label><select name="risk_level"><option'+(v.risk_level==='low'?' selected':'')+'>low</option><option'+(v.risk_level==='medium'?' selected':'')+'>medium</option><option'+(v.risk_level==='high'?' selected':'')+'>high</option><option'+(v.risk_level==='critical'?' selected':'')+'>critical</option></select></div>'+
          gridXmPanel(v)+
          '<div data-s="s130cb5e" data-sd="flex">'+
            '<button type="button" class="btn btn-secondary" data-grid-click="closeModal()">Cancel</button>'+
            '<button type="submit" class="btn btn-primary">Save</button></div>'+
        '</form>'
      );
    }catch(e){if(typeof showToast==='function') showToast('Failed to load vendor','error');}
  };

  function gridXmPanel(v){
    var cid=v.canonical_id;
    if(!cid) return '';
    var xm=_gridVendorXm[cid]||{};
    var mods=xm.modules||{};
    var flags=xm.flags||[];
    var html='<div data-s="s60eba9e">'+
      '<div data-s="s35171ef">Cross-Module Coverage</div>'+
      '<div data-s="s79a8073" data-sd="grid">';
    // Privacy
    html+='<div data-s="sfb28afb"><div data-s="s3236e46"><svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-lock></use></svg> PRIVACY</div>';
    if(mods.sentinel){
      var dpa=mods.sentinel.dpa_status||'pending';
      var dpaCol=dpa==='signed'?'#16a34a':dpa==='expired'?'#dc2626':'#d97706';
      html+='<div data-sv="font-size:11px;font-weight:700;color:'+dpaCol+'">DPA: '+esc(dpa)+'</div>'+
        '<a href="/sentinel/vendors" data-s="s39b7432">→ View in Privacy</a>';
    } else {
      html+='<div data-s="s1fd8c81">Not in Privacy</div>'+
        '<a href="/sentinel/vendors" data-s="s73c0e01">+ Register →</a>';
    }
    html+='</div>';
    // Resilience
    html+='<div data-s="s83084c1"><div data-s="s3236e46"><svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-shield></use></svg> RESILIENCE</div>';
    if(mods.bcm){
      var tierCol=mods.bcm.tier===1?'#dc2626':mods.bcm.tier===2?'#f97316':'#16a34a';
      html+='<div data-sv="font-size:11px;font-weight:700;color:'+tierCol+'">Tier '+esc(String(mods.bcm.tier||3))+'</div>'+
        '<a href="/bcm/vendors" data-s="s39b7432">→ View in Resilience</a>';
    } else {
      html+='<div data-s="s1fd8c81">Not in Resilience</div>'+
        '<a href="/bcm/vendors" data-s="s73c0e01">+ Register →</a>';
    }
    html+='</div></div>';
    if(flags.length){
      html+='<div data-s="s8595a85">'+
        flags.slice(0,2).map(f=>'<div data-s="scaf68b8"><svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-triangle-alert></use></svg> '+esc(f.msg)+'</div>').join('')+'</div>';
    }
    html+='</div>';
    return html;
  }

  window.gridUpdateVendor=async function(e,vid){
    e.preventDefault();
    const f=e.target;
    const body={name:f.name.value,contact_name:f.contact_name.value,contact_email:f.contact_email.value,
      services:f.services.value,frameworks:f.frameworks.value,contract_expiry:f.contract_expiry.value,risk_level:f.risk_level.value};
    const res=await api('/grid/api/vendors/'+vid,{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    if(res&&(res.ok||res.id)){closeModal();if(typeof showToast==='function')showToast('Vendor updated','success');loadVendors();}
    return false;
  };

  window.gridOpenAssessModal=function(vid,name){
    showModal(
      '<div class="modal-title">Assess: '+esc(name)+'</div>'+
      '<button class="modal-close" data-grid-click="closeModal()">&times;</button>'+
      '<form data-grid-submit="return gridSubmitAssess(event,'+vid+')">'+
        '<div class="form-group"><label>Compliance Score (0–100)</label><input name="score" type="number" min="0" max="100" required placeholder="75"></div>'+
        '<div class="form-group"><label>Findings</label><textarea name="findings" rows="3" placeholder="Key observations and gaps…"></textarea></div>'+
        '<div class="form-group"><label>Actions Required</label><textarea name="action_required" rows="2" placeholder="Corrective actions…"></textarea></div>'+
        '<div data-s="s130cb5e" data-sd="flex">'+
          '<button type="button" class="btn btn-secondary" data-grid-click="closeModal()">Cancel</button>'+
          '<button type="submit" class="btn btn-primary">Save Assessment</button></div>'+
      '</form>'
    );
  };
  window.gridSubmitAssess=async function(e,vid){
    e.preventDefault();
    const f=e.target;
    const res=await api('/grid/api/vendors/'+vid+'/assessments',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({score:parseInt(f.score.value),findings:f.findings.value,action_required:f.action_required.value})});
    if(res&&res.id){closeModal();if(typeof showToast==='function')showToast('Assessment saved','success');loadVendors();}
    return false;
  };

  window.openNewVendorModal=function(){
    showModal(
      '<div class="modal-title">Add Vendor to Audit Register</div>'+
      '<button class="modal-close" data-grid-click="closeModal()">&times;</button>'+
      '<form data-grid-submit="return createVendor(event)">'+
        '<div class="form-group"><label>Vendor Name</label><input name="name" required placeholder="Company name"></div>'+
        '<div class="form-group"><label>Services</label><input name="services" placeholder="What do they provide?"></div>'+
        '<div class="form-group"><label>Contact Name</label><input name="contact_name" placeholder="Primary contact"></div>'+
        '<div class="form-group"><label>Contact Email</label><input name="contact_email" type="email" placeholder="email@company.com"></div>'+
        '<div class="form-group"><label>Compliance Frameworks</label><input name="frameworks" placeholder="ISO 27001, SOC 2, PCI DSS…"></div>'+
        '<div class="form-group"><label>Contract Expiry</label><input name="contract_expiry" type="date"></div>'+
        '<div class="form-group"><label>Risk Level</label><select name="risk_level"><option value="low">Low</option><option value="medium" selected>Medium</option><option value="high">High</option><option value="critical">Critical</option></select></div>'+
        '<div data-s="s130cb5e" data-sd="flex">'+
          '<button type="button" class="btn btn-secondary" data-grid-click="closeModal()">Cancel</button>'+
          '<button type="submit" class="btn btn-primary">Add Vendor</button></div>'+
      '</form>'
    );
  };

  window.createVendor=async function(e){
    e.preventDefault();
    const f=e.target;
    const res=await api('/grid/api/vendors',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({name:f.name.value,services:f.services.value,contact_name:f.contact_name.value,
        contact_email:f.contact_email.value,frameworks:f.frameworks.value,
        contract_expiry:f.contract_expiry.value,risk_level:f.risk_level.value})});
    if(res&&res.id){closeModal();if(typeof showToast==='function')showToast('Vendor added','success');loadVendors();}
    return false;
  };

  /* ═══════════════════════════════════════════════════════════════════════
     REPORTS VIEW
     ═══════════════════════════════════════════════════════════════════════ */
  async function loadReports(){
    const grid=document.getElementById('reportsGrid');
    grid.innerHTML='<div data-s="se3e8e97">Loading audits...</div>';
    const audits=await api('/grid/api/reports/list')||[];
    if(!audits.length){
      grid.innerHTML='<div class="empty-state" data-s="s068a8dd"><div class="empty-state-title">No audits to report on</div><div class="empty-state-desc">Create an audit first, then return here to generate reports.</div></div>';
      return;
    }
    grid.innerHTML=audits.map(a=>{
      const pct=a.completionPct||0;
      const barCol=pct>=80?'var(--success,#16a34a)':pct>=40?'var(--warning,#d97706)':'var(--danger,#dc2626)';
      const overdue=a.overdueControls||0;
      return '<div class="audit-card" data-s="s769fed3">'+
        '<div data-s="s140efd4" data-sd="flex">'+
          '<div data-s="s59eddc6">'+
            '<div class="audit-card-name" data-s="sc81ce4b">'+esc(a.name)+'</div>'+
            '<div data-s="s7fc448e">'+esc(fwLabel(a))+(a.audit_type?' &middot; '+esc(a.audit_type):'')+'</div>'+
          '</div>'+
          '<div data-sv="font-size:24px;font-weight:800;color:'+barCol+';margin-left:12px">'+pct+'%</div>'+
        '</div>'+
        '<div data-s="sbeafec5">'+
          '<div data-sv="width:'+pct+'%;height:100%;background:'+barCol+';border-radius:6px;transition:width .5s"></div>'+
        '</div>'+
        '<div data-s="sa4afd76" data-sd="flex">'+
          '<span>'+a.completeControls+'/'+a.totalControls+' controls</span>'+
          (overdue>0?'<span data-s="s471a0fd">'+overdue+' overdue</span>':'')+
          (a.audit_date?'<span>'+esc(a.audit_date)+'</span>':'')+
        '</div>'+
        '<div data-s="sf3d7ce7" data-sd="flex">'+
          '<button data-grid-click="downloadReport('+a.id+',\'pdf\',this)" class="btn btn-sm" data-s="s7cde430" data-sd="flex">'+
            '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="12" y1="18" x2="12" y2="12"/><polyline points="9 15 12 18 15 15"/></svg>'+
            'PDF Report'+
          '</button>'+
          '<button data-grid-click="downloadReport('+a.id+',\'docx\',this)" class="btn btn-sm" data-s="s141ab8a" data-sd="flex">'+
            '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="12" y1="18" x2="12" y2="12"/><polyline points="9 15 12 18 15 15"/></svg>'+
            'Word Report'+
          '</button>'+
        '</div>'+
        '<div data-s="sdc7651e" data-sd="flex">'+
          '<button data-grid-click="downloadReport('+a.id+',\'pdf\',this,\'board\')" class="btn btn-sm btn-secondary" title="Short, decision oriented summary for the board" data-s="sa5cdbc6">Board summary (PDF)</button>'+
          '<button data-grid-click="downloadReport('+a.id+',\'docx\',this,\'board\')" class="btn btn-sm btn-secondary" title="Short, decision oriented summary for the board" data-s="sa5cdbc6">Board summary (Word)</button>'+
        '</div>'+
        '<div id="reportTrace'+a.id+'" data-s="sd2c171b" data-sd="none"></div>'+
      '</div>';
    }).join('');
  }

  window.downloadReport=async function(auditId,format,btn,tier){
    const board=tier==='board';
    const origHTML=btn.innerHTML;
    btn.disabled=true;
    btn.innerHTML='<span data-s="s2ce310b" data-sd="inline-flex"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s9cb0f7a"><circle cx="12" cy="12" r="10" stroke-dasharray="60" stroke-dashoffset="20"/></svg>Generating...</span>';
    const traceMount=document.getElementById('reportTrace'+auditId);
    let trace=null;
    if(traceMount){
      traceMount.style.display='block';
      trace=window.ThinkingTrace.open(traceMount,{
        variant:'steps',
        activeLabel:board?'Generating the board summary':'Generating '+format.toUpperCase()+' report',
        rows:[
          {primary:'Reviewing audit findings and controls'},
          {primary:'Writing the report narrative'},
          {primary:'Formatting the document'}
        ]
      });
    }
    try{
      const {blob,filename}=await ApiClient.request('/grid/api/reports/'+format+'/'+auditId+(board?'?tier=board':''), {
        expect: 'blob', actionId: 'grid.report.download',
      });
      const fileName=filename||'report.'+format;
      const url=URL.createObjectURL(blob);
      const a=document.createElement('a');
      a.href=url;a.download=fileName;document.body.appendChild(a);a.click();
      document.body.removeChild(a);URL.revokeObjectURL(url);
      if(typeof showToast==='function')showToast((board?'Board summary ':'')+format.toUpperCase()+' report downloaded','success');
      loadSavedReports(); // Refresh history since report was auto-saved
    }catch(e){
      if(typeof showToast==='function')showToast(e.detail||'Report generation failed','error');
    }finally{
      btn.disabled=false;btn.innerHTML=origHTML;
      if(trace){trace.destroy();}
      if(traceMount)traceMount.style.display='none';
    }
  };

  /* ─── Saved report history table ─────────────────────────────────────── */
  async function loadSavedReports(){
    var tbody=document.getElementById('savedReportsTbody');
    if(!tbody)return;
    var reports=await api('/grid/api/reports/saved')||[];
    if(!reports.length){
      tbody.innerHTML='<tr><td colspan="7" data-s="sa1e3045">No saved reports yet. Generate a PDF or Word report above and it is saved here automatically.</td></tr>';
      return;
    }
    tbody.innerHTML=reports.map(function(r){
      var sizeStr=r.file_size?(r.file_size>1048576?(r.file_size/1048576).toFixed(1)+' MB':(r.file_size/1024).toFixed(0)+' KB'):'n/a';
      var typeBadge=r.report_type==='pdf'
        ?'<span data-s="s5ad403d">PDF</span>'
        :'<span data-s="sd686117">DOCX</span>';
      return '<tr>'+
        '<td data-s="seed0f8f">'+esc(r.title)+'</td>'+
        '<td>'+esc(r.audit_name||'')+'</td>'+
        '<td>'+typeBadge+'</td>'+
        '<td data-s="sbca09b1">'+sizeStr+'</td>'+
        '<td>'+esc(r.generated_by_name||'')+'</td>'+
        '<td>'+fmtDate(r.generated_at)+'</td>'+
        '<td>'+
          '<div data-s="sd767683" data-sd="flex">'+
            '<a href="/grid/api/reports/saved/'+r.id+'/download" class="btn btn-secondary" data-s="sd04c880" title="Download">'+
              '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s8bd3941"><path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>'+
            '</a>'+
            '<button class="btn btn-secondary" data-s="sd5d43ac" data-grid-click="deleteSavedReport('+r.id+')" title="Delete">'+
              '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s8bd3941"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 01-2 2H7a2 2 0 01-2-2V6m3 0V4a2 2 0 012-2h4a2 2 0 012 2v2"/></svg>'+
            '</button>'+
          '</div>'+
        '</td>'+
      '</tr>';
    }).join('');
  }

  window.deleteSavedReport=async function(rid){
    if(!confirm('Delete this saved report? The file will be permanently removed.'))return;
    var res=await api('/grid/api/reports/saved/'+rid,{method:'DELETE'});
    if(res&&res.ok){
      if(typeof showToast==='function')showToast('Report deleted','success');
      loadSavedReports();
    }
  };

  /* ─── Audit lineage ribbon ──────────────────────────────────────────── */
  async function loadAuditLineage(auditId){
    var el=document.getElementById('auditLineageRibbon');
    if(!el)return;
    var data=await api('/grid/api/audits/'+auditId+'/lineage');
    if(!data)return;
    var ancestors=data.ancestors||[];
    var current=data.current;
    var children=data.children||[];
    if(!ancestors.length&&!children.length){el.innerHTML='';return;}
    var html='<div data-s="s452ed8f" data-sd="flex">';
    html+='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="scb31df3"><circle cx="18" cy="18" r="3"/><circle cx="6" cy="6" r="3"/><path d="M13 6h3a2 2 0 012 2v7"/><path d="M11 18H8a2 2 0 01-2-2V9"/></svg>';
    html+='<span data-s="s5f8230d">Audit Chain:</span> ';
    ancestors.forEach(function(a){
      html+='<a href="/grid/audits/'+Number(a.id)+'" data-grid-click="event.preventDefault();gridRouter.navigate(\'/grid/audits/'+Number(a.id)+'\')" data-s="sae3c165">'+esc(a.name)+'</a>';
      html+='<span data-s="s57f9e31"> → </span>';
    });
    if(current){
      html+='<span data-s="sbed9cea">'+esc(current.name)+'</span>';
    }
    children.forEach(function(c){
      html+='<span data-s="s57f9e31"> → </span>';
      html+='<a href="/grid/audits/'+Number(c.id)+'" data-grid-click="event.preventDefault();gridRouter.navigate(\'/grid/audits/'+Number(c.id)+'\')" data-s="sae3c165">'+esc(c.name)+'</a>';
    });
    html+='</div>';
    el.innerHTML=html;
  }

  /* ─── Create follow-up audit modal ──────────────────────────────────── */
  window.showCreateFollowupModal=function(parentId){
    showModal(
      '<div class="modal-title">Create Follow-up Audit</div>'+
      '<button class="modal-close" data-grid-click="closeModal()">&times;</button>'+
      '<div data-s="se83b2ea">Creates a new audit linked to this one. Open NCs will be carried forward automatically.</div>'+
      '<div data-s="sed7b3d8" data-sd="grid">'+
        '<div><label data-s="sbf00562" data-sd="block">Follow-up Name</label>'+
          '<input type="text" id="followupName" placeholder="e.g. ISO 27001 — 2026 Follow-up" data-s="s0466783"></div>'+
        '<div><label data-s="sbf00562" data-sd="block">Start Date</label>'+
          '<input type="date" id="followupStartDate" data-s="s0466783"></div>'+
        '<div><label data-s="sbf00562" data-sd="block">Audit Date (target)</label>'+
          '<input type="date" id="followupAuditDate" data-s="s0466783"></div>'+
        '<div data-s="s250fc4e" data-sd="flex">'+
          '<input type="checkbox" id="followupCarryNCs" checked>'+
          '<label for="followupCarryNCs" data-s="s6cb285c">Carry forward open NCs from parent audit</label>'+
        '</div>'+
      '</div>'+
      '<div data-s="s7e0926d" data-sd="flex">'+
        '<button class="btn btn-secondary" data-grid-click="closeModal()">Cancel</button>'+
        '<button class="btn btn-primary" data-grid-click="createFollowupAudit('+parentId+')">Create Follow-up</button>'+
      '</div>'
    );
  };

  window.createFollowupAudit=async function(parentId){
    var name=document.getElementById('followupName').value.trim();
    var startDate=document.getElementById('followupStartDate').value;
    var auditDate=document.getElementById('followupAuditDate').value;
    var carry=document.getElementById('followupCarryNCs').checked;
    var body={carry_forward_ncs:carry};
    if(name)body.name=name;
    if(startDate)body.start_date=startDate;
    if(auditDate)body.audit_date=auditDate;
    var res=await api('/grid/api/audits/'+parentId+'/followup',{
      method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify(body)
    });
    if(res&&res.id){
      closeModal();
      var msg='Follow-up audit created';
      if(res.carried_forward_ncs)msg+=' with '+res.carried_forward_ncs+' NCs carried forward';
      if(typeof showToast==='function')showToast(msg,'success');
      gridRouter.navigate('/grid/audits/'+res.id);
    }else{
      if(typeof showToast==='function')showToast('Failed to create follow-up audit','error');
    }
  };

  /* ─── Cross-cycle NC comparison view ────────────────────────────────── */
  window.showCrossCycleView=async function(auditId){
    var data=await api('/grid/api/audits/'+auditId+'/cross-cycle');
    if(!data){
      if(typeof showToast==='function')showToast('Failed to load comparison data','error');
      return;
    }
    var carried=data.carried_forward||[];
    var newNcs=data.new_in_cycle||[];
    var resolved=data.resolved_in_parent||[];

    var html='<div class="modal-title">Cross-Cycle NC Comparison</div>'+
      '<button class="modal-close" data-grid-click="closeModal()">&times;</button>';

    if(!data.parent_audit_id){
      html+='<div data-s="s767a4b0">This audit has no parent — all NCs are from this cycle.</div>';
    }

    /* ── Summary stats ── */
    html+='<div data-s="s182e806" data-sd="flex">'+
      '<div data-s="s4893a8e">'+
        '<div data-s="s19bfdfb">'+carried.length+'</div>'+
        '<div data-s="s1fd8c81">Carried Forward</div>'+
      '</div>'+
      '<div data-s="s4893a8e">'+
        '<div data-s="se2df4e5">'+newNcs.length+'</div>'+
        '<div data-s="s1fd8c81">New This Cycle</div>'+
      '</div>'+
      '<div data-s="s4893a8e">'+
        '<div data-s="sce192e1">'+resolved.length+'</div>'+
        '<div data-s="s1fd8c81">Resolved in Parent</div>'+
      '</div>'+
    '</div>';

    /* ── Carried forward table ── */
    if(carried.length){
      html+='<div data-s="s2b583d7"><div data-s="s1a24f37">Carried Forward NCs</div>';
      html+='<div data-s="s269287e">';
      carried.forEach(function(nc){
        var isClosed=nc.cap_status==='Closed';
        var capBg=isClosed?'rgba(22,163,106,0.13)':'rgba(217,119,6,0.13)';
        var capFg=isClosed?'#16a34a':'#d97706';
        html+='<div data-s="sbb234a2" data-sd="flex">'+
          '<span data-s="s518f82c">'+esc(nc.title)+'</span>'+
          '<span data-sv="font-size:10px;font-weight:700;padding:2px 8px;border-radius:4px;background:'+capBg+';color:'+capFg+'">'+esc(nc.cap_status||'Open')+'</span>'+
          (nc.source_cap_status?'<span data-s="sb569cab" title="Parent status">was '+esc(nc.source_cap_status)+'</span>':'')+
          '<span data-s="s57f9e31">'+esc(nc.ctrl_ref||'')+'</span>'+
        '</div>';
      });
      html+='</div></div>';
    }

    /* ── New in cycle ── */
    if(newNcs.length){
      html+='<div data-s="s2b583d7"><div data-s="s1a24f37">New NCs This Cycle</div>';
      html+='<div data-s="s269287e">';
      newNcs.forEach(function(nc){
        html+='<div data-s="sbb234a2" data-sd="flex">'+
          '<span data-s="s518f82c">'+esc(nc.title)+'</span>'+
          _capBadge(nc.cap_status)+
          '<span data-s="s57f9e31">'+esc(nc.ctrl_ref||'')+'</span>'+
        '</div>';
      });
      html+='</div></div>';
    }

    /* ── Resolved in parent ── */
    if(resolved.length){
      html+='<div><div data-s="s1a24f37">Resolved in Parent Audit</div>';
      html+='<div data-s="s269287e">';
      resolved.forEach(function(nc){
        html+='<div data-s="sbb234a2" data-sd="flex">'+
          '<span data-s="s518f82c">'+esc(nc.title)+'</span>'+
          '<span data-s="saa38626">Closed</span>'+
          (nc.closed_at?'<span data-s="s1fd8c81">'+fmtDate(nc.closed_at)+'</span>':'')+
        '</div>';
      });
      html+='</div></div>';
    }

    showModal(html,'lg');
  };

  /* ═══════════════════════════════════════════════════════════════════════
     AI CHAT
     ═══════════════════════════════════════════════════════════════════════ */
  window.sendGridChat=async function(){
    const input=document.getElementById('chatInput');
    const msg=input.value.trim();
    if(!msg)return;
    input.value='';
    const container=document.getElementById('chatMessages');
    // Clear welcome message on first send
    if(container.querySelector('.empty-state,div[style*="text-align:center"]'))container.innerHTML='';
    // insertAdjacentHTML, not innerHTML+=, for every append from here on:
    // the trace mounted below attaches live listeners/timers to real DOM
    // nodes, and innerHTML+= would reserialize and reparse the whole
    // container on each later append, silently detaching them.
    container.insertAdjacentHTML('beforeend','<div data-s="seafa6bd" data-sd="flex"><div data-s="sa6157aa">'+esc(msg)+'</div></div>');
    container.scrollTop=container.scrollHeight;

    const traceId='chatTrace-'+Date.now();
    container.insertAdjacentHTML('beforeend','<div id="'+traceId+'" data-s="sda12f28"></div>');
    container.scrollTop=container.scrollHeight;
    const trace=window.ThinkingTrace.open(document.getElementById(traceId),{
      variant:'steps',
      activeLabel:'Thinking',
      rows:[
        {primary:'Reviewing the audit programme'},
        {primary:'Checking relevant controls and findings'},
        {primary:'Writing the answer'}
      ]
    });

    const res=await api('/grid/api/ai/chat',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({message:msg})});
    trace.settle();

    const answer=res&&res.answer?res.answer:'Sorry, I need an AI API key configured to respond. Please set up your AI provider in config.';
    container.insertAdjacentHTML('beforeend','<div data-s="sda12f28" data-sd="flex"><div data-s="sfa012d0">'+esc(answer)+'</div></div>');
    container.scrollTop=container.scrollHeight;
  };

  /* ═══════════════════════════════════════════════════════════════════════
     CONTROL DETAIL PANEL
     ═══════════════════════════════════════════════════════════════════════ */
  let _ctrlPanelAuditId=null;
  async function _getUsers(auditId){
    if(!GRID_CAN_PICK_PEOPLE||!auditId)return [];
    return await api('/grid/api/users?audit_id='+encodeURIComponent(auditId))||[];
  }

  window.openControlDetail=async function(cid,auditId){
    _ctrlPanelAuditId=auditId;
    // Remove any existing panel
    closeControlDetail();

    const ctrl=await api('/grid/api/controls/'+cid);
    if(!ctrl){if(typeof showToast==='function')showToast('Control not found','error');return;}
    if(window.ThemisSelectRecord)window.ThemisSelectRecord('/grid/controls?open=control:'+cid);
    const users=await _getUsers(ctrl.audit_id);

    const overlay=document.createElement('div');
    overlay.className='ctrl-detail-overlay';
    overlay.id='ctrlDetailOverlay';
    overlay.onclick=function(e){if(e.target===overlay)closeControlDetail();};

    const panel=document.createElement('div');
    panel.className='ctrl-detail-panel';
    panel.id='ctrlDetailPanel';

    const statusOpts=['Not Started','In Progress','Complete','N/A'];
    const riskOpts=['Critical','High','Medium','Low'];

    panel.innerHTML=
      '<div class="ctrl-panel-header">'+
        '<div class="ctrl-panel-title">'+esc(ctrl.control_id||ctrl.name?.substring(0,12)||'Control')+' — '+esc(ctrl.name)+'</div>'+
        '<button class="ctrl-panel-close" data-grid-click="closeControlDetail()" title="Close">'+
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="sd6af8c3"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>'+
        '</button>'+
      '</div>'+
      '<div class="ctrl-panel-body">'+

        /* Description */
        (ctrl.description?'<div class="ctrl-section"><div class="ctrl-section-title">'+
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><path d="M14 2H6a2 2 0 00-2 2v16a2 2 0 002 2h12a2 2 0 002-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/></svg>'+
          'Description</div>'+
          '<div data-s="sec2c015">'+esc(ctrl.description)+'</div>'+
        '</div>':'')+

        /* Status / Risk / Assignee / Due Date */
        '<div class="ctrl-section"><div class="ctrl-section-title">'+
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 00.33 1.82l.06.06a2 2 0 010 2.83 2 2 0 01-2.83 0l-.06-.06a1.65 1.65 0 00-1.82-.33 1.65 1.65 0 00-1 1.51V21a2 2 0 01-4 0v-.09A1.65 1.65 0 009 19.4a1.65 1.65 0 00-1.82.33l-.06.06a2 2 0 01-2.83-2.83l.06-.06A1.65 1.65 0 004.68 15a1.65 1.65 0 00-1.51-1H3a2 2 0 010-4h.09A1.65 1.65 0 004.6 9a1.65 1.65 0 00-.33-1.82l-.06-.06a2 2 0 012.83-2.83l.06.06A1.65 1.65 0 009 4.68a1.65 1.65 0 001-1.51V3a2 2 0 014 0v.09a1.65 1.65 0 001 1.51 1.65 1.65 0 001.82-.33l.06-.06a2 2 0 012.83 2.83l-.06.06A1.65 1.65 0 0019.4 9a1.65 1.65 0 001.51 1H21a2 2 0 010 4h-.09a1.65 1.65 0 00-1.51 1z"/></svg>'+
          'Properties</div>'+
          '<div class="ctrl-meta-grid">'+
            '<div class="ctrl-meta-item"><label>Status</label>'+
              '<select id="cdStatus" data-grid-change="updateControlField('+cid+',\'status\',this.value)">'+
              statusOpts.map(function(s){return '<option value="'+s+'"'+(ctrl.status===s?' selected':'')+'>'+s+'</option>';}).join('')+
              '</select></div>'+
            '<div class="ctrl-meta-item"><label>Risk Level</label>'+
              '<select id="cdRisk" data-grid-change="updateControlField('+cid+',\'risk_level\',this.value)">'+
              riskOpts.map(function(r){return '<option value="'+r+'"'+(ctrl.risk_level===r?' selected':'')+'>'+r+'</option>';}).join('')+
              '</select></div>'+
            '<div class="ctrl-meta-item"><label>Assignee</label>'+
              '<select id="cdAssignee" data-grid-change="updateControlField('+cid+',\'assignee_id\',this.value?parseInt(this.value):null)">'+
              '<option value="">Unassigned</option>'+
              users.map(function(u){return '<option value="'+u.id+'"'+(ctrl.assignee_id===u.id?' selected':'')+'>'+esc(u.full_name||u.username)+'</option>';}).join('')+
              '</select></div>'+
            '<div class="ctrl-meta-item"><label>Due Date</label>'+
              '<input type="date" id="cdDue" value="'+esc(ctrl.due_date||'')+'" data-grid-change="updateControlField('+cid+',\'due_date\',this.value)">'+
            '</div>'+
          '</div>'+
        '</div>'+

        /* Evidence Checklist Items */
        '<div class="ctrl-section"><div class="ctrl-section-title" data-s="sa562f4f">'+
          '<span data-s="s2ce310b" data-sd="flex">'+
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><path d="M9 11l3 3L22 4"/><path d="M21 12v7a2 2 0 01-2 2H5a2 2 0 01-2-2V5a2 2 0 012-2h11"/></svg>'+
            'Evidence Checklist'+
          '</span>'+
          '<button class="btn btn-secondary" data-s="sc8e560d" data-grid-click="addChecklistItem('+cid+')">+ Item</button>'+
        '</div>'+
        '<div id="cdChecklistItems" data-s="sda12f28"></div>'+
        '</div>'+

        /* Evidence Files */
        '<div class="ctrl-section"><div class="ctrl-section-title" data-s="sa562f4f">'+
          '<span data-s="s2ce310b" data-sd="flex">'+
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><path d="M21.44 11.05l-9.19 9.19a6 6 0 01-8.49-8.49l9.19-9.19a4 4 0 015.66 5.66l-9.2 9.19a2 2 0 01-2.83-2.83l8.49-8.48"/></svg>'+
            'Evidence Files (<span id="cdEvCount">'+((ctrl.evidence_files||[]).length)+'</span>)'+
          '</span>'+
          ((ctrl.evidence_files||[]).length?
            '<button class="btn btn-secondary" data-s="sc8e560d" data-grid-click="downloadAllEvidence('+cid+')">'+
              '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s96e3c53"><path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>'+
              'Download All</button>':'')+
        '</div>'+
        '<div id="cdEvidenceList"></div>'+
        '<div class="ev-upload-zone" id="cdUploadZone" data-grid-click="document.getElementById(\'cdFileInput\').click()">'+
          '<svg viewBox="0 0 24 24" fill="none" stroke="var(--muted)" stroke-width="2" data-s="se0b397b"><path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg>'+
          '<div data-s="s3da0680">Click to upload evidence</div>'+
          '<div data-s="s3823a5b">or drag and drop files here (max 50 MB)</div>'+
        '</div>'+
        '<div data-s="se4809ef" data-sd="flex">'+
          '<button class="btn btn-secondary" data-s="sac264f0" data-sd="flex" data-grid-click="showAriaPolicyPicker('+cid+','+auditId+')">'+
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><path d="M14 2H6a2 2 0 00-2 2v16a2 2 0 002 2h12a2 2 0 002-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="9" y1="15" x2="15" y2="15"/></svg>'+
            'Attach ARIA Policy</button>'+
          '<button class="btn btn-secondary" data-s="s585188f" data-sd="flex" data-grid-click="showRequestPolicyModal('+cid+','+auditId+')">'+
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>'+
            'Request Policy</button>'+
          '<button class="btn btn-secondary" data-s="sac70d54" data-sd="flex" data-grid-click="showVaultBrowser('+cid+')">'+
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><path d="M22 19a2 2 0 01-2 2H4a2 2 0 01-2-2V5a2 2 0 012-2h5l2 3h9a2 2 0 012 2z"/></svg>'+
            'Browse Vault</button>'+
        '</div>'+
        '<div data-s="s5cc35bd" data-sd="flex">'+
          '<label data-s="se0718b8">MAP TO ITEM</label>'+
          '<select id="cdUploadItemId" data-s="s9ab71a8">'+
            '<option value="">— None (control-level) —</option>'+
            (ctrl.evidence_items||[]).map(function(ei){return '<option value="'+ei.id+'">'+esc(ei.name)+'</option>';}).join('')+
          '</select>'+
          '<label data-s="se0718b8">EXPIRY</label>'+
          '<input type="date" id="cdEvidenceExpiry" data-s="s3379d85">'+
        '</div>'+
        '<input type="file" id="cdFileInput" data-sd="none" multiple data-grid-change="uploadEvidence('+cid+',this.files)">'+
        '<input type="file" id="cdReplaceInput" data-sd="none" data-grid-change="replaceEvidence(this.dataset.eid,'+cid+',this.files)">'+
        '</div>'+

        /* Suggested ARIA Policies (auto-loaded) */
        '<div class="ctrl-section" id="cdSuggestedSection" data-sd="none">'+
          '<div class="ctrl-section-title" data-s="sa562f4f">'+
            '<span data-s="s497da02" data-sd="flex">'+
              '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><path d="M4 19.5A2.5 2.5 0 016.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 014 19.5v-15A2.5 2.5 0 016.5 2z"/></svg>'+
              'Suggested Policies from ARIA Library'+
            '</span>'+
            '<span id="cdSuggestedCount" data-s="s1fd8c81"></span>'+
          '</div>'+
          '<div id="cdSuggestedList"></div>'+
        '</div>'+

        /* Notes */
        '<div class="ctrl-section ctrl-notes"><div class="ctrl-section-title">'+
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><path d="M11 4H4a2 2 0 00-2 2v14a2 2 0 002 2h14a2 2 0 002-2v-7"/><path d="M18.5 2.5a2.121 2.121 0 013 3L12 15l-4 1 1-4 9.5-9.5z"/></svg>'+
          'Notes</div>'+
          '<textarea id="cdNotes" placeholder="Add audit notes for this control..." data-grid-blur="updateControlField('+cid+',\'notes\',this.value)">'+esc(ctrl.notes||'')+'</textarea>'+
        '</div>'+

        /* Comments */
        '<div class="ctrl-section"><div class="ctrl-section-title">'+
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><path d="M21 15a2 2 0 01-2 2H7l-4 4V5a2 2 0 012-2h14a2 2 0 012 2z"/></svg>'+
          'Comments (<span id="cdCommentCount">'+((ctrl.comments||[]).length)+'</span>)'+
        '</div>'+
        '<div id="cdCommentsList"></div>'+
        '<div data-s="s62ee93e" data-sd="flex">'+
          '<input type="text" id="cdCommentInput" placeholder="Add a comment..." data-s="s3f31b80" data-grid-keydown="if(event.key===\'Enter\')addControlComment('+cid+')">'+
          '<button class="btn btn-primary" data-s="s2cbaf86" data-grid-click="addControlComment('+cid+')">Post</button>'+
        '</div>'+
        '</div>'+
        '<div class="ctrl-section" id="gridControlRelated"></div>'+

      '</div>';

    document.body.appendChild(overlay);
    document.body.appendChild(panel);
    document.body.style.overflow='hidden';

    // Render checklist items
    renderChecklistItems(ctrl.evidence_items||[],ctrl.evidence_files||[],cid);
    // Render evidence list
    renderEvidenceList(ctrl.evidence_files||[],ctrl.evidence_items||[],cid);
    // Async: load suggested ARIA policies
    loadSuggestedPolicies(cid);
    // Render comments
    renderCommentsList(ctrl.comments||[]);
    if(typeof RelatedItems!=='undefined'){
      var related=document.getElementById('gridControlRelated');
      if(related)RelatedItems.mount(related,'grid','control',cid,{canEdit:true});
    }

    // Drag-and-drop on upload zone
    var zone=document.getElementById('cdUploadZone');
    zone.addEventListener('dragover',function(e){e.preventDefault();zone.classList.add('drag-over');});
    zone.addEventListener('dragleave',function(){zone.classList.remove('drag-over');});
    zone.addEventListener('drop',function(e){e.preventDefault();zone.classList.remove('drag-over');uploadEvidence(cid,e.dataTransfer.files);});
  };

  window.closeControlDetail=function(){
    var ov=document.getElementById('ctrlDetailOverlay');
    var pn=document.getElementById('ctrlDetailPanel');
    if(ov)ov.remove();
    if(pn)pn.remove();
    document.body.style.overflow='';
    // Refresh the audit detail to show updated statuses
    if(_ctrlPanelAuditId)loadAuditDetail(_ctrlPanelAuditId);
  };

  window.updateControlField=async function(cid,field,value){
    var body={};body[field]=value;
    var res=await api('/grid/api/controls/'+cid,'PUT',body);
    if(res&&res.ok){
      if(typeof showToast==='function')showToast('Updated '+field.replace('_',' '),'success');
    }else{
      if(typeof showToast==='function')showToast('Failed to update','error');
    }
  };

  /* Parse aria_doc_id and framework/ref out of the notes string stored when
     attach_aria_policy_as_evidence() creates the grid_evidence_files row.
     Notes format: "ARIA policy document (aria_doc_id=5, framework=ISO 27001, ref=A.5.1, version=1.0)" */
  function _parseAriaNotes(notes){
    if(!notes)return null;
    var m=notes.match(/aria_doc_id=(\d+)/);
    var fw=notes.match(/framework=([^,)]+)/);
    var ref=notes.match(/ref=([^,)]+)/);
    var ver=notes.match(/version=([^,)]+)/);
    if(!m)return null;
    return {
      aria_doc_id: m[1],
      framework: fw?fw[1].trim():'',
      ref: ref?ref[1].trim():'',
      version: ver?ver[1].trim():''
    };
  }

  function _evFileHtml(f, cid, items){
    var isAriaPolicy = (f.mime_type||'') === 'application/x-aria-policy';
    var isLegacyFile = !isAriaPolicy && f.storage_state==='legacy_needs_migration';
    var ariaMeta = isAriaPolicy ? _parseAriaNotes(f.notes||'') : null;

    var ext=(f.original_name||f.filename||'').split('.').pop().toLowerCase();
    var iconColor = isAriaPolicy ? '#7c3aed'
      : ext==='pdf'?'#ef4444':ext==='xlsx'||ext==='xls'?'#22c55e':ext==='docx'||ext==='doc'?'#3b82f6':'var(--accent)';

    var sizeStr = isAriaPolicy ? '' :
      (f.file_size?(f.file_size<1024?f.file_size+'B':f.file_size<1048576?Math.round(f.file_size/1024)+'KB':Math.round(f.file_size/1048576*10)/10+'MB'):'');

    var ver=f.version||1;
    var verBadge = (!isAriaPolicy && ver>1)
      ? '<span data-s="s3b1e7ec" data-sd="inline-block">v'+ver+'</span>'
      : '';

    /* ARIA Policy badge */
    var ariaBadge = isAriaPolicy
      ? '<span data-s="sef3ddf1" data-sd="inline-block">ARIA Policy</span>'
      : '';

    var stBadge='';
    if((f.status||'').toLowerCase()==='approved'){
      stBadge='<span data-s="s65bff8c" data-sd="inline-block">Approved</span>';
    }else if((f.status||'').toLowerCase()==='rejected'){
      stBadge='<span data-s="sf2ad56a" data-sd="inline-block">Rejected</span>';
    }
    /* Item mapping badge */
    var itemBadge='';
    if(f.evidence_item_id && items){
      var mapped=items.find(function(i){return i.id===f.evidence_item_id;});
      if(mapped) itemBadge='<span data-s="sd12af4d" data-sd="inline-block">'+esc(mapped.name)+'</span>';
    }
    var expiryStr='';
    if(f.expires_at){
      var now=new Date();now.setHours(0,0,0,0);
      var exp=new Date(f.expires_at+'T00:00:00');
      var diff=Math.ceil((exp-now)/86400000);
      if(diff<0) expiryStr='<span data-s="s14d7572"> &middot; EXPIRED</span>';
      else if(diff<=30) expiryStr='<span data-s="sa20c8d3"> &middot; Expires in '+diff+'d</span>';
      else expiryStr='<span data-s="s1fd8c81"> &middot; Exp '+fmtDate(f.expires_at)+'</span>';
    }

    /* Meta line: for ARIA policies show framework + ref + version instead of size/uploader */
    var metaLine = isAriaPolicy && ariaMeta
      ? esc(ariaMeta.framework)+(ariaMeta.ref?' &middot; '+esc(ariaMeta.ref):'')+(ariaMeta.version?' &middot; v'+esc(ariaMeta.version):'')
          +' &middot; <span data-s="s295e245">From ARIA Policy Library</span>'
      : sizeStr+(f.uploader_name?' &middot; '+esc(f.uploader_name):'')+(f.created_at?' &middot; '+fmtDate(f.created_at):'')+expiryStr;

    /* Actions: ARIA policies use the evidence download endpoint which redirects to ARIA;
       replace "Upload new version" with "Open in ARIA" */
    var actionsHtml = '';
    if(!isAriaPolicy){
      /* Approve / Reject buttons — only show when not yet approved */
      if((f.status||'').toLowerCase()!=='approved'){
        actionsHtml+=
          '<button title="Approve" data-grid-click="event.stopPropagation();approveEvidenceFile('+f.id+',\'Approved\','+cid+')" data-s="sf918b2a">'+
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" data-s="s53d332d"><polyline points="20 6 9 17 4 12"/></svg>'+
          '</button>'+
          '<button title="Reject" data-grid-click="event.stopPropagation();approveEvidenceFile('+f.id+',\'Rejected\','+cid+')" data-s="sb0eb59c">'+
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" data-s="s53d332d"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>'+
          '</button>';
      }
    }
    if((f.status||'').toLowerCase()==='rejected'){
      /* B4 (D6): a rejection asks for a new file; when it is serious the reviewer raises a finding in one step */
      actionsHtml+='<button title="Raise a finding from this rejection" data-grid-click="event.stopPropagation();raiseFindingFromRejection('+f.id+','+cid+')" data-s="sa805525">Raise finding</button>';
    }
    actionsHtml+=
      '<button title="Approval history" data-grid-click="event.stopPropagation();showApprovalHistory('+f.id+')" data-s="sa805525">'+
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><path d="M12 8v4l3 3"/><circle cx="12" cy="12" r="10"/></svg>'+
      '</button>'+
      '<button title="Download" data-grid-click="event.stopPropagation();downloadEvidence('+f.id+')">'+
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>'+
      '</button>';
    if(!isAriaPolicy){
      if(isLegacyFile){
        actionsHtml+='<button title="Move historical file into the Evidence Vault" data-grid-click="event.stopPropagation();migrateLegacyEvidence('+f.id+','+cid+')" data-s="sa805525">Move to Vault</button>';
      }
      if(ver>1){
        actionsHtml+=
          '<button title="Version history" data-grid-click="event.stopPropagation();showVersionHistory('+f.id+')" data-s="sa805525">'+
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg>'+
          '</button>';
      }
      actionsHtml+=
        '<button title="Upload new version" data-grid-click="event.stopPropagation();triggerReplace('+f.id+','+cid+')">'+
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg>'+
        '</button>';
    }
    actionsHtml+=
      '<button title="Remove" data-grid-click="event.stopPropagation();deleteEvidence('+f.id+','+cid+')">'+
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 01-2 2H7a2 2 0 01-2-2V6m3 0V4a2 2 0 012-2h4a2 2 0 012 2v2"/></svg>'+
      '</button>';

    var borderStyle = isAriaPolicy ? 'border-left:3px solid #7c3aed' : '';
    return '<div class="evidence-item" data-sv="'+borderStyle+'">'+
      '<div class="ev-icon" data-sv="background:'+iconColor+'">'+
        (isAriaPolicy
          ? '<svg viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="2" data-s="sa1c8eab"><path d="M4 19.5A2.5 2.5 0 016.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 014 19.5v-15A2.5 2.5 0 016.5 2z"/></svg>'
          : '<svg viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="2" data-s="sa1c8eab"><path d="M14 2H6a2 2 0 00-2 2v16a2 2 0 002 2h12a2 2 0 002-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>'
        )+
      '</div>'+
      '<div class="ev-info">'+
        '<div class="ev-name" title="'+esc(f.original_name||f.filename)+'">'+esc(f.original_name||f.filename)+ariaBadge+verBadge+stBadge+itemBadge+'</div>'+
        '<div class="ev-meta">'+metaLine+'</div>'+
      '</div>'+
      '<div class="ev-actions">'+actionsHtml+'</div>'+
    '</div>';
  }

  function renderEvidenceList(files, items, cid){
    var el=document.getElementById('cdEvidenceList');
    if(!el)return;
    var evCount=document.getElementById('cdEvCount');if(evCount)evCount.textContent=String(files.length);
    if(!files.length){el.innerHTML='<div data-s="s5452467">No evidence files uploaded yet.</div>';return;}
    el.innerHTML=files.map(function(f){return _evFileHtml(f,cid,items);}).join('');
  }

  function renderChecklistItems(items, files, cid){
    var el=document.getElementById('cdChecklistItems');
    if(!el)return;
    if(!items.length){el.innerHTML='<div data-s="s7fc448e">No checklist items defined. Add items to track required evidence.</div>';return;}
    el.innerHTML=items.map(function(item){
      var mapped=files.filter(function(f){return f.evidence_item_id===item.id;});
      var approved=mapped.some(function(f){return (f.status||'').toLowerCase()==='approved';});
      var icon=approved?
        '<svg viewBox="0 0 24 24" fill="none" stroke="#22c55e" stroke-width="2.5" data-s="s3f4a6e6"><path d="M22 11.08V12a10 10 0 11-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>':
        mapped.length?
          '<svg viewBox="0 0 24 24" fill="none" stroke="#f59e0b" stroke-width="2" data-s="s3f4a6e6"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>':
          '<svg viewBox="0 0 24 24" fill="none" stroke="var(--muted)" stroke-width="2" data-s="s3f4a6e6"><rect x="3" y="3" width="18" height="18" rx="2"/></svg>';
      var fileCount=mapped.length?'<span data-s="sda0c85d">'+mapped.length+' file'+(mapped.length>1?'s':'')+'</span>':'';
      return '<div data-s="s7693a1b" data-sd="flex">'+
        icon+
        '<div data-s="s59eddc6">'+
          '<div data-s="sdae5fb5">'+esc(item.name)+fileCount+'</div>'+
          (item.description?'<div data-s="s1fd8c81">'+esc(item.description)+'</div>':'')+
        '</div>'+
        '<button data-grid-click="event.stopPropagation();removeChecklistItem('+item.id+','+cid+')" data-s="s4b7563c" title="Remove item">'+
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>'+
        '</button>'+
      '</div>';
    }).join('');
  }

  window.downloadEvidence=function(eid){
    window.open('/grid/api/evidence/file/'+eid+'/download','_blank');
  };

  window.migrateLegacyEvidence=async function(eid,cid){
    try{
      await ApiClient.request('/grid/api/legacy-evidence/'+eid+'/migrate',
        {method:'POST',actionId:'grid.evidence.migrate'});
      var ctrl=await api('/grid/api/controls/'+cid);
      if(ctrl){
        renderEvidenceList(ctrl.evidence_files||[],ctrl.evidence_items||[],cid);
        renderChecklistItems(ctrl.evidence_items||[],ctrl.evidence_files||[],cid);
      }
      if(typeof showToast==='function')showToast('File now points to the Vault. The old source is retained for review.','success');
    }catch(e){if(typeof showToast==='function')showToast(e.detail||e.message||'Migration needs manual review','error');}
  };

  window.downloadAllEvidence=function(cid){
    window.open('/grid/api/evidence/'+cid+'/download-all','_blank');
  };

  window.addChecklistItem=function(cid){
    showModal(
      '<div class="modal-title">Add Checklist Item</div>'+
      '<button class="modal-close" data-grid-click="closeModal()">&times;</button>'+
      '<form data-grid-submit="return submitChecklistItem(event,'+cid+')">'+
        '<div class="form-group"><label>Evidence Item Name</label><input name="name" required placeholder="e.g. Risk Assessment Report"></div>'+
        '<div class="form-group"><label>Description (optional)</label><input name="description" placeholder="What this evidence should demonstrate"></div>'+
        '<div data-s="s130cb5e" data-sd="flex">'+
          '<button type="button" class="btn btn-secondary" data-grid-click="closeModal()">Cancel</button>'+
          '<button type="submit" class="btn btn-primary">Add</button></div>'+
      '</form>'
    );
  };

  window.submitChecklistItem=async function(e,cid){
    e.preventDefault();
    var f=e.target;
    var res=await api('/grid/api/evidence-items/'+cid,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:f.name.value,description:f.description.value})});
    if(res&&res.id){
      closeModal();
      if(typeof showToast==='function')showToast('Item added','success');
      var ctrl=await api('/grid/api/controls/'+cid);
      if(ctrl){
        renderChecklistItems(ctrl.evidence_items||[],ctrl.evidence_files||[],cid);
        renderEvidenceList(ctrl.evidence_files||[],ctrl.evidence_items||[],cid);
        /* refresh the item dropdown */
        var sel=document.getElementById('cdUploadItemId');
        if(sel){
          sel.innerHTML='<option value="">— None (control-level) —</option>'+(ctrl.evidence_items||[]).map(function(ei){return '<option value="'+ei.id+'">'+esc(ei.name)+'</option>';}).join('');
        }
      }
    }
    return false;
  };

  window.removeChecklistItem=async function(itemId,cid){
    if(!confirm('Remove this checklist item? Files linked to it will be kept but un-mapped.'))return;
    await api('/grid/api/evidence-items/'+itemId,{method:'DELETE'});
    if(typeof showToast==='function')showToast('Item removed','success');
    var ctrl=await api('/grid/api/controls/'+cid);
    if(ctrl){
      renderChecklistItems(ctrl.evidence_items||[],ctrl.evidence_files||[],cid);
      renderEvidenceList(ctrl.evidence_files||[],ctrl.evidence_items||[],cid);
    }
  };

  function renderCommentsList(comments){
    var el=document.getElementById('cdCommentsList');
    if(!el)return;
    var cCount=document.getElementById('cdCommentCount');if(cCount)cCount.textContent=String(comments.length);
    if(!comments.length){el.innerHTML='<div data-s="sca06c07">No comments yet.</div>';return;}
    el.innerHTML=comments.map(function(c){
      var initials=(c.user_name||'??').split(' ').map(function(w){return w[0];}).join('').substring(0,2).toUpperCase();
      return '<div class="comment-item">'+
        '<div class="comment-avatar">'+initials+'</div>'+
        '<div class="comment-body">'+
          '<span class="comment-author">'+esc(c.user_name||'Unknown')+'</span>'+
          '<span class="comment-time">'+fmtDate(c.created_at)+'</span>'+
          '<div class="comment-text">'+esc(c.content)+'</div>'+
        '</div>'+
      '</div>';
    }).join('');
  }

  window.uploadEvidence=async function(cid,files){
    if(!files||!files.length)return;
    var expiryInput=document.getElementById('cdEvidenceExpiry');
    var expiryVal=expiryInput?expiryInput.value:'';
    var itemSel=document.getElementById('cdUploadItemId');
    var itemId=itemSel?itemSel.value:'';
    for(var i=0;i<files.length;i++){
      var f=files[i];
      if(f.size>50*1024*1024){
        if(typeof showToast==='function')showToast(f.name+' exceeds 50 MB limit','error');
        continue;
      }
      var fd=new FormData();
      fd.append('file',f);
      if(expiryVal)fd.append('expires_at',expiryVal);
      if(itemId)fd.append('evidence_item_id',itemId);
      try{
        await ApiClient.request('/grid/api/evidence/'+cid+'/upload', { method: 'POST', body: fd, actionId: 'grid.evidence.upload' });
        if(typeof showToast==='function')showToast('Uploaded '+f.name,'success');
      }catch(e){
        if(typeof showToast==='function')showToast(e.detail||'Upload failed','error');
      }
    }
    // Refresh evidence + checklist
    var ctrl=await api('/grid/api/controls/'+cid);
    if(ctrl){
      renderEvidenceList(ctrl.evidence_files||[],ctrl.evidence_items||[],cid);
      renderChecklistItems(ctrl.evidence_items||[],ctrl.evidence_files||[],cid);
    }
    // Clear inputs
    var fi=document.getElementById('cdFileInput');
    if(fi)fi.value='';
    if(expiryInput)expiryInput.value='';
    if(itemSel)itemSel.value='';
  };

  window.triggerReplace=function(eid,cid){
    var inp=document.getElementById('cdReplaceInput');
    if(!inp)return;
    inp.dataset.eid=String(eid);
    inp.value='';
    inp.click();
  };

  window.replaceEvidence=async function(eid,cid,files){
    if(!files||!files.length||!eid)return;
    var f=files[0];
    if(f.size>50*1024*1024){
      if(typeof showToast==='function')showToast(f.name+' exceeds 50 MB limit','error');
      return;
    }
    var expiryInput=document.getElementById('cdEvidenceExpiry');
    var expiryVal=expiryInput?expiryInput.value:'';
    var fd=new FormData();
    fd.append('file',f);
    if(expiryVal)fd.append('expires_at',expiryVal);
    try{
      await ApiClient.request('/grid/api/evidence/'+cid+'/replace/'+eid, { method: 'POST', body: fd, actionId: 'grid.evidence.replace' });
      if(typeof showToast==='function')showToast('New version uploaded','success');
    }catch(e){
      if(typeof showToast==='function')showToast(e.detail||'Replace failed','error');
    }
    var ctrl=await api('/grid/api/controls/'+cid);
    if(ctrl){
      renderEvidenceList(ctrl.evidence_files||[],ctrl.evidence_items||[],cid);
      renderChecklistItems(ctrl.evidence_items||[],ctrl.evidence_files||[],cid);
    }
    var ri=document.getElementById('cdReplaceInput');
    if(ri)ri.value='';
    if(expiryInput)expiryInput.value='';
  };

  window.showVersionHistory=async function(eid){
    var versions=await api('/grid/api/evidence/file/'+eid+'/versions');
    if(!versions||!versions.length){
      if(typeof showToast==='function')showToast('No previous versions found','info');
      return;
    }
    /* Build modal */
    var existing=document.getElementById('versionHistoryModal');
    if(existing)existing.remove();
    var overlay=document.createElement('div');
    overlay.id='versionHistoryModal';
    overlay.style.cssText='position:fixed;inset:0;z-index:10001;display:flex;align-items:center;justify-content:center;background:rgba(0,0,0,0.5)';
    overlay.onclick=function(e){if(e.target===overlay)overlay.remove();};
    var card=document.createElement('div');
    card.style.cssText='background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:24px;max-width:500px;width:90%;max-height:70vh;overflow-y:auto;box-shadow:0 20px 60px rgba(0,0,0,0.3)';
    card.innerHTML='<div data-s="scfaf980" data-sd="flex">'+
      '<h3 data-s="s4b9a344">Version History</h3>'+
      '<button data-grid-click="document.getElementById(\'versionHistoryModal\').remove()" data-s="se1f1cf1">&times;</button>'+
    '</div>'+
    '<div data-s="s9a3e0aa" data-sd="flex">'+
    versions.map(function(v){
      var sizeStr=v.file_size?(v.file_size<1024?v.file_size+'B':v.file_size<1048576?Math.round(v.file_size/1024)+'KB':Math.round(v.file_size/1048576*10)/10+'MB'):'';
      return '<div data-s="s8f71eb2">'+
        '<div data-s="scf7c4a8" data-sd="flex">'+
          '<span data-s="sfb9415f">v'+v.version+'</span>'+
          '<span data-s="s3da0680">'+esc(v.original_name)+'</span>'+
        '</div>'+
        '<div data-s="s1fd8c81">'+
          sizeStr+(v.uploader_name?' &middot; '+esc(v.uploader_name):'')+(v.created_at?' &middot; '+fmtDate(v.created_at):'')+
        '</div>'+
        (v.notes?'<div data-s="sb0c70be">'+esc(v.notes)+'</div>':'')+
        (v.storage_state==='legacy_needs_migration'
          ?'<button type="button" class="btn btn-sm btn-secondary" data-grid-click="migrateLegacyVersion('+Number(v.id)+','+Number(eid)+')">Move version to Vault</button>'
          :'<small>Vault artifact #'+Number(v.vault_evidence_id||0)+'</small>')+
      '</div>';
    }).join('')+
    '</div>';
    overlay.appendChild(card);
    document.body.appendChild(overlay);
  };
  window.migrateLegacyVersion=async function(versionId,eid){
    try{
      await api('/grid/api/legacy-evidence/versions/'+versionId+'/migrate',{method:'POST'});
      document.getElementById('versionHistoryModal')?.remove();
      showVersionHistory(eid);
    }catch(err){if(typeof showToast==='function')showToast('Version migration failed: '+err.message,'error');}
  };

  /* ── Approve / Reject single evidence file ── */
  window.approveEvidenceFile=async function(eid, status, cid){
    if(status==='Rejected'){
      showModal(
        '<div class="modal-title">Reject Evidence</div>'+
        '<button class="modal-close" data-grid-click="closeModal()">&times;</button>'+
        '<form data-grid-submit="return submitRejectEvidence(event,'+eid+','+cid+')">'+
          '<div class="form-group"><label>Reviewer Comment</label>'+
          '<textarea name="comments" rows="3" placeholder="Reason for rejection..." data-s="s81972ae"></textarea></div>'+
          '<div data-s="s130cb5e" data-sd="flex">'+
            '<button type="button" class="btn btn-secondary" data-grid-click="closeModal()">Cancel</button>'+
            '<button type="submit" class="btn btn-primary" data-s="s2ad3be2">Reject</button></div>'+
        '</form>'
      );
      return;
    }
    var res=await _reviewEvidence(eid,{status:status});
    if(res&&res.ok){
      if(typeof showToast==='function')showToast('Evidence '+status.toLowerCase(),'success');
      var ctrl=await api('/grid/api/controls/'+cid);
      if(ctrl){
        renderEvidenceList(ctrl.evidence_files||[],ctrl.evidence_items||[],cid);
        renderChecklistItems(ctrl.evidence_items||[],ctrl.evidence_files||[],cid);
      }
    }
  };

  /* A review refused by the server (for example the uploader reviewing their own file) shows its reason. */
  async function _reviewEvidence(eid,body){
    try{
      return await ApiClient.request('/grid/api/evidence/file/'+eid+'/approve',{method:'PUT',body:body,actionId:'review-'+eid});
    }catch(e){
      if(typeof showToast==='function')showToast((e&&(e.detail||e.message))||'Review failed','error',8000);
      return null;
    }
  }

  window.submitRejectEvidence=async function(e,eid,cid){
    e.preventDefault();
    var f=e.target;
    var comments=(f.comments.value||'').trim();
    if(!comments){if(typeof showToast==='function')showToast('Say why the file is rejected','error');return false;}
    /* One call: the reason is kept in the approval history and sent to the person who uploaded the file. */
    var res=await _reviewEvidence(eid,{status:'Rejected',comment:comments});
    if(!res||!res.ok)return false;
    closeModal();
    if(typeof showToast==='function')showToast('Evidence rejected','success');
    var ctrl=await api('/grid/api/controls/'+cid);
    if(ctrl){
      renderEvidenceList(ctrl.evidence_files||[],ctrl.evidence_items||[],cid);
      renderChecklistItems(ctrl.evidence_items||[],ctrl.evidence_files||[],cid);
    }
    return false;
  };

  /* ── Approval history modal ── */
  window.showApprovalHistory=async function(eid){
    var approvals=await api('/grid/api/approvals/'+eid);
    var existing=document.getElementById('approvalHistoryModal');
    if(existing)existing.remove();
    var overlay=document.createElement('div');
    overlay.id='approvalHistoryModal';
    overlay.style.cssText='position:fixed;inset:0;z-index:10001;display:flex;align-items:center;justify-content:center;background:rgba(0,0,0,0.5)';
    overlay.onclick=function(e){if(e.target===overlay)overlay.remove();};
    var card=document.createElement('div');
    card.style.cssText='background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:24px;max-width:500px;width:90%;max-height:70vh;overflow-y:auto;box-shadow:0 20px 60px rgba(0,0,0,0.3)';
    var body='';
    if(!approvals||!approvals.length){
      body='<div data-s="s1ed15db">No approval history for this file.</div>';
    }else{
      body=approvals.map(function(a){
        var stColor=a.status==='approved'?'#22c55e':a.status==='rejected'?'#ef4444':'#f59e0b';
        var stLabel=(a.status||'pending').charAt(0).toUpperCase()+(a.status||'pending').slice(1);
        return '<div data-s="s2e6e86f">'+
          '<div data-s="s6071e22" data-sd="flex">'+
            '<span data-s="s3da0680">Stage '+esc(String(a.stage))+'</span>'+
            '<span data-sv="display:inline-block;background:'+stColor+';color:#fff;font-size:10px;font-weight:700;padding:1px 6px;border-radius:8px">'+esc(stLabel)+'</span>'+
          '</div>'+
          '<div data-s="s7fc448e">'+
            'Reviewer: '+esc(a.approver_name||'Not recorded')+
            (a.decided_at?' &middot; '+fmtDate(a.decided_at):' &middot; Pending')+
          '</div>'+
          (a.comments?'<div data-s="saeff2b8">'+esc(a.comments)+'</div>':'')+
        '</div>';
      }).join('');
    }
    card.innerHTML='<div data-s="scfaf980" data-sd="flex">'+
      '<h3 data-s="s4b9a344">Approval History</h3>'+
      '<button data-grid-click="document.getElementById(\'approvalHistoryModal\').remove()" data-s="se1f1cf1">&times;</button>'+
    '</div>'+body;
    overlay.appendChild(card);
    document.body.appendChild(overlay);
  };

  window.deleteEvidence=async function(eid,cid){
    if(!confirm('Delete this evidence file?'))return;
    await api('/grid/api/evidence/file/'+eid,'DELETE');
    if(typeof showToast==='function')showToast('Evidence deleted','success');
    var ctrl=await api('/grid/api/controls/'+cid);
    if(ctrl){
      renderEvidenceList(ctrl.evidence_files||[],ctrl.evidence_items||[],cid);
      renderChecklistItems(ctrl.evidence_items||[],ctrl.evidence_files||[],cid);
    }
  };

  /* ─── Suggested ARIA policies panel ─────────────────────────────── */
  window.loadSuggestedPolicies=async function(cid){
    var section=document.getElementById('cdSuggestedSection');
    var list=document.getElementById('cdSuggestedList');
    var countEl=document.getElementById('cdSuggestedCount');
    if(!section||!list)return;
    try{
      var suggestions=await api('/grid/api/controls/'+cid+'/suggested-policies');
      if(!suggestions||!suggestions.length){
        section.style.display='none';
        return;
      }
      section.style.display='';
      if(countEl) countEl.textContent=suggestions.length+' unattached match'+(suggestions.length===1?'':'es');
      list.innerHTML=suggestions.map(function(p){
        return '<div data-s="s1555a50" data-sd="flex">'+
          '<svg viewBox="0 0 24 24" fill="none" stroke="#7c3aed" stroke-width="2" data-s="s3fbf2cc"><path d="M4 19.5A2.5 2.5 0 016.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 014 19.5v-15A2.5 2.5 0 016.5 2z"/></svg>'+
          '<div data-s="s59eddc6">'+
            '<div data-s="s3da0680">'+esc(p.title)+'</div>'+
            '<div data-s="s1fd8c81">'+
              esc(p.framework)+(p.control_ref?' &middot; '+esc(p.control_ref):'')
              +' &middot; '+esc(p.doc_type||'Policy')+' &middot; v'+esc(p.version||'1.0')+
            '</div>'+
          '</div>'+
          '<span data-s="s4319385">'+esc(p.status)+'</span>'+
          '<button class="btn btn-secondary" data-s="sfc9632e" '+
            'data-grid-click="event.stopPropagation();autoAttachSinglePolicy('+cid+','+p.id+')">Attach</button>'+
        '</div>';
      }).join('');
    }catch(e){
      section.style.display='none';
    }
  };

  window.autoAttachSinglePolicy=async function(cid,ariaDocId){
    var res=await api('/grid/api/controls/'+cid+'/attach-aria-policy',{
      method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({aria_doc_id:ariaDocId})
    });
    if(res&&!res.error){
      if(typeof showToast==='function') showToast('Policy attached as evidence','success');
      var ctrl=await api('/grid/api/controls/'+cid);
      if(ctrl){
        renderEvidenceList(ctrl.evidence_files||[],ctrl.evidence_items||[],cid);
        loadSuggestedPolicies(cid);
      }
    }else{
      if(typeof showToast==='function') showToast((res&&res.detail)||'Failed to attach policy','error');
    }
  };

  /* ─── Bulk auto-attach ARIA policies to an audit ─────────────────── */
  window.autoAttachAuditPolicies=async function(auditId){
    var btn=event&&event.target?event.target.closest('button'):null;
    if(btn){btn.disabled=true;btn.textContent='Scanning...';}
    try{
      var res=await api('/grid/api/audits/'+auditId+'/auto-attach-policies',{method:'POST'});
      if(res&&!res.error){
        var attached=res.attached||0;
        var msg=attached===0
          ? 'All matching ARIA policies already attached'
          : attached+' polic'+(attached===1?'y':'ies')+' attached across '+res.controls_scanned+' controls';
        if(typeof showToast==='function') showToast(msg,'success');
      }else{
        if(typeof showToast==='function') showToast((res&&res.detail)||'Auto-attach failed','error');
      }
    }finally{
      if(btn){btn.disabled=false;btn.innerHTML=
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="14" height="14" data-s="s9aff941"><path d="M4 19.5A2.5 2.5 0 016.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 014 19.5v-15A2.5 2.5 0 016.5 2z"/></svg>Auto-Attach ARIA Policies';
      }
    }
  };

  /* ─── ARIA Policy picker ─────────────────────────────────────────── */
  window.showAriaPolicyPicker=async function(cid,auditId){
    // Get control info for framework matching
    var ctrl=await api('/grid/api/controls/'+cid);
    var fwName='';
    if(ctrl){
      // Get audit to find framework name
      var audit=await api('/grid/api/audits/'+(ctrl.audit_id||auditId));
      if(audit)fwName=fwLabel(audit);
    }
    var params=fwName?'?framework='+encodeURIComponent(fwName):'';
    var policies=await api('/grid/api/aria-policies'+params)||[];
    if(!policies.length){
      showModal(
        '<div class="modal-title">Attach ARIA Policy</div>'+
        '<button class="modal-close" data-grid-click="closeModal()">&times;</button>'+
        '<div data-s="s6bebd47">'+
          '<svg viewBox="0 0 24 24" fill="none" stroke="var(--muted)" stroke-width="2" data-s="s0df43d4"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>'+
          '<div data-s="s10b54ac">No approved policies found'+(fwName?' for '+esc(fwName):'')+'</div>'+
          '<div data-s="see36960">Policies must be approved in ARIA before they can be attached as evidence.</div>'+
          '<button class="btn btn-primary" data-s="s65967b3" data-grid-click="closeModal();showRequestPolicyModal('+cid+','+auditId+')">Request Policy from ARIA</button>'+
        '</div>'
      );
      return;
    }
    var rows=policies.map(function(p){
      return '<div data-s="s3afc13e" data-sd="flex" '+
        'data-grid-click="attachAriaPolicy('+cid+','+p.id+')" '+
        'class="grid-pick-row">'+
        '<svg viewBox="0 0 24 24" fill="none" stroke="var(--accent)" stroke-width="2" data-s="s3fbf2cc"><path d="M14 2H6a2 2 0 00-2 2v16a2 2 0 002 2h12a2 2 0 002-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>'+
        '<div data-s="s59eddc6">'+
          '<div data-s="s3da0680">'+esc(p.title)+'</div>'+
          '<div data-s="s1fd8c81">'+
            esc(p.framework)+
            (p.control_ref?' · '+esc(p.control_ref):'')+
            ' · '+esc(p.doc_type||'Policy')+
            ' · v'+esc(p.version||'1.0')+
          '</div>'+
        '</div>'+
        '<span data-s="saa38626">'+esc(p.status)+'</span>'+
      '</div>';
    }).join('');
    showModal(
      '<div class="modal-title">Attach ARIA Policy as Evidence</div>'+
      '<button class="modal-close" data-grid-click="closeModal()">&times;</button>'+
      '<div data-s="s3066b2e">Click a policy to attach it as evidence for this control:</div>'+
      '<div data-s="s5560383">'+rows+'</div>'
    );
  };

  window.attachAriaPolicy=async function(cid,ariaDocId){
    var res=await api('/grid/api/controls/'+cid+'/attach-aria-policy',{
      method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({aria_document_id:ariaDocId})
    });
    if(res&&res.ok){
      closeModal();
      if(typeof showToast==='function')showToast('ARIA policy attached as evidence','success');
      // Refresh evidence list
      var ctrl=await api('/grid/api/controls/'+cid);
      if(ctrl){
        renderEvidenceList(ctrl.evidence_files||[],ctrl.evidence_items||[],cid);
      }
    }else{
      if(typeof showToast==='function')showToast('Failed to attach policy','error');
    }
  };

  /* ─── Policy request modal ─────────────────────────────────────── */
  window.showRequestPolicyModal=async function(cid,auditId){
    var ctrl=await api('/grid/api/controls/'+cid);
    var audit=await api('/grid/api/audits/'+auditId);
    var fwName=audit?fwLabel(audit):'';
    var ctrlRef=(ctrl&&ctrl.control_id)||'';
    var ctrlName=(ctrl&&ctrl.name)||'';
    showModal(
      '<div class="modal-title">Request Policy from ARIA</div>'+
      '<button class="modal-close" data-grid-click="closeModal()">&times;</button>'+
      '<div data-s="sd489e5b">No approved policy is available for this control. Submit a request to the ARIA compliance team to draft and approve one.</div>'+
      '<div data-s="sed7b3d8" data-sd="grid">'+
        '<div><label data-s="sbf00562" data-sd="block">Policy Title</label>'+
          '<input type="text" id="policyReqTitle" value="'+esc(ctrlRef+(ctrlName?' — '+ctrlName:''))+' Policy" data-s="s0466783"></div>'+
        '<div><label data-s="sbf00562" data-sd="block">Framework</label>'+
          '<input type="text" id="policyReqFramework" value="'+esc(fwName)+'" data-s="s0466783" readonly></div>'+
        '<div><label data-s="sbf00562" data-sd="block">Control Reference</label>'+
          '<input type="text" id="policyReqCtrlRef" value="'+esc(ctrlRef)+'" data-s="s0466783" readonly></div>'+
        '<div><label data-s="sbf00562" data-sd="block">Description / Justification</label>'+
          '<textarea id="policyReqDesc" rows="3" placeholder="Describe what policy is needed and why..." data-s="s0466783"></textarea></div>'+
      '</div>'+
      '<div data-s="s130cb5e" data-sd="flex">'+
        '<button class="btn btn-secondary" data-grid-click="closeModal()">Cancel</button>'+
        '<button class="btn btn-primary" data-s="s65967b3" data-grid-click="submitPolicyRequest('+cid+','+auditId+')">Submit Request</button>'+
      '</div>'
    );
  };

  window.submitPolicyRequest=async function(cid,auditId){
    var title=document.getElementById('policyReqTitle').value.trim();
    var framework=document.getElementById('policyReqFramework').value.trim();
    var ctrlRef=document.getElementById('policyReqCtrlRef').value.trim();
    var desc=document.getElementById('policyReqDesc').value.trim();
    if(!title){if(typeof showToast==='function')showToast('Title is required','error');return;}
    var res=await api('/grid/api/policy-requests',{
      method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({
        audit_id:auditId,
        control_id:cid,
        framework_name:framework,
        control_ref:ctrlRef,
        title:title,
        description:desc
      })
    });
    if(res&&res.id){
      closeModal();
      if(typeof showToast==='function')showToast('Policy request submitted to ARIA team','success');
    }else{
      if(typeof showToast==='function')showToast('Failed to submit request','error');
    }
  };

  /* ─── Evidence Vault browser ─────────────────────────────────── */
  window.showVaultBrowser=async function(cid){
    window._vaultBrowserCid=cid;
    var items=await api('/grid/api/vault-evidence')||[];
    if(!items.length){
      showModal(
        '<div class="modal-title">Evidence Vault</div>'+
        '<button class="modal-close" data-grid-click="closeModal()">&times;</button>'+
        '<div data-s="s767a4b0">'+
          '<div data-s="s0a19308">Vault is empty</div>'+
          '<div data-s="s6cb285c">Evidence will appear here as files are uploaded across ARIA, GRID, BCM, and Sentinel modules.</div>'+
        '</div>'
      );
      return;
    }
    var catIcons={policy:'<svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-clipboard-list></use></svg>',certificate:'<svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-medal></use></svg>',screenshot:'<svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-image></use></svg>',report:'<svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-chart-column></use></svg>',general:'<svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-file-text></use></svg>',
      policy_approval:'<svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-clipboard-list></use></svg>',control_assessment:'<svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-chart-column></use></svg>',audit_finding:'<svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-triangle-alert></use></svg>',audit_completion:'<svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-circle-check></use></svg>',
      non_conformance:'<svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-circle-x></use></svg>',risk_assessment:'<svg class=ic-red aria-hidden=true><use href=/static/icons/sprite.svg#ic-dot></use></svg>',incident_record:'<svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-siren></use></svg>',breach_record:'<svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-lock-open></use></svg>'};
    var rows=items.map(function(v){
      var icon=catIcons[v.category]||'<svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-file-text></use></svg>';
      var sizeStr=v.file_size?(v.file_size>1048576?(v.file_size/1048576).toFixed(1)+' MB':(v.file_size/1024).toFixed(0)+' KB'):'—';
      var tags=(v.tags||'').split(',').filter(function(t){return t.trim()&&t.trim()!=='auto';}).slice(0,3);
      var tagHtml=tags.map(function(t){return '<span data-s="s20a22e7">'+esc(t.trim())+'</span>';}).join(' ');
      return '<div data-s="s3afc13e" data-sd="flex" '+
        'data-grid-click="attachVaultItem('+cid+','+v.id+')" '+
        'class="grid-pick-row">'+
        '<span data-s="s5f5422b">'+icon+'</span>'+
        '<div data-s="s59eddc6">'+
          '<div data-s="s48a1c22">'+esc(v.title)+'</div>'+
          '<div data-s="s3823a5b">'+
            esc(v.category||'general')+' · '+sizeStr+
            (v.link_count?' · '+v.link_count+' link'+(v.link_count>1?'s':'')+' ':'')+
            (v.uploaded_by_name?' · '+esc(v.uploaded_by_name):'')+
          '</div>'+
          (tagHtml?'<div data-s="s9ffcaa7" data-sd="flex">'+tagHtml+'</div>':'')+
        '</div>'+
        '<svg viewBox="0 0 24 24" fill="none" stroke="var(--accent)" stroke-width="2" data-s="sc407074"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>'+
      '</div>';
    }).join('');
    showModal(
      '<div class="modal-title">Attach from Evidence Vault</div>'+
      '<button class="modal-close" data-grid-click="closeModal()">&times;</button>'+
      '<div data-s="s976355b" data-sd="flex">'+
        '<input type="text" id="vaultSearchInput" placeholder="Search vault..." aria-label="Search vault" data-grid-input="filterVaultItems()" data-s="s143b3e3">'+
        '<select id="vaultModuleFilter" data-grid-change="reloadVaultBrowser('+cid+')" data-s="s0016ee5">'+
          '<option value="">All Modules</option>'+
          '<option value="aria">ARIA</option>'+
          '<option value="grid">GRID</option>'+
          '<option value="bcm">BCM</option>'+
          '<option value="sentinel">Sentinel</option>'+
        '</select>'+
      '</div>'+
      '<div id="vaultItemsList" data-s="s5560383">'+rows+'</div>',
      'lg'
    );
  };

  window.reloadVaultBrowser=async function(cid){
    var mod=document.getElementById('vaultModuleFilter').value;
    var search=document.getElementById('vaultSearchInput').value.trim();
    var params=[];
    if(mod)params.push('module='+encodeURIComponent(mod));
    if(search)params.push('q='+encodeURIComponent(search));
    var url='/grid/api/vault-evidence'+(params.length?'?'+params.join('&'):'');
    var items=await api(url)||[];
    var el=document.getElementById('vaultItemsList');
    if(!el)return;
    if(!items.length){
      el.innerHTML='<div data-s="s767a4b0">No items match your filters</div>';
      return;
    }
    var catIcons={policy:'<svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-clipboard-list></use></svg>',certificate:'<svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-medal></use></svg>',screenshot:'<svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-image></use></svg>',report:'<svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-chart-column></use></svg>',general:'<svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-file-text></use></svg>',
      policy_approval:'<svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-clipboard-list></use></svg>',control_assessment:'<svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-chart-column></use></svg>',audit_finding:'<svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-triangle-alert></use></svg>',non_conformance:'<svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-circle-x></use></svg>'};
    el.innerHTML=items.map(function(v){
      var icon=catIcons[v.category]||'<svg class=ic aria-hidden=true><use href=/static/icons/sprite.svg#ic-file-text></use></svg>';
      var sizeStr=v.file_size?(v.file_size>1048576?(v.file_size/1048576).toFixed(1)+' MB':(v.file_size/1024).toFixed(0)+' KB'):'—';
      return '<div data-s="s3afc13e" data-sd="flex" '+
        'data-grid-click="attachVaultItem('+cid+','+v.id+')" '+
        'class="grid-pick-row">'+
        '<span data-s="s5f5422b">'+icon+'</span>'+
        '<div data-s="s59eddc6">'+
          '<div data-s="s48a1c22">'+esc(v.title)+'</div>'+
          '<div data-s="s1fd8c81">'+esc(v.category||'')+' · '+sizeStr+'</div>'+
        '</div>'+
        '<svg viewBox="0 0 24 24" fill="none" stroke="var(--accent)" stroke-width="2" data-s="sc407074"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>'+
      '</div>';
    }).join('');
  };

  window._vaultBrowserCid=0;
  window.filterVaultItems=function(){
    clearTimeout(window._vaultSearchTimer);
    window._vaultSearchTimer=setTimeout(function(){reloadVaultBrowser(window._vaultBrowserCid);},300);
  };

  window.attachVaultItem=async function(cid,vaultId){
    var res=await api('/grid/api/controls/'+cid+'/attach-vault',{
      method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({vault_evidence_id:vaultId})
    });
    if(res&&res.ok){
      closeModal();
      if(typeof showToast==='function')showToast('Vault evidence attached','success');
      var ctrl=await api('/grid/api/controls/'+cid);
      if(ctrl){
        renderEvidenceList(ctrl.evidence_files||[],ctrl.evidence_items||[],cid);
      }
    }else{
      if(typeof showToast==='function')showToast('Failed to attach','error');
    }
  };

  window.addControlComment=async function(cid){
    var input=document.getElementById('cdCommentInput');
    var text=input.value.trim();
    if(!text)return;
    input.value='';
    var res=await api('/grid/api/controls/'+cid+'/comments','POST',{content:text});
    if(res&&res.id){
      // Refresh comments
      var ctrl=await api('/grid/api/controls/'+cid);
      if(ctrl)renderCommentsList(ctrl.comments||[]);
    }
  };


  /* ═══════════════════════════════════════════════════════════════════════
     EVIDENCE PAGE VIEW
     ═══════════════════════════════════════════════════════════════════════ */
  var _evPageInitialised=false;
  var _evSelectedIds=[];

  async function loadEvidencePage(){
    /* Populate audit filter dropdown once */
    if(!_evPageInitialised){
      _evPageInitialised=true;
      var audits=await api('/grid/api/audits');
      var sel=document.getElementById('evPageAuditFilter');
      if(sel&&audits){
        var opts='<option value="">All Audits</option>';
        audits.forEach(function(a){opts+='<option value="'+a.id+'">'+esc(a.name)+'</option>';});
        sel.innerHTML=opts;
      }
    }

    var auditId=document.getElementById('evPageAuditFilter')?.value||'';
    var status=document.getElementById('evPageStatusFilter')?.value||'';
    var qs='?';
    if(auditId)qs+='audit_id='+auditId+'&';
    if(status)qs+='status='+status+'&';

    /* Completeness cards */
    var cardsEl=document.getElementById('evCompletenessCards');
    if(auditId&&cardsEl){
      var comp=await api('/grid/api/evidence-completeness/'+auditId);
      if(comp){
        cardsEl.style.display='grid';
        cardsEl.innerHTML=
          _evStatCard('Total Files',comp.totalFiles,'var(--accent)')+
          _evStatCard('Approved',comp.approvedFiles,'#22c55e')+
          _evStatCard('Pending',comp.pendingFiles,'#f59e0b')+
          _evStatCard('Rejected',comp.rejectedFiles,'#ef4444')+
          _evStatCard('Evidence Coverage',comp.evidencePct+'%','var(--accent)')+
          _evStatCard('Approval Rate',comp.approvalPct+'%','#22c55e')+
          _evStatCard('Controls Complete',comp.controlsComplete+'/'+comp.totalControls,'#3b82f6')+
          _evStatCard('Missing Evidence',comp.controlsWithoutEvidence,'#ef4444');
      }
    }else if(cardsEl){
      cardsEl.style.display='none';
      cardsEl.innerHTML='';
    }

    /* Evidence table */
    var files=await api('/grid/api/evidence-all'+qs);
    _evSelectedIds=[];
    _updateBulkBtns();
    var el=document.getElementById('evPageTable');
    if(!el)return;
    if(!files||!files.length){
      el.innerHTML='<div data-s="s810afb2">No evidence files found.</div>';
      return;
    }
    var rows=files.map(function(f){
      var stColor=(f.status||'').toLowerCase()==='approved'?'#22c55e':(f.status||'').toLowerCase()==='rejected'?'#ef4444':'#f59e0b';
      var stLabel=f.status||'Uploaded';
      var sizeStr=f.file_size?(f.file_size<1024?f.file_size+'B':f.file_size<1048576?Math.round(f.file_size/1024)+'KB':Math.round(f.file_size/1048576*10)/10+'MB'):'';
      return '<tr>'+
        '<td data-s="s91a8701"><input type="checkbox" data-evid="'+f.id+'" data-grid-change="toggleEvSelect(this)"></td>'+
        '<td data-s="se49a171" title="'+esc(f.original_name||f.filename)+'">'+esc(f.original_name||f.filename)+'</td>'+
        '<td>'+esc(f.audit_name||'—')+'</td>'+
        '<td data-s="se1e124f">'+esc(f.ctrl_ref||'')+'</td>'+
        '<td><span data-sv="display:inline-block;background:'+stColor+';color:#fff;font-size:10px;font-weight:700;padding:1px 6px;border-radius:8px">'+stLabel+'</span></td>'+
        '<td>'+sizeStr+'</td>'+
        '<td>'+esc(f.uploader_name||'—')+'</td>'+
        '<td>'+fmtDate(f.created_at)+'</td>'+
        '<td><button data-grid-click="downloadEvidence('+f.id+')" data-s="s3a27632" title="Download">'+
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" data-s="s53d332d"><path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>'+
        '</button></td>'+
      '</tr>';
    }).join('');

    el.innerHTML='<div data-s="s0ddf068"><table data-s="s05e3218">'+
      '<thead><tr data-s="saf8704f">'+
        '<th data-s="sbaf4f9a"><input type="checkbox" data-grid-change="toggleEvSelectAll(this)"></th>'+
        '<th data-s="s862e558">Filename</th>'+
        '<th data-s="s862e558">Audit</th>'+
        '<th data-s="s862e558">Control</th>'+
        '<th data-s="s862e558">Status</th>'+
        '<th data-s="s862e558">Size</th>'+
        '<th data-s="s862e558">Uploaded By</th>'+
        '<th data-s="s862e558">Date</th>'+
        '<th data-s="sbaf4f9a"></th>'+
      '</tr></thead>'+
      '<tbody>'+rows+'</tbody></table></div>';
  }

  function _evStatCard(label,value,color){
    return '<div data-s="s708b45d">'+
      '<div data-sv="font-size:24px;font-weight:800;color:'+color+'">'+value+'</div>'+
      '<div data-s="s76a0fcf">'+label+'</div>'+
    '</div>';
  }

  window.toggleEvSelect=function(cb){
    var id=parseInt(cb.dataset.evid);
    if(cb.checked){if(_evSelectedIds.indexOf(id)===-1)_evSelectedIds.push(id);}
    else{_evSelectedIds=_evSelectedIds.filter(function(x){return x!==id;});}
    _updateBulkBtns();
  };
  window.toggleEvSelectAll=function(cb){
    var boxes=document.querySelectorAll('#evPageTable input[type=checkbox][data-evid]');
    _evSelectedIds=[];
    boxes.forEach(function(b){b.checked=cb.checked;if(cb.checked)_evSelectedIds.push(parseInt(b.dataset.evid));});
    _updateBulkBtns();
  };
  function _updateBulkBtns(){
    var show=_evSelectedIds.length>0;
    var ba=document.getElementById('evBulkApproveBtn');
    var br=document.getElementById('evBulkRejectBtn');
    if(ba)ba.style.display=show?'inline-flex':'none';
    if(br)br.style.display=show?'inline-flex':'none';
  }
  window.bulkApproveSelected=async function(status){
    if(!_evSelectedIds.length)return;
    var body={ids:_evSelectedIds,status:status};
    if(status==='Rejected'){
      var reason=(prompt('Why are these '+_evSelectedIds.length+' file(s) rejected? The people who uploaded them will see this.')||'').trim();
      if(!reason)return;
      body.comment=reason;
    }else if(!confirm(status+' '+_evSelectedIds.length+' evidence file(s)?'))return;
    var res=await api('/grid/api/evidence/bulk-approve','PUT',body);
    if(res&&res.ok){
      var note=res.skipped?(' · '+res.skipped+' skipped (your own uploads, locked audits or audits you are not on the team of)'):'';
      if(typeof showToast==='function')showToast(res.count+' files '+status.toLowerCase()+note,'success',8000);
      loadEvidencePage();
    }
  };


  /* ═══════════════════════════════════════════════════════════════════════
     INIT — resolve current URL on page load
     ═══════════════════════════════════════════════════════════════════════ */
  gridRouter.resolve();
})();

/* ── PLAN-06 deep-link boot handler ── */
(function(){
  var openParam = new URLSearchParams(window.location.search).get('open');
  if(!openParam) return;
  var sep = openParam.indexOf(':');
  if(sep < 1) return;
  var etype = openParam.slice(0, sep);
  var eid = parseInt(openParam.slice(sep + 1), 10);
  if(!eid) return;
  window.history.replaceState({}, '', window.location.pathname);
  var tries = 0;
  function attempt(){
    tries++;
    try { _plan06_fn(eid); } catch(e){ if(tries < 20) setTimeout(attempt, 250); }
  }
  var _plan06_openers = {
    'nc': function(id){ openNCDetail(id); },
    'control': function(id){ openControlDetail(id,null); }
    // 'audit': no direct drawer opener; navigate to /grid/?page=audits instead
  };
  var _plan06_fn = _plan06_openers[etype];
  if(!_plan06_fn) return;
  attempt();
})();
